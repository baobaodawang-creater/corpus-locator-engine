# Architecture

`locatorlib` is a small, file-based system. There is no server process apart from
the optional MCP stdio server; every command opens the files it needs, does its work
and exits.

## Modules

| Module | Role |
|---|---|
| `core.py` | Registry, root guard, chunkers (PDF via `pdftotext`, PDF text export, EPUB, HTML, Markdown, TXT), page rules, index build, search, verify, live page extraction, fidelity, personal-data scan, and the core CLI commands. Standard library only. |
| `engine.py` | `Library` handle (one registered library + its derived-data folder), variant/glossary expansion, grouped search (`gsearch`), hybrid vector search (`vsearch`), chunk reader, glossary lint, outline reader, status, and the `loclib` entry point (which forwards core commands to `core.main`). |
| `topics.py` | Topic-page parser and lint. |
| `toc.py` | Outline builder (section headings, or table-of-contents pages with dotted leaders, checked against the body pages). |
| `reftables.py` | Read-only lookup over hand-built JSON reference tables. |
| `vector.py` | Optional: embeddings (MLX), `sqlite-vec` index, RRF fusion, recall evaluation. |
| `query_translation.py` | Optional: local model that turns a Chinese query into English search words and re-ranks a bounded candidate list. |
| `mcp_server.py` | Optional: MCP tools over stdio (FastMCP, `mcp<2`). |

## Files on disk

```
registry.json                      {"libs": {"<name>": "<root>"}, "forbidden_root_parts": [...]}
<root>/                            one library; nothing outside it can be indexed
  _index/library.json              hand-written manifest (tracked)
  _index/<name>.sqlite             generated index
  _index/chunks.jsonl              generated copy of all chunks
  _index/build-log.jsonl           one line per build
  _index/BUILD_REPORT.md           generated counts (kept if edited by hand)
derived/                           LOCLIB_DATA; must be outside every root
  topics.json                      {"<name>": "<topic folder>"}
  <name>/glossary.tsv              concept_id, 词形 (form), source_id, 片段号 (chunk id), 标记 (tag), 备注 (note)
  <name>/glossary.check.json       last passing glossary lint, bound to index + glossary hashes
  <name>/toc/<source_id>.json      generated outline, bound to the index hash
  <name>/ref_<table>.json          hand-built reference table
  <name>/vec_e5.sqlite             optional vector index, bound to the index hash
<topic folder>/*.md                topic pages; _lint.json holds the last verdicts
```

Every derived file records the SHA-256 of the index it was built from. `loclib status`
reports each one as current, stale or not built, and prints the command to rebuild.

## Manifest and data model

A source entry in `library.json`:

```json
{
  "source_id": "manual",
  "title": "Operations Manual (PDF text export)",
  "path": "manual_export.txt",
  "format": "pdf_text_export",
  "tier": "A",
  "role": "source_text",
  "quote_policy": "short_quote_only",
  "must_verify_with": "manual_export.txt",
  "lang": "en",
  "page_rule": {"type": "offset", "print_eq_pdf_minus": 2, "first_numbered_pdf": 3},
  "known_errata": [{"page": 2, "note": "..."}]
}
```

- `path` may be a file, a directory, a glob, a list, or a comma-separated list; every
  resolved file passes the root guard and the manifest `exclude` list.
- `format`: `pdf_text`, `pdf_text_export`, `epub`, `html`/`htm`, `md`, `txt`,
  `verify_only` (registered as a verification target, not chunked).
- `role` in `commentary`, `translation`, `notes`, `modern_illustration` marks the
  source as derivative (`non_original`).
- `must_verify_with` names another source id or a path; `verify` and `page` use it to
  find the original that a transcription or extract must be checked against.
- Optional per-library keys: `exclude`, `search_char_groups`, `sensitive_patterns`,
  `guide_source_names`, `topics_strict_quote_policy`, `zh_query_translation`.

A chunk row:

```
chunk_id, source_id, page_print, page_pdf, page_est, section, kind, text,
lang, tier, role, quote_policy, must_verify_with, verification_state
```

`chunk_id` is `<source_id>_<5-digit sequence>`. `kind` is one of 正文 (body),
注 (note), 表 (table), 图 (figure), 标题 (heading), 其他 (other). `verification_state`
is always `locator_only`. The text is stored exactly as extracted.

## Build

1. Resolve the library root from the registry and reject `all`, unknown names and
   roots inside forbidden directories.
2. Take an exclusive `flock` on `_index/`.
3. Validate every manifest path, `must_verify_with` path and CSV page map against the
   root guard before reading anything.
4. Chunk each source. PDFs are split on form feeds; running headers (short lines on
   the edges of several pages) and bare page numbers are dropped; paragraphs are merged
   to 400-1800 characters without crossing a page. Markdown keeps the heading path as
   `section` and reads page markers. HTML keeps `[Lstart-Lend]` source line ranges.
   EPUB follows the OPF spine and `page_N` anchors.
5. Write `sources`, `chunks` and an FTS5 table (`tokenize='trigram'`) whose `section`
   and `text` columns hold NFKC + `search_char_groups` normalised copies.
6. `PRAGMA integrity_check`, then `os.replace` the temporary file over the index.

## Search

- Query length after normalisation >= 3: FTS5 `MATCH` with `bm25` (section weighted
  higher), adjusted by role (source text before commentary before notes), by a match
  in the section title and by match count.
- Query length < 3: `LIKE` over the normalised text through a registered SQL function.
- The top window is diversified: one chunk with a known erratum and the best chunk of
  every other matching source are kept visible.
- `gsearch` runs this once per spelling variant (and glossary form), merges by best
  rank and groups by source, listing sources with zero hits explicitly.
- `vsearch` (optional) fuses lexical and vector rankings by RRF; a cross-lingual
  glossary bridge and an optional local translation step add more candidate lists.

## Page rules

| Rule | Manifest | PDF -> printed | printed -> PDF |
|---|---|---|---|
| `offset` | `print_eq_pdf_minus`, `first_numbered_pdf` | `pdf - N` | `print + N` |
| `spread` | `right_eq: "2*pdf-C"` | right page `2*pdf - C`, left page `+1` | `(print + C) / 2`, side by parity |
| `csv` | `path` to a CSV with print/pdf columns | lookup, else nearest lower row + distance | same, `page_est = true` |
| `markers` | `pattern` regex with one page group | from the marker in the text | via the target source's rule |

## Checks

- `fidelity`: per text-layer source, sample chunks with a fixed seed, re-extract the
  original with the same cleaning, strip whitespace and markup locators, and require
  each chunk to be a substring.
- `grep-personal`: built-in regex detectors plus optional private literals; per-library
  exemption regexes; exit code 2 on any hit.
- `glossary lint`: every 【書】 row must point at a chunk that contains the form; every
  【議】 row must be signed and dated.
- `topic lint`: page header with library name and author/date; exactly one guide
  section and one entries section; entry ids unique and matching their tag; quotes
  found verbatim (whitespace-insensitive) in the cited chunk or across exactly two
  adjacent chunks of one source; page labels match the chunk; quote policy respected;
  declared OCR corrections allowed only with a crop-image path that exists.
