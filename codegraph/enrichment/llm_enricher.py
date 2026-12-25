"""LLM enrichment: generate summaries for undocumented functions and classes."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tempfile
from typing import TYPE_CHECKING

import orjson

if TYPE_CHECKING:
    from codegraph.config import Settings
    from codegraph.graph.store import GraphStore

log = logging.getLogger(__name__)

_SYSTEM_PROMPT = (
    "You are a code documentation assistant. "
    "For each numbered symbol below, write a concise 1-2 sentence description "
    "of what it does. Return ONLY a valid JSON object mapping the index (as a "
    'string) to the description, e.g. {"0": "Creates a new user record.", '
    '"1": "Validates an email address format."}'
)

_MODEL = "claude-sonnet-5-6"
_TIMEOUT_S = 180


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _cache_key(node_id: str, sig: str, docstring: str | None) -> str:
    raw = f"{node_id}|{sig}|{docstring or ''}".encode()
    return hashlib.sha256(raw).hexdigest()


def _build_entry(node: dict) -> str:
    kind = node.get("kind", "symbol")
    name = node.get("qualified_name") or node.get("name", "?")
    sig = node.get("signature") or node.get("definition") or name
    file_ = node.get("file", "")
    doc = node.get("docstring")
    header = f"[{kind}] {name}"
    if sig and sig != name:
        header += f"\n   Signature: {sig}"
    parts = [header, f"   File: {file_}"]
    if doc:
        parts.append(f"   Existing doc: {doc[:120]}")
    else:
        parts.append("   (no existing documentation)")
    return "\n".join(parts)


def _parse_json_response(text: str) -> dict[str, str]:
    text = text.strip()
    # Strip markdown code fences
    if text.startswith("```"):
        inner = text.split("```")
        text = inner[1] if len(inner) > 1 else text
        if text.startswith("json"):
            text = text[4:]
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        log.warning("LLM response not valid JSON: %.200s", text)
        return {}


# ---------------------------------------------------------------------------
# Claude Code CLI
# ---------------------------------------------------------------------------


def _run_claude(cli: str, system: str, prompt: str) -> str:
    """One answer from the local ``claude`` command on its subscription login."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
    # Signatures and docstrings come from any repository. Without this the CLI
    # replaces "@/path" in the prompt with that file's contents, even with no tools.
    env["CLAUDE_CODE_DISABLE_ATTACHMENTS"] = "1"
    args = [
        cli, "-p",
        "--model", _MODEL,
        "--effort", "low",
        "--output-format", "json",
        "--system-prompt", system,
        "--tools", "",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--disable-slash-commands",
        "--no-session-persistence",
    ]
    with tempfile.TemporaryDirectory() as cwd:  # no project CLAUDE.md in the context
        done = subprocess.run(
            args, input=prompt, capture_output=True, text=True, env=env, cwd=cwd, timeout=_TIMEOUT_S
        )
    try:
        reply = json.loads(done.stdout)
    except json.JSONDecodeError:
        reply = {}
    if done.returncode or reply.get("is_error") or "result" not in reply:
        detail = reply.get("result") or done.stderr.strip() or done.stdout.strip()
        raise RuntimeError(f"claude exited with {done.returncode}: {detail[:200]}")
    return reply["result"]


# ---------------------------------------------------------------------------
# LLMEnricher
# ---------------------------------------------------------------------------


class LLMEnricher:
    """Batch-enriches undocumented graph nodes using the Claude Code CLI.

    Results are cached in .codegraph/llm_cache/ keyed on a hash of
    node_id + signature + existing docstring, so re-runs only call
    Claude for symbols that changed or were never enriched.
    """

    def __init__(self, store: "GraphStore", settings: "Settings") -> None:
        self._store = store
        self._settings = settings
        self._cache = None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_cache(self):
        if self._cache is None:
            import diskcache

            cache_dir = self._settings.codegraph_dir / "llm_cache"
            cache_dir.mkdir(exist_ok=True)
            self._cache = diskcache.Cache(str(cache_dir))
        return self._cache

    def _find_cli(self) -> str:
        cli = shutil.which("claude")
        if not cli:
            raise RuntimeError("The claude command is not installed: https://code.claude.com")
        return cli

    def _fetch_candidates(self, skip_documented: bool, kinds: tuple[str, ...]) -> list[dict]:
        candidates = []
        for node in self._store.iter_node_data(kinds):
            if node.get("llm_summary"):
                continue
            if skip_documented and node.get("docstring"):
                continue
            candidates.append(node)
        return candidates

    def _call_claude(self, cli: str, batch: list[dict]) -> dict[str, str]:
        entries = "\n\n".join(f"{i}. {_build_entry(node)}" for i, node in enumerate(batch))
        return _parse_json_response(_run_claude(cli, _SYSTEM_PROMPT, entries))

    def _patch_node(self, node_id: str, summary: str) -> None:
        data = self._store.get_node_data(node_id)
        if data is None:
            return
        data["llm_summary"] = summary
        self._store.update_node_data(node_id, data)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def enrich(
        self,
        skip_documented: bool = True,
        batch_size: int = 20,
        kinds: tuple[str, ...] = ("function", "class"),
        progress=None,
    ) -> dict[str, int]:
        """Run enrichment. Returns counts: enriched, cached, errors, skipped."""
        stats: dict[str, int] = {"enriched": 0, "cached": 0, "errors": 0, "skipped": 0}

        candidates = self._fetch_candidates(skip_documented, kinds)
        if not candidates:
            return stats

        try:
            cli = self._find_cli()
        except RuntimeError as exc:
            log.error("%s", exc)
            stats["errors"] += 1
            return stats

        cache = self._get_cache()

        task = None
        if progress is not None:
            task = progress.add_task("[cyan]LLM enrichment", total=len(candidates))

        for batch_start in range(0, len(candidates), batch_size):
            batch = candidates[batch_start : batch_start + batch_size]

            to_call: list[dict] = []
            cache_results: list[tuple[str, str]] = []  # (node_id, summary)

            for node in batch:
                sig = node.get("signature") or node.get("name", "")
                key = _cache_key(node["node_id"], sig, node.get("docstring"))
                if key in cache:
                    cache_results.append((node["node_id"], cache[key]))
                else:
                    to_call.append(node)

            for node_id, summary in cache_results:
                self._patch_node(node_id, summary)
                stats["cached"] += 1

            if to_call:
                try:
                    results = self._call_claude(cli, to_call)
                    for idx_str, summary in results.items():
                        try:
                            idx = int(idx_str)
                        except ValueError:
                            continue
                        if idx >= len(to_call):
                            continue
                        node = to_call[idx]
                        sig = node.get("signature") or node.get("name", "")
                        key = _cache_key(node["node_id"], sig, node.get("docstring"))
                        cache[key] = summary
                        self._patch_node(node["node_id"], summary)
                        stats["enriched"] += 1
                    # Count nodes Claude didn't return results for
                    missing = len(to_call) - len(results)
                    if missing > 0:
                        stats["skipped"] += missing
                except Exception as exc:
                    log.warning("LLM batch failed (%d nodes): %s", len(to_call), exc)
                    stats["errors"] += len(to_call)

            if progress is not None and task is not None:
                progress.advance(task, len(batch))

        self._store.commit_transaction()
        return stats
