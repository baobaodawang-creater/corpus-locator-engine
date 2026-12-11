"""Tests for locatorlib. Every test runs on a fresh copy of examples/ in a temp dir.

No test downloads a model or needs network access. The MCP test is skipped when
the optional `mcp` extra is not installed.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from locatorlib import core, engine, topics, reftables
from locatorlib.vector import rrf_fuse

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class LibraryCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.ex = self.base / "examples"
        shutil.copytree(EXAMPLES, self.ex, ignore=shutil.ignore_patterns(
            "*.sqlite", "chunks.jsonl", "build-log.jsonl", "BUILD_REPORT.md", "_lint.json", "toc",
            "glossary.check.json", "vec_*.sqlite"))
        env = patch.dict(os.environ, {
            "LOCLIB_REGISTRY": str(self.ex / "registry.json"),
            "LOCLIB_PERSONAL_PATTERNS": str(self.base / "no-private-rules.json"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._tmp.cleanup)
        self.registry = core.load_registry()
        for lib in ("devnotes", "classics"):
            core.build_library_index(lib, self.registry)

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = engine.main(list(args))
        return code, out.getvalue(), err.getvalue()


class TestBuild(LibraryCase):
    def test_build_counts_and_outputs(self) -> None:
        idx = self.ex / "libs/devnotes/_index"
        for name in ("devnotes.sqlite", "chunks.jsonl", "build-log.jsonl", "BUILD_REPORT.md"):
            self.assertTrue((idx / name).is_file(), name)
        con = sqlite3.connect(idx / "devnotes.sqlite")
        try:
            self.assertEqual(con.execute("SELECT count(*) FROM sources").fetchone()[0], 3)
            self.assertEqual(con.execute("SELECT count(*) FROM chunks").fetchone()[0], 10)
            states = {r[0] for r in con.execute("SELECT DISTINCT verification_state FROM chunks")}
        finally:
            con.close()
        self.assertEqual(states, {"locator_only"})
        # No temp files left behind by the atomic build.
        self.assertEqual([p.name for p in idx.iterdir() if p.name.endswith(".tmp")], [])

    def test_failed_rebuild_keeps_previous_index(self) -> None:
        manifest = self.ex / "libs/devnotes/_index/library.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["sources"][0]["format"] = "unsupported_format"
        manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ValueError):
            core.build_library_index("devnotes", self.registry)
        res = core.search_library("devnotes", self.registry, "trigram")
        self.assertGreater(res["total_hits"], 0)

    def test_kind_classification(self) -> None:
        self.assertEqual(core.classify_md_kind("Plain paragraph."), "正文")
        self.assertEqual(core.classify_md_kind("> （注）A note line"), "注")
        self.assertEqual(core.classify_md_kind("| a | b |\n|---|---|\n| 1 | 2 |"), "表")
        self.assertEqual(core.classify_md_kind("〔图：p.6〕\nA diagram"), "图")
        self.assertEqual(core.classify_md_kind("# Heading"), "标题")


class TestSearch(LibraryCase):
    def test_trigram_route(self) -> None:
        res = core.search_library("devnotes", self.registry, "trigram tokenizer")
        self.assertEqual(res["layer"], "trigram")
        self.assertEqual(res["hits"][0]["chunk_id"], "guide_00001")
        self.assertEqual(res["hits"][0]["verification_state"], "locator_only")

    def test_two_character_query_uses_like(self) -> None:
        res = core.search_library("devnotes", self.registry, "索引")
        self.assertEqual(res["layer"], "like")
        self.assertTrue(any(h["chunk_id"] == "guide_00002" for h in res["hits"]))

    def test_simplified_query_finds_traditional_text(self) -> None:
        lib = engine.Library("classics")
        res = engine.gsearch(lib, "捕鱼为业")
        self.assertIn("捕魚為業", res["queries"])
        peach = next(g for g in res["groups"] if g["source_id"] == "peach")
        self.assertEqual(peach["count"], 1)

    def test_two_character_variant_query(self) -> None:
        res = engine.gsearch(engine.Library("classics"), "鸡犬")
        self.assertIn("雞犬", res["queries"])
        peach = next(g for g in res["groups"] if g["source_id"] == "peach")
        self.assertEqual(peach["count"], 1)
        self.assertEqual(peach["hits"][0]["layer"], "like")
        alice = next(g for g in res["groups"] if g["source_id"] == "alice")
        self.assertEqual(alice["count"], 0)
        self.assertEqual(alice["message"], engine.NO_HITS)

    def test_glossary_expansion(self) -> None:
        res = engine.gsearch(engine.Library("devnotes"), "三元组")
        self.assertIn("trigram", res["queries"])

    def test_known_errata_travel_with_hits(self) -> None:
        res = core.search_library("devnotes", self.registry, "weekly")
        hit = res["hits"][0]
        self.assertEqual((hit["chunk_id"], hit["page_print"], hit["page_pdf"]), ("manual_00004", 2, 4))
        self.assertTrue(any("daily" in n for n in hit["errata"]))

    def test_derivative_is_marked(self) -> None:
        code, out, _ = self.run_cli("search", "devnotes", "acceptable")
        self.assertEqual(code, 0)
        self.assertIn("【非原件】guide_commentary_00001", out)

    def test_reference_table(self) -> None:
        res = reftables.query_ref("devnotes", "terms", "双页扫描")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["matches"][0]["name"], "spread")
        with self.assertRaises(ValueError):
            reftables.query_ref("devnotes", "../escape", "x")


class TestIsolation(LibraryCase):
    def test_cross_library_names_rejected(self) -> None:
        for bad in ("all", "ALL", "*", "any"):
            code, _, err = self.run_cli("search", bad, "trigram")
            self.assertNotEqual(code, 0)
            self.assertIn("Cross-library operation rejected", err)
        with self.assertRaises(ValueError):
            core.resolve_lib_root("unknown", self.registry)

    def test_libraries_do_not_see_each_other(self) -> None:
        self.assertEqual(core.search_library("devnotes", self.registry, "Rabbit")["total_hits"], 0)
        self.assertGreater(core.search_library("classics", self.registry, "Rabbit")["total_hits"], 0)
        self.assertEqual(core.search_library("classics", self.registry, "trigram")["total_hits"], 0)

    def test_root_guard(self) -> None:
        root = core.resolve_lib_root("devnotes", self.registry)
        outside = self.base / "outside.md"
        outside.write_text("outside the root", encoding="utf-8")
        with self.assertRaises(ValueError):
            core.check_path_in_root(root, "../../../outside.md")
        with self.assertRaises(ValueError):
            core.check_path_in_root(root, str(outside))
        (root / "escape.md").symlink_to(outside)
        with self.assertRaises(ValueError):
            core.check_path_in_root(root, "escape.md")
        # A neighbouring library is "outside" too.
        with self.assertRaises(ValueError):
            core.check_path_in_root(root, "../classics/peach_blossom_spring.txt")

    def test_manifest_pointing_outside_is_rejected(self) -> None:
        manifest = self.ex / "libs/devnotes/_index/library.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["sources"][0]["path"] = "../classics/peach_blossom_spring.txt"
        manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        code, _, err = self.run_cli("index", "build", "devnotes")
        self.assertNotEqual(code, 0)
        self.assertIn("rejected", err)

    def test_derived_data_must_be_outside_library_roots(self) -> None:
        with patch.dict(os.environ, {"LOCLIB_DATA": str(self.ex / "libs/devnotes")}):
            with self.assertRaises(ValueError):
                engine.Library("devnotes")


class TestPages(LibraryCase):
    def test_offset_rule(self) -> None:
        rule = {"type": "offset", "print_eq_pdf_minus": 2, "first_numbered_pdf": 3}
        self.assertEqual(core.apply_page_rule_for_pdf(4, rule), 2)
        self.assertIsNone(core.apply_page_rule_for_pdf(2, rule))
        self.assertEqual(core.compute_pdf_page_from_print(2, rule), 4)

    def test_spread_rule(self) -> None:
        rule = {"type": "spread", "right_eq": "2*pdf-18"}
        self.assertEqual(core.spread_print_to_pdf(82, rule), (50, "右页"))
        self.assertEqual(core.spread_print_to_pdf(83, rule), (50, "左页"))
        self.assertEqual(core.spread_pdf_to_print(50, rule), (82, 83))

    def test_csv_rule(self) -> None:
        root = core.resolve_lib_root("devnotes", self.registry)
        (root / "pagemap.csv").write_text("print_page,pdf_page\n1,5\n10,16\n", encoding="utf-8")
        cmap = core.load_csv_page_map(root, "pagemap.csv")
        rule = {"type": "csv", "path": "pagemap.csv"}
        self.assertEqual(core.compute_pdf_page_from_print(10, rule, cmap), 16)
        self.assertEqual(core.compute_pdf_page_from_print(3, rule, cmap), 7)   # nearest known row below
        self.assertEqual(core.apply_page_rule_for_pdf(16, rule, cmap), 10)

    def test_csv_rule_on_epub_anchors(self) -> None:
        import zipfile
        root = core.resolve_lib_root("devnotes", self.registry)
        (root / "epub_map.csv").write_text("print_page,pdf_page_est\n39,40\n44,45\n", encoding="utf-8")
        with zipfile.ZipFile(root / "sample.epub", "w") as zf:
            zf.writestr("OEBPS/ch03.html",
                        '<html><body><h1>Chapter 3</h1><p><a id="page_44"/>A paragraph on page 44.</p></body></html>')
        src = {"source_id": "sample_epub", "title": "Sample EPUB", "path": "sample.epub", "format": "epub",
               "tier": "B", "role": "source_text", "quote_policy": "short_quote_only",
               "must_verify_with": "sample.epub", "lang": "en",
               "page_rule": {"type": "csv", "path": "epub_map.csv"}, "known_errata": []}
        chunks, _ = core.chunk_epub_source(root, src)
        self.assertEqual(len(chunks), 1)
        self.assertEqual((chunks[0]["page_print"], chunks[0]["page_pdf"], chunks[0]["page_est"]), (44, 45, True))

    def test_markers_rule(self) -> None:
        res = core.search_library("devnotes", self.registry, "spread")
        pages = {h["chunk_id"]: h["page_print"] for h in res["hits"]}
        self.assertEqual(pages.get("guide_00004"), 3)

    def test_page_command_reads_original(self) -> None:
        text = core.extract_realtime_page("devnotes", self.registry, "manual", pdf_page=4)
        self.assertIn("Restore procedure", text)
        with self.assertRaises(ValueError):
            core.extract_realtime_page("devnotes", self.registry, "manual", pdf_page=99)

    def test_verify_points_at_original(self) -> None:
        info = core.verify_chunk("devnotes", self.registry, "manual_00004")
        self.assertEqual(info["page_pdf"], 4)
        self.assertIn("loclib page devnotes manual --pdf 4", info["command"])
        info = core.verify_chunk("classics", self.registry, "alice_00001")
        self.assertEqual((info["line_start"], info["line_end"]), (5, 14))


class TestFidelity(LibraryCase):
    def test_full_fidelity_on_examples(self) -> None:
        for lib in ("devnotes", "classics"):
            rep = core.run_fidelity(lib, self.registry, sample_size=30)
            self.assertEqual(rep["total_passed"], rep["total_tested"], rep)
            self.assertGreater(rep["total_tested"], 0)

    def test_fidelity_detects_drift(self) -> None:
        src = self.ex / "libs/classics/peach_blossom_spring.txt"
        src.write_text(src.read_text(encoding="utf-8").replace("桃花林", "梨花林"), encoding="utf-8")
        rep = core.run_fidelity("classics", self.registry)
        self.assertLess(rep["total_passed"], rep["total_tested"])


class TestPersonalScan(LibraryCase):
    def test_clean_examples_have_zero_hits(self) -> None:
        for lib in ("devnotes", "classics"):
            self.assertEqual(core.run_grep_personal(lib, self.registry)["hits_count"], 0)

    def test_builtin_detectors_and_private_literals(self) -> None:
        notes = self.ex / "libs/devnotes/guide_commentary.md"
        notes.write_text(notes.read_text(encoding="utf-8") +
                         "\nContact: someone@example.com, logged 2026-01-02 08:30.\nPROJECT-CODENAME-X\n",
                         encoding="utf-8")
        core.build_library_index("devnotes", self.registry)
        found = {h["pattern"] for h in core.run_grep_personal("devnotes", self.registry)["hits"]}
        self.assertIn("<email>", found)
        self.assertIn("<datetime_stamp>", found)
        rules = self.base / "no-private-rules.json"
        rules.write_text(json.dumps({"patterns": ["PROJECT-CODENAME-X"]}), encoding="utf-8")
        rules.chmod(0o644)
        with self.assertRaises(ValueError):          # private rules must be mode 600
            core.run_grep_personal("devnotes", self.registry)
        rules.chmod(0o600)
        found = {h["pattern"] for h in core.run_grep_personal("devnotes", self.registry)["hits"]}
        self.assertIn("PROJECT-CODENAME-X", found)
        code, _, _ = self.run_cli("grep-personal", "devnotes")
        self.assertEqual(code, 2)


class TestTopics(LibraryCase):
    def test_topic_page_passes_lint(self) -> None:
        res = topics.topic_lint(engine.Library("devnotes"))
        page = res["pages"]["short-queries.md"]
        self.assertTrue(res["passed"], page["errors"])
        self.assertEqual(page["coverage"]["cited"], 3)

    def test_topic_lint_catches_altered_quote(self) -> None:
        page = self.ex / "topics/devnotes/short-queries.md"
        page.write_text(page.read_text(encoding="utf-8").replace("少于三个字符", "少于四个字符"), encoding="utf-8")
        res = topics.topic_lint(engine.Library("devnotes"))
        self.assertFalse(res["passed"])
        self.assertTrue(any("B01" in e for e in res["pages"]["short-queries.md"]["errors"]))

    def test_unregistered_library_has_no_topics(self) -> None:
        self.assertEqual(topics.topic_output(engine.Library("classics"), "list"), topics.NO_TOPICS)


class TestVectorHelpers(unittest.TestCase):
    def test_rrf_fuse(self) -> None:
        fused = rrf_fuse(["a", "b", "c"], ["c", "a", "d"], k_rrf=60)
        self.assertEqual(fused[0][0], "a")
        self.assertEqual({cid for cid, *_ in fused}, {"a", "b", "c", "d"})


class TestMcp(unittest.TestCase):
    def test_tool_list(self) -> None:
        try:
            from locatorlib import mcp_server
        except ImportError:
            self.skipTest("optional mcp extra not installed")
        names = {t.name for t in asyncio.run(mcp_server.mcp.list_tools())}
        self.assertEqual(names, {
            "libs", "status", "book_ref", "book_search", "book_vsearch", "book_chunk", "book_verify",
            "book_page", "book_toc", "topic_list", "topic_read", "topic_search", "topic_lint",
        })


if __name__ == "__main__":
    unittest.main()
