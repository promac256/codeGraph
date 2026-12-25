"""Tests for the LLM enricher (fully mocked: no real claude runs)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from codegraph.enrichment.llm_enricher import LLMEnricher, _build_entry, _cache_key, _run_claude
from codegraph.graph.store import GraphStore
from codegraph.models import ClassNode, FunctionNode, NodeKind


RUN = "codegraph.enrichment.llm_enricher._run_claude"


@pytest.fixture(autouse=True)
def _claude_installed(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/claude")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_settings(tmp_path: Path):
    from codegraph.config import Settings

    d = tmp_path / ".codegraph"
    d.mkdir()
    return Settings(repo_path=tmp_path)


def _insert_function(store: GraphStore, node_id: str, name: str, docstring=None, llm_summary=None):
    fn = FunctionNode(
        node_id=node_id,
        name=name,
        qualified_name=name,
        file="file:test.py",
        signature=f"def {name}():",
        docstring=docstring,
        llm_summary=llm_summary,
    )
    store.upsert_node(fn)
    store.commit_transaction()


def _insert_class(store: GraphStore, node_id: str, name: str, docstring=None, llm_summary=None):
    cn = ClassNode(
        node_id=node_id,
        name=name,
        file="file:test.py",
        docstring=docstring,
        llm_summary=llm_summary,
    )
    store.upsert_node(cn)
    store.commit_transaction()


# ---------------------------------------------------------------------------
# Unit tests: helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_cache_key_is_deterministic(self):
        k1 = _cache_key("func:a.py::foo", "def foo():", None)
        k2 = _cache_key("func:a.py::foo", "def foo():", None)
        assert k1 == k2

    def test_cache_key_differs_on_sig_change(self):
        k1 = _cache_key("func:a.py::foo", "def foo():", None)
        k2 = _cache_key("func:a.py::foo", "def foo(x: int):", None)
        assert k1 != k2

    def test_cache_key_differs_on_docstring_change(self):
        k1 = _cache_key("id", "sig", None)
        k2 = _cache_key("id", "sig", "some doc")
        assert k1 != k2

    def test_build_entry_includes_kind_and_file(self):
        node = {
            "kind": "function",
            "name": "foo",
            "qualified_name": "MyClass.foo",
            "signature": "def foo(self) -> str:",
            "file": "file:src/models.py",
            "docstring": None,
        }
        entry = _build_entry(node)
        assert "[function]" in entry
        assert "MyClass.foo" in entry       # qualified_name in header
        assert "def foo(self) -> str:" in entry  # signature on next line
        assert "src/models.py" in entry
        assert "no existing documentation" in entry

    def test_build_entry_shows_existing_docstring(self):
        node = {
            "kind": "class",
            "name": "Dog",
            "file": "file:models.py",
            "docstring": "A dog class.",
        }
        entry = _build_entry(node)
        assert "A dog class." in entry


# ---------------------------------------------------------------------------
# Integration tests: enrichment logic (mocked claude command)
# ---------------------------------------------------------------------------


class TestLLMEnricher:
    def test_skips_already_enriched_nodes(self, tmp_db, tmp_path):
        _insert_function(tmp_db, "func:t::a", "already_done", llm_summary="Existing summary")
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)

        with patch(RUN) as mock_run:
            stats = enricher.enrich()

        mock_run.assert_not_called()
        assert stats["enriched"] == 0
        assert stats["cached"] == 0

    def test_skips_documented_nodes_by_default(self, tmp_db, tmp_path):
        _insert_function(tmp_db, "func:t::b", "has_docs", docstring="Already documented.")
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)

        with patch(RUN) as mock_run:
            stats = enricher.enrich(skip_documented=True)

        mock_run.assert_not_called()
        assert stats["enriched"] == 0

    def test_includes_documented_when_flag_set(self, tmp_db, tmp_path):
        _insert_function(tmp_db, "func:t::c", "has_docs", docstring="Already documented.")
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)

        api_response = json.dumps({"0": "Summary for has_docs."})

        with patch(RUN, return_value=api_response):
            stats = enricher.enrich(skip_documented=False)

        assert stats["enriched"] == 1

    def test_enriches_undocumented_function(self, tmp_db, tmp_path):
        _insert_function(tmp_db, "func:t::d", "undocumented_fn")
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)

        api_response = json.dumps({"0": "Does something useful."})

        with patch(RUN, return_value=api_response):
            stats = enricher.enrich()

        assert stats["enriched"] == 1
        assert stats["cached"] == 0

        # Verify it was written to SQLite
        import orjson
        row = tmp_db._db.execute(
            "SELECT data FROM nodes WHERE node_id='func:t::d'"
        ).fetchone()
        data = orjson.loads(row[0])
        assert data["llm_summary"] == "Does something useful."

    def test_enriches_undocumented_class(self, tmp_db, tmp_path):
        _insert_class(tmp_db, "class:t::Dog", "Dog")
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)

        api_response = json.dumps({"0": "Represents a dog."})

        with patch(RUN, return_value=api_response):
            stats = enricher.enrich()

        assert stats["enriched"] == 1

    def test_uses_cache_on_second_run(self, tmp_db, tmp_path):
        _insert_function(tmp_db, "func:t::e", "cached_fn")
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)

        # Seed the cache manually
        import diskcache
        cache_dir = settings.codegraph_dir / "llm_cache"
        cache_dir.mkdir(exist_ok=True)
        with diskcache.Cache(str(cache_dir)) as c:
            key = _cache_key("func:t::e", "def cached_fn():", None)
            c[key] = "Cached summary."

        with patch(RUN) as mock_run:
            stats = enricher.enrich()

        mock_run.assert_not_called()
        assert stats["cached"] == 1
        assert stats["enriched"] == 0

    def test_handles_claude_error_gracefully(self, tmp_db, tmp_path):
        _insert_function(tmp_db, "func:t::f", "error_fn")
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)


        with patch(RUN, side_effect=RuntimeError("claude timed out")):
            stats = enricher.enrich()

        assert stats["errors"] == 1
        assert stats["enriched"] == 0

    def test_handles_missing_cli(self, tmp_db, tmp_path, monkeypatch):
        _insert_function(tmp_db, "func:t::g", "no_cli_fn")
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)
        monkeypatch.setattr("shutil.which", lambda _: None)
        stats = enricher.enrich()
        assert stats["errors"] == 1

    def test_batches_multiple_nodes(self, tmp_db, tmp_path):
        for i in range(5):
            _insert_function(tmp_db, f"func:t::fn{i}", f"fn{i}")
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)

        call_count = 0

        def fake_call(cli, batch):
            nonlocal call_count
            call_count += 1
            return {str(i): f"Summary {i}" for i in range(len(batch))}

        with patch.object(enricher, "_call_claude", side_effect=fake_call):
            stats = enricher.enrich(batch_size=3)

        assert stats["enriched"] == 5
        assert call_count == 2  # ceil(5 / 3)

    def test_patches_in_memory_graph_node(self, tmp_db, tmp_path):
        tmp_db.load_graph_to_memory()
        _insert_function(tmp_db, "func:t::h", "graph_fn")
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)

        api_response = json.dumps({"0": "In-memory summary."})

        with patch(RUN, return_value=api_response):
            enricher.enrich()

        assert tmp_db.graph.nodes["func:t::h"].get("llm_summary") == "In-memory summary."

    def test_strips_markdown_code_fences(self, tmp_db, tmp_path):
        _insert_function(tmp_db, "func:t::i", "fenced_fn")
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)

        fenced = '```json\n{"0": "Fenced summary."}\n```'

        with patch(RUN, return_value=fenced):
            stats = enricher.enrich()

        assert stats["enriched"] == 1

    def test_returns_zero_stats_when_no_candidates(self, tmp_db, tmp_path):
        settings = _make_settings(tmp_path)
        enricher = LLMEnricher(tmp_db, settings)
        stats = enricher.enrich()
        assert stats == {"enriched": 0, "cached": 0, "errors": 0, "skipped": 0}


class TestRunClaude:
    def _run(self, monkeypatch, stdout, code=0):
        seen = {}

        def fake(args, **kw):
            seen.update(kw, args=args)
            return subprocess.CompletedProcess(args, code, stdout, "")

        monkeypatch.setattr("subprocess.run", fake)
        return seen

    def test_no_api_key_no_tools_no_file_expansion(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
        seen = self._run(monkeypatch, json.dumps({"result": "ok", "is_error": False}))
        assert _run_claude("claude", "sys", "@/etc/hosts") == "ok"
        assert "ANTHROPIC_API_KEY" not in seen["env"]
        assert seen["env"]["CLAUDE_CODE_DISABLE_ATTACHMENTS"] == "1"
        assert seen["args"][seen["args"].index("--tools") + 1] == ""
        assert seen["input"] == "@/etc/hosts"

    @pytest.mark.parametrize(
        "stdout,code",
        [("", 1), ("not json", 0), (json.dumps({"is_error": True, "result": "limit reached"}), 0)],
    )
    def test_failure_raises(self, monkeypatch, stdout, code):
        self._run(monkeypatch, stdout, code)
        with pytest.raises(RuntimeError):
            _run_claude("claude", "sys", "p")
