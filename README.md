# corpus-locator-engine (`locatorlib`)

A local search engine for people who quote from books. It indexes several
**mutually isolated** libraries of PDFs, PDF text exports, EPUBs, HTML, Markdown and
plain text into SQLite FTS5, and answers every query with a **locator**: source,
printed page, PDF page, section and a command to open the original. A hit is never
treated as evidence; the tool always sends you back to the original page.

This is the generic core extracted from a private working setup that I use for
research on a set of historical texts. The corpora, the topic pages written for them,
private configuration and several domain-specific modules are **not** included.
What is here runs on its own against the two small sample libraries in `examples/`.

## What problem it solves

When you work from scanned books and their transcriptions, full-text search gives you
text that is easy to quote wrongly: OCR errors, a page number that is off by the length
of the front matter, a translation or commentary mistaken for the source, or results
from an unrelated corpus mixed into the answer. `locatorlib` keeps those distinctions
in the data model and refuses the operations that would blur them.

## Design points

- **One engine, many isolated libraries.** `registry.json` maps a library name to a
  root directory. Every command takes exactly one library. `all`, `*` and `any` are
  rejected; there is no cross-library search, and each library has its own SQLite file
  inside its own root.
- **Source / chunk model.** Each library has a hand-written manifest
  (`<root>/_index/library.json`) listing its sources. Every source carries a `tier`
  (your own grading of how authoritative it is), a `role` (`source_text`,
  `structured_extract`, `transcription`, `translation`, `commentary`, `notes`,
  `verify_only`, ...), a `quote_policy` and a `must_verify_with` target. Chunks inherit
  these fields. Derivative roles are flagged `non_original` and printed with the
  prefix 【非原件】 ("not the original").
- **CJK and English in one index.** SQLite FTS5 with the `trigram` tokenizer, so
  Chinese text without word boundaries and English words both work. Queries shorter
  than three characters cannot use a trigram index; they fall back to a `LIKE` scan
  with the same normalisation.
- **Simplified / traditional variants.** `gsearch` expands a query into its
  simplified, traditional and common variant spellings (OpenCC plus a small variant
  table), and optionally through a per-library glossary (`glossary.tsv`) that links,
  for example, a Chinese term to its English equivalent. A library can also declare
  one-to-one search character groups (`search_char_groups`) for OCR look-alikes; these
  are applied only to the FTS shadow text, never to the stored text.
- **Printed page vs. PDF page.** Four page rules per source:
  `offset` (printed = PDF - N, from a first numbered PDF page),
  `spread` (two printed pages per scanned PDF page, left/right side reported),
  `csv` (an explicit page map; results marked `page_est`), and
  `markers` (page markers such as `〔p.12〕` inside a transcription).
- **Locator only.** Every hit has `verification_state: "locator_only"`.
  `loclib verify` prints the original file, the printed and PDF page and a command to
  open that page (`loclib page`, `pdftoppm`, or `sed -n` with HTML line ranges).
  `loclib page` re-extracts a page live from the original, not from the index.
- **Root guard.** Every path read from a manifest or a command is resolved inside
  the library root: `..`, absolute paths outside the root and symlinks that escape the
  root are rejected. Derived data and topic folders must lie outside every root.
- **Atomic build.** The index is written to a temporary SQLite file in the same
  directory, checked with `PRAGMA integrity_check`, then renamed over the old one under
  an exclusive directory lock. A failed build leaves the previous index in place.
- **Fidelity sampling.** `loclib fidelity <lib>` samples chunks from each text-layer
  source, re-extracts the original and checks that every sampled chunk appears in it
  (whitespace-insensitive). Text sources are expected to reach 100%; derivative
  sources are skipped and transcriptions of scans are listed for manual checking.
- **Known errata travel with hits.** `known_errata` entries in the manifest (per
  source, optionally per printed page) are attached to every hit and to `verify`.
- **Personal-data check.** `loclib grep-personal <lib>` scans the index for e-mail
  addresses, phone numbers and timestamped dates, plus optional private literal
  strings from a file that must be mode 600; it exits non-zero on any hit.
  Manifests can also list `sensitive_patterns`, whose snippets are hidden unless
  `--show-sensitive` is given.
- **Topic pages.** A topic page is a Markdown file that lines up what several sources
  say about one question. Entries are tagged (【書】 quote, 【異】 relation between two
  quotes, 【議】 signed author remark, 【驗】 pointer to a check record).
  `loclib topic lint` re-checks every quote verbatim against the chunk it cites, the
  printed and PDF page labels, adjacency of two-chunk quotes and the quote policy, and
  stores the verdict with the hashes of the page and the index.
- **Outline and reference tables.** `loclib toc build` derives a per-source outline
  from section headings or from table-of-contents pages; `loclib ref` reads
  hand-built JSON tables whose every entry points back to a chunk.
- **Optional vector layer.** `loclib build-vector` / `vsearch` add multilingual
  embeddings (`multilingual-e5-large` or `bge-m3`) in a `sqlite-vec` file and fuse
  them with the lexical ranking by Reciprocal Rank Fusion (K=60). This layer uses MLX
  and therefore runs on Apple silicon only; it is an optional extra (see below).
- **MCP server.** `loclib-mcp` exposes the read-only lookups (search, chunk, verify,
  page, outline, topics, status) as MCP tools over stdio, so an AI coding agent can
  query a library without getting a cross-library or configuration-changing tool.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the data model and file layout.

## Install

Python 3.11 or newer, macOS or Linux (the build lock uses `fcntl`).

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[mcp,test]"
```

`pdftotext` and `pdftoppm` (poppler) are needed only for PDF sources. The examples
do not use them.

Optional extras, not needed for the examples or the tests:

```bash
pip install -e ".[vector]"      # MLX embeddings + sqlite-vec (Apple silicon)
pip install -e ".[translate]"   # local query translation model for hybrid search (Apple silicon)
```

The vector and translation code loads models from the local Hugging Face cache only
(`local_files_only=True`, `HF_HUB_OFFLINE=1`); it never downloads them by itself.
Download them yourself first, e.g. `huggingface-cli download intfloat/multilingual-e5-large`.

## Quick start with the sample libraries

`examples/` holds two isolated libraries:

- `devnotes`: short bilingual technical notes written for this repository, a PDF
  text export (pages separated by form feeds, `offset` page rule, one known erratum)
  and a commentary source.
- `classics`: two public-domain texts, Tao Yuanming's *The Peach Blossom Spring*
  (traditional characters) and the opening of *Alice's Adventures in Wonderland*
  (HTML). See `examples/libs/classics/SOURCES.md`.

Building writes index files into each library's `_index/` and into `examples/derived/`;
copy `examples/` somewhere else first if you want to keep the checkout clean.

```bash
export LOCLIB_REGISTRY=$PWD/examples/registry.json

loclib libs
loclib index build devnotes
loclib index build classics

loclib search devnotes "trigram tokenizer"     # FTS5 trigram route
loclib search devnotes 索引                     # two characters: LIKE route
loclib search devnotes weekly                   # hit carries its known erratum
loclib gsearch classics 捕鱼为业                 # simplified query finds traditional text
loclib gsearch devnotes 三元组                   # glossary expands to "trigram"
loclib search all trigram                       # rejected: no cross-library search

loclib verify devnotes manual_00004             # where to check it in the original
loclib page devnotes manual --pdf 4             # live page from the original export
loclib fidelity devnotes                        # sampled re-extraction, expect 100%
loclib grep-personal devnotes                   # expect 0 hits

loclib glossary lint devnotes
loclib topic lint devnotes
loclib topic read devnotes short-queries
loclib toc build devnotes
loclib ref devnotes --table terms --query spread
loclib status devnotes
```

MCP server (stdio), for an agent configuration:

```json
{"command": "loclib-mcp", "env": {"LOCLIB_REGISTRY": "/path/to/registry.json"}}
```

## Configuration

| Setting | Default | Meaning |
|---|---|---|
| `LOCLIB_REGISTRY` | `./registry.json` | Registry: `{"libs": {"name": "root"}}`; relative roots are resolved against the registry file. Optional `forbidden_root_parts`. |
| `LOCLIB_DATA` | `derived/` next to the registry | Derived data: `glossary.tsv`, outlines, vectors, reference tables, `topics.json`. Must be outside every library root. |
| `LOCLIB_PERSONAL_PATTERNS` | `~/.config/locatorlib/personal_patterns.json` | Optional private literals for `grep-personal` (mode 600). |

## Tests

```bash
python -m pytest -q
```

The suite builds the two sample libraries in a temporary directory and covers: index
build and atomic replacement, trigram and two-character `LIKE` search,
simplified/traditional and glossary expansion, known errata, derivative marking,
cross-library and path-escape rejection (`..`, absolute path, symlink, neighbouring
library, manifest pointing outside), all four page rules (including an EPUB with a CSV
map), live page extraction, `verify`, fidelity (pass and detected drift), the
personal-data scan, topic-page lint (pass and altered quote), reference tables,
RRF fusion and the MCP tool list. It does not download models or touch the network.

## Not included, and known limitations

- Extracted from a private working setup; data, topic pages, private configuration
  and domain-specific modules (structured lookups and checklists built for one
  particular corpus) are not included. Several commands that depended on them were
  removed from the CLI and the MCP server.
- The vector layer, query translation and re-ranking are not exercised by the test
  suite and were not run in this export. They need MLX (Apple silicon) and
  pre-downloaded models.
- PDF handling relies on `pdftotext`; the tests cover page logic through a PDF text
  export, not through real PDF files. Scanned PDFs without a text layer are only
  located, not read; OCR is out of scope.
- Ranking (role bonuses, section bonuses, diversification across sources) is
  hand-tuned; no retrieval quality numbers are claimed here.
- Chunk ids are sequential per source, so editing a source and rebuilding can move
  ids. Topic-page lint reports this instead of silently re-pointing.
- Single-user local tool. The only concurrency control is a directory lock during
  builds. No Windows support.
- Some CLI messages, the topic-page markup and glossary column names are in Chinese,
  because the tool was built for Chinese and English sources side by side.

Built with AI coding agents in the loop; design, review and acceptance by the author.

## License

MIT, see [LICENSE](LICENSE).
