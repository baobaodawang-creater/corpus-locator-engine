#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""locatorlib core — single-library local locator engine (standard library only).

Rules the code enforces:
1. locator_only: every hit says where to look, it is not evidence; check the original page before quoting.
2. One corpus per library, hard isolation: no cross-library search, no `all` library.
3. Root guard: only files inside the registered library root can be indexed or opened;
   `..`, absolute paths outside the root and symlinks that escape it are rejected.
4. Source tier + role are kept on every chunk; derivative roles (commentary/translation/notes)
   are marked 【非原件】 ("not the original") in output.
5. Indexed text is never rewritten: no character conversion, no OCR "fixes". Search-time
   normalisation happens only in the FTS shadow column.
6. Personal data must not enter an index; `grep-personal` checks for it and exits non-zero on a hit.
7. Offline; standard library only (plus the external `pdftotext` binary for PDF sources).
"""

from __future__ import annotations

import argparse
import hashlib
import shlex
from bisect import bisect_right
import contextlib
import csv
import fcntl
import fnmatch
import html
import html.parser
import json
import os
import posixpath
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Iterable

# ============================================================================
# Constants
# ============================================================================

MIN_CHUNK_CHARS = 400
MAX_CHUNK_CHARS = 1800

INDEX_DIRNAME = "_index"
MANIFEST_FILENAME = "library.json"
CHUNKS_JSONL_FILENAME = "chunks.jsonl"
BUILD_LOG_FILENAME = "build-log.jsonl"
BUILD_REPORT_FILENAME = "BUILD_REPORT.md"

DEFAULT_REGISTRY_FILENAME = "registry.json"

# A library root may never sit inside one of these directories. Extend per
# installation with "forbidden_root_parts" in registry.json (e.g. folders that
# hold private notes or chat logs that must never be indexed).
FORBIDDEN_ROOT_PARTS = {".ssh", ".gnupg"}

DISCARD_LINE_PATTERNS = [
    re.compile(r"^\d{1,4}$"),
    re.compile(r"^[ivxlcdmIVXLCDM]{1,6}$"),
]

DERIVATIVE_ROLES = {"commentary", "translation", "notes", "modern_illustration"}
VALID_KINDS = {"正文", "注", "表", "图", "标题", "其他"}
SENSITIVE_REDACTED_SNIPPET = "[snippet hidden: matches this library's sensitive_patterns; use --show-sensitive, or read it via chunk / verify]"


# ============================================================================
# Helpers and root guard
# ============================================================================

def find_binary(name: str) -> str | None:
    """Locate binary on PATH or common macOS Homebrew locations."""
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin"):
        candidate = os.path.join(prefix, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def load_registry(registry_path: Path | None = None) -> dict[str, Any]:
    """Load registry.json: explicit path, else $LOCLIB_REGISTRY, else ./registry.json."""
    path = Path(
        registry_path or os.environ.get("LOCLIB_REGISTRY") or Path.cwd() / DEFAULT_REGISTRY_FILENAME
    ).expanduser().resolve()
    if not path.is_file():
        raise ValueError(f"Registry file not found: {path} (set LOCLIB_REGISTRY or pass --registry)")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "libs" not in data or not isinstance(data["libs"], dict):
        raise ValueError(f"Invalid registry format in {path}")
    # Relative library roots are resolved against the registry file's directory.
    data["_registry_dir"] = str(path.parent)
    return data


def lib_root_path(registry: dict[str, Any], lib_slug: str) -> Path:
    """Registered root of one library as an absolute path (no validation)."""
    raw_root = Path(registry["libs"][lib_slug]).expanduser()
    if not raw_root.is_absolute():
        raw_root = Path(registry.get("_registry_dir") or Path.cwd()) / raw_root
    return raw_root.resolve()


def resolve_lib_root(lib_slug: str, registry: dict[str, Any]) -> Path:
    """Validate library slug against registry and enforce root safety."""
    if not lib_slug or lib_slug.lower() in {"all", "*", "any"}:
        raise ValueError(f"Cross-library operation rejected: {lib_slug!r} (one corpus per library, no cross-library search)")
    libs = registry.get("libs", {})
    if lib_slug not in libs:
        raise ValueError(f"Unknown library slug {lib_slug!r}; registered libs: {sorted(libs.keys())}")
    raw_root = Path(libs[lib_slug]).expanduser()
    if not raw_root.is_absolute():
        raw_root = Path(registry.get("_registry_dir") or Path.cwd()) / raw_root
    if not raw_root.exists() or not raw_root.is_dir():
        raise ValueError(f"Library root directory does not exist: {raw_root}")
    resolved_root = raw_root.resolve()
    forbidden = FORBIDDEN_ROOT_PARTS | set(registry.get("forbidden_root_parts") or [])
    if set(resolved_root.parts) & forbidden:
        raise ValueError(f"Library root lies inside a forbidden directory: {resolved_root}")
    return resolved_root


def check_path_in_root(lib_root: Path, rel_or_abs: str | Path) -> Path:
    """Enforce root guard: reject '..', paths outside lib_root, and symlinks escaping lib_root."""
    if rel_or_abs is None or str(rel_or_abs).strip() == "":
        raise ValueError("Empty path rejected by root guard")
    raw_str = str(rel_or_abs).strip()
    p = Path(raw_str)
    if ".." in p.parts:
        raise ValueError(f"Path traversal '..' rejected by root guard: {raw_str}")
    root_resolved = lib_root.resolve()
    if p.is_absolute():
        candidate = p
        try:
            candidate.relative_to(lib_root)
        except ValueError:
            try:
                candidate.relative_to(root_resolved)
            except ValueError as exc:
                raise ValueError(f"Absolute path outside library root rejected: {raw_str}") from exc
    else:
        candidate = lib_root / p

    resolved_candidate = candidate.resolve()
    if not resolved_candidate.is_relative_to(root_resolved):
        raise ValueError(f"Path or symlink escapes library root ({root_resolved}): {raw_str} -> {resolved_candidate}")
    return candidate


def to_rel_posix(lib_root: Path, target: Path) -> str:
    root_resolved = lib_root.resolve()
    target_resolved = target.resolve()
    if not target_resolved.is_relative_to(root_resolved):
        raise ValueError(f"Target {target} escapes root {lib_root}")
    return target_resolved.relative_to(root_resolved).as_posix()


def is_excluded(rel_posix: str, excludes: list[str]) -> bool:
    """Check whether a relative POSIX path matches any manifest exclude rule or _index."""
    rel_norm = rel_posix.strip("/")
    parts = rel_norm.split("/") if rel_norm else []
    if INDEX_DIRNAME in parts:
        return True
    basename = parts[-1] if parts else ""
    for pat in excludes:
        pat_norm = pat.strip()
        if not pat_norm:
            continue
        if pat_norm.endswith("/"):
            dir_pat = pat_norm.rstrip("/")
            if rel_norm == dir_pat or rel_norm.startswith(dir_pat + "/") or dir_pat in parts:
                return True
        else:
            if fnmatch.fnmatch(rel_norm, pat_norm) or fnmatch.fnmatch(basename, pat_norm):
                return True
            if rel_norm == pat_norm or rel_norm.startswith(pat_norm + "/"):
                return True
    return False


def index_dir_for(lib_root: Path) -> Path:
    idx = check_path_in_root(lib_root, INDEX_DIRNAME)
    return idx


def db_path_for(lib_root: Path, lib_slug: str) -> Path:
    return index_dir_for(lib_root) / f"{lib_slug}.sqlite"


def manifest_path_for(lib_root: Path) -> Path:
    return index_dir_for(lib_root) / MANIFEST_FILENAME


def load_manifest(lib_root: Path) -> dict[str, Any]:
    mpath = manifest_path_for(lib_root)
    if not mpath.is_file():
        raise FileNotFoundError(f"Manifest not found: {mpath}")
    data = json.loads(mpath.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or "sources" not in data:
        raise ValueError(f"Invalid library.json structure in {mpath}")
    return data


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        json.dump(data, tmp, ensure_ascii=False, indent=2)
        tmp.write("\n")
        tmp_name = tmp.name
    os.replace(tmp_name, path)


@contextlib.contextmanager
def dir_lock(directory: Path):
    """Cross-process exclusive directory lock using fcntl.flock (no stray lock files)."""
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield directory
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def write_jsonl_atomic(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as tmp:
        for row in rows:
            tmp.write(json.dumps(row, ensure_ascii=False) + "\n")
        tmp_name = tmp.name
    os.replace(tmp_name, path)


def append_build_log(lib_root: Path, record: dict[str, Any]) -> None:
    log_path = index_dir_for(lib_root) / BUILD_LOG_FILENAME
    log_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"ts": int(time.time()), **record}
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


# ============================================================================
# Page rules: offset / spread / csv / markers
# ============================================================================

def parse_spread_constant(right_eq: str) -> int:
    """Parse C from '2*pdf-C' or '2*pdf+C'."""
    expr = re.sub(r"\s+", "", right_eq)
    m = re.fullmatch(r"2\*pdf([+\-]\d+)", expr)
    if not m:
        raise ValueError(f"Unsupported spread right_eq formula: {right_eq!r}")
    val = int(m.group(1))
    # right_eq = 2*pdf - C => val = -C => C = -val
    return -val


def spread_print_to_pdf(print_page: int, rule: dict[str, Any]) -> tuple[int, str]:
    """Convert print_page to (pdf_page, '右页'|'左页') using spread rule."""
    right_eq = rule.get("right_eq", "")
    c_val = parse_spread_constant(right_eq)
    if (print_page + c_val) % 2 == 0:
        return (print_page + c_val) // 2, "右页"
    return (print_page - 1 + c_val) // 2, "左页"


def spread_pdf_to_print(pdf_page: int, rule: dict[str, Any]) -> tuple[int, int]:
    """Convert pdf_page to (right_print_page, left_print_page)."""
    c_val = parse_spread_constant(rule.get("right_eq", ""))
    right_p = 2 * pdf_page - c_val
    return right_p, right_p + 1


def load_csv_page_map(lib_root: Path, csv_rel_path: str) -> dict[str, Any]:
    """Load CSV page mapping under root guard."""
    csv_path = check_path_in_root(lib_root, csv_rel_path)
    if not csv_path.is_file():
        raise FileNotFoundError(f"CSV page map not found: {csv_path}")
    print_to_pdf: dict[int, int] = {}
    pdf_to_print: dict[int, int] = {}
    item_to_print: dict[str, int] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            p_raw = (row.get("print_page") or row.get("page_print") or row.get("start_page") or "").strip()
            pdf_raw = (row.get("pdf_page_est") or row.get("pdf_page") or row.get("page_pdf") or "").strip()
            item_raw = (row.get("item") or row.get("epub_file") or row.get("file") or "").strip()
            if p_raw.isdigit() and pdf_raw.isdigit():
                p_int = int(p_raw)
                pdf_int = int(pdf_raw)
                print_to_pdf[p_int] = pdf_int
                pdf_to_print[pdf_int] = p_int
            elif p_raw.isdigit():
                p_int = int(p_raw)
                print_to_pdf.setdefault(p_int, p_int)
            if item_raw and p_raw.isdigit():
                item_to_print[posixpath.basename(item_raw)] = int(p_raw)
    return {
        "print_to_pdf": print_to_pdf,
        "pdf_to_print": pdf_to_print,
        "item_to_print": item_to_print,
        "sorted_print_pages": sorted(print_to_pdf.keys()),
    }


def apply_page_rule_for_pdf(pdf_page: int, page_rule: dict[str, Any] | None, csv_map: dict[str, Any] | None = None) -> int | None:
    """Compute print_page from pdf_page according to page_rule."""
    if not page_rule:
        return None
    rtype = page_rule.get("type")
    if rtype == "offset":
        if pdf_page < page_rule.get("first_numbered_pdf", 1):
            return None
        offset = int(page_rule.get("print_eq_pdf_minus", 0))
        val = pdf_page - offset
        return val if val >= 1 else None
    if rtype == "csv" and csv_map:
        pdf_to_print = csv_map.get("pdf_to_print", {})
        if pdf_page in pdf_to_print:
            return pdf_to_print[pdf_page]
        # Nearest known pdf page <= pdf_page
        known = [k for k in sorted(pdf_to_print.keys()) if k <= pdf_page]
        if known:
            k = known[-1]
            return pdf_to_print[k] + (pdf_page - k)
        return None
    if rtype == "spread":
        right_p, _ = spread_pdf_to_print(pdf_page, page_rule)
        return right_p if right_p >= 1 else None
    return None


def compute_pdf_page_from_print(
    print_page: int | None,
    page_rule: dict[str, Any] | None,
    csv_map: dict[str, Any] | None = None,
    target_source_rule: dict[str, Any] | None = None,
) -> int | None:
    """Compute pdf_page given print_page and either source's page_rule or must_verify_with's page_rule."""
    if print_page is None:
        return None
    rule = target_source_rule or page_rule
    if not rule:
        return None
    rtype = rule.get("type")
    if rtype == "offset":
        page = print_page + int(rule.get("print_eq_pdf_minus", 0))
        return page if page >= rule.get("first_numbered_pdf", 1) else None
    if rtype == "spread":
        pdf_p, _ = spread_print_to_pdf(print_page, rule)
        return pdf_p
    if rtype == "csv" and csv_map:
        p2pdf = csv_map.get("print_to_pdf", {})
        if print_page in p2pdf:
            return p2pdf[print_page]
        known = [k for k in csv_map.get("sorted_print_pages", []) if k <= print_page]
        if known:
            k = known[-1]
            return print_page + (p2pdf[k] - k)
        if csv_map.get("sorted_print_pages"):
            k = csv_map["sorted_print_pages"][0]
            return print_page + (p2pdf[k] - k)
    return None


# ============================================================================
# Chunking and kind classification
# ============================================================================

def classify_md_kind(block_text: str, section: str = "", source_id: str = "") -> str:
    """Classify a Markdown block into 正文 (body) / 注 (note) / 表 (table) / 图 (figure) / 标题 (heading) / 其他 (other)."""
    stripped = block_text.strip()
    if not stripped:
        return "其他"

    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if not lines:
        return "其他"

    if any(re.match(r"^〔[图圖][：:]", ln) for ln in lines) or (len(lines) == 1 and lines[0].startswith("![")):
        return "图"

    if all(ln.startswith("|") for ln in lines):
        return "表"

    if all(ln.startswith(">") for ln in lines):
        first_content = re.sub(r"^>\s*", "", lines[0]).strip()
        if re.match(r"^[（(][注註][）)]", first_content):
            return "注"

    if all(ln.startswith("#") for ln in lines):
        return "标题"

    return "正文"


def split_oversized_text(text: str, max_chars: int = MAX_CHUNK_CHARS) -> list[str]:
    """Split a single paragraph/block that exceeds max_chars without altering characters."""
    if len(text) <= max_chars:
        return [text]
    out: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + max_chars, n)
        if end < n:
            # Try to break at a newline or sentence punctuation within the last 300 chars
            window = text[start:end]
            cut = -1
            for sep in ("\n", "。", "！", "？", ". ", "; ", "；"):
                pos = window.rfind(sep)
                if pos >= max_chars // 2:
                    cut = pos + len(sep)
                    break
            if cut > 0:
                end = start + cut
        piece = text[start:end].strip()
        if piece:
            out.append(piece)
        start = end
    return out


def make_chunk_dict(
    source: dict[str, Any],
    seq: int,
    text: str,
    section: str,
    kind: str,
    page_print: int | None,
    page_pdf: int | None,
    page_est: bool = False,
) -> dict[str, Any]:
    return {
        "chunk_id": f"{source['source_id']}_{seq:05d}",
        "source_id": source["source_id"],
        "page_print": page_print,
        "page_pdf": page_pdf,
        "page_est": bool(page_est),
        "section": section,
        "kind": kind if kind in VALID_KINDS else "正文",
        "text": text,
        "lang": source.get("lang", "mixed"),
        "tier": source.get("tier", ""),
        "role": source.get("role", "source_text"),
        "quote_policy": source.get("quote_policy", "short_quote_only"),
        "must_verify_with": source.get("must_verify_with", ""),
        "verification_state": "locator_only",
    }


# ----------------------------------------------------------------------------
# PDF chunking: split pages on \f, paragraphs on blank lines, merge to 400-1800 chars, never across pages
# ----------------------------------------------------------------------------

def page_export(path: Path) -> list[str]:
    raw = path.read_bytes().decode('utf-8', errors='strict')
    if not raw.endswith('\f'):
        raise ValueError('PDF text export must end with a form feed (\\f) after the last page')
    return raw[:-1].split('\f')


def extract_pdf_pages_raw(pdf_path: Path) -> list[str]:
    pdftotext = find_binary("pdftotext")
    if not pdftotext:
        raise RuntimeError("pdftotext binary not found")
    proc = subprocess.run(
        [pdftotext, str(pdf_path), "-"],
        capture_output=True,
        timeout=300,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"pdftotext failed ({proc.returncode}): {err}")
    raw = proc.stdout.decode("utf-8", errors="replace")
    pages = raw.split("\x0c")
    if pages and not pages[-1].strip():
        pages = pages[:-1]
    return pages


def detect_pdf_running_headers(pages: list[str]) -> set[str]:
    """Identify short lines appearing at the top/bottom of >= 4 pages."""
    counts: dict[str, int] = {}
    for page in pages:
        lines = [ln.strip() for ln in page.splitlines() if ln.strip() and not ln.strip().isdigit()]
        edge_lines = set(lines[:2] + lines[-2:]) if lines else set()
        for ln in edge_lines:
            if 2 <= len(ln) <= 80 and not ln.isdigit():
                counts[ln] = counts.get(ln, 0) + 1
    threshold = 4 if len(pages) >= 10 else 3
    return {ln for ln, c in counts.items() if c >= threshold}


def clean_pdf_page_lines(page_text: str, running_headers: set[str]) -> tuple[str, int, list[str]]:
    """Strip pure digit page numbers and repeated running headers from a single PDF page."""
    kept: list[str] = []
    matched_headers: list[str] = []
    discarded = 0
    lines = page_text.splitlines()
    for idx, raw_ln in enumerate(lines):
        s = raw_ln.strip()
        if not s:
            kept.append("")
            continue
        is_edge = idx < 3 or idx >= len(lines) - 3
        if any(pat.fullmatch(s) for pat in DISCARD_LINE_PATTERNS) and is_edge:
            discarded += 1
            continue
        if s in running_headers and is_edge:
            discarded += 1
            if s not in matched_headers:
                matched_headers.append(s)
            continue
        kept.append(raw_ln.rstrip())
    return "\n".join(kept).strip(), discarded, matched_headers


def chunk_pdf_source(
    lib_root: Path,
    source: dict[str, Any],
    start_seq: int = 1,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    pdf_path = check_path_in_root(lib_root, source["path"])
    pages = page_export(pdf_path) if source.get("format") == "pdf_text_export" else extract_pdf_pages_raw(pdf_path)
    running_headers = detect_pdf_running_headers(pages)
    page_rule = source.get("page_rule")
    csv_map = (
        load_csv_page_map(lib_root, page_rule["path"])
        if isinstance(page_rule, dict) and page_rule.get("type") == "csv"
        else None
    )

    chunks: list[dict[str, Any]] = []
    seq = start_seq
    total_discarded_lines = 0
    current_section = source.get("title", source["source_id"])

    for page_idx, raw_page in enumerate(pages):
        page_pdf = page_idx + 1
        cleaned_page, discarded, page_headers = clean_pdf_page_lines(raw_page, running_headers)
        total_discarded_lines += discarded
        if page_headers:
            current_section = " > ".join(page_headers[:2])
        if not cleaned_page:
            continue

        page_print = apply_page_rule_for_pdf(page_pdf, page_rule, csv_map)
        paras = [p.strip() for p in re.split(r"\n\s*\n", cleaned_page) if p.strip()]
        if not paras:
            continue

        # Update section if page starts with a clear chapter/part heading
        first_line = paras[0].splitlines()[0].strip()
        if re.match(r"^(Chapter\s+\d+|CHAPTER\s+\d+|Part\s+[A-Z0-9]+|PART\s+[A-Z0-9]+|Appendix|Bibliography|Introduction|Index|Contents)", first_line):
            current_section = first_line[:120]

        page_buffers: list[str] = []
        buf = ""
        for para in paras:
            if not buf:
                if len(para) <= MAX_CHUNK_CHARS:
                    buf = para
                else:
                    page_buffers.extend(split_oversized_text(para, MAX_CHUNK_CHARS))
            elif len(buf) + 2 + len(para) <= MAX_CHUNK_CHARS:
                buf = buf + "\n\n" + para
                if len(buf) >= MIN_CHUNK_CHARS:
                    page_buffers.append(buf)
                    buf = ""
            else:
                page_buffers.append(buf)
                if len(para) <= MAX_CHUNK_CHARS:
                    buf = para
                else:
                    page_buffers.extend(split_oversized_text(para, MAX_CHUNK_CHARS))
                    buf = ""
        if buf:
            if len(buf) < MIN_CHUNK_CHARS and page_buffers and len(page_buffers[-1]) + 2 + len(buf) <= MAX_CHUNK_CHARS:
                page_buffers[-1] = page_buffers[-1] + "\n\n" + buf
            else:
                page_buffers.append(buf)

        for text_piece in page_buffers:
            chunks.append(
                make_chunk_dict(
                    source=source,
                    seq=seq,
                    text=text_piece,
                    section=current_section,
                    kind="正文",
                    page_print=page_print,
                    page_pdf=page_pdf,
                    page_est=bool(isinstance(page_rule, dict) and page_rule.get("type") == "csv"),
                )
            )
            seq += 1

    stats = {
        "pages": len(pages),
        "discarded_header_footer_lines": total_discarded_lines,
        "running_headers_sample": sorted(running_headers)[:10],
    }
    return chunks, stats


# ----------------------------------------------------------------------------
# EPUB 切块（架构 §4：zipfile 读 OPF spine 顺序，section = <item> > <最近标题>）
# ----------------------------------------------------------------------------

class EPUBItemParser(html.parser.HTMLParser):
    """Parse an EPUB XHTML item into structured blocks with headings and page_N anchors."""

    BLOCK_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "blockquote", "div", "tr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[dict[str, Any]] = []
        self._skip_depth = 0
        self._cur_tag: str | None = None
        self._cur_text: list[str] = []
        self._cur_pages: list[int] = []
        self._cur_has_img: bool = False

    def _flush_block(self) -> None:
        if self._cur_tag is None:
            return
        txt = re.sub(r"[ \t\r\f\v]+", " ", "".join(self._cur_text)).strip()
        if txt or self._cur_pages or self._cur_has_img:
            self.blocks.append(
                {
                    "tag": "sep" if (not txt and self._cur_has_img) else self._cur_tag,
                    "text": txt,
                    "pages": list(self._cur_pages),
                }
            )
        self._cur_tag = None
        self._cur_text = []
        self._cur_pages = []
        self._cur_has_img = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style"}:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        attr_dict = {k.lower(): (v or "") for k, v in attrs}
        # Detect <a id="page_39"/> or epub pagebreak
        aid = attr_dict.get("id", "") or attr_dict.get("name", "")
        m_page = re.match(r"^page_(\d+)$", aid, re.I)
        if m_page:
            pnum = int(m_page.group(1))
            if self._cur_tag is not None:
                self._cur_pages.append(pnum)
            else:
                self.blocks.append({"tag": "anchor", "text": "", "pages": [pnum]})
        if t in self.BLOCK_TAGS:
            if self._cur_tag is not None:
                self._flush_block()
            self._cur_tag = t
        elif t in {"img", "hr"}:
            if self._cur_tag is not None:
                self._cur_has_img = True
            else:
                self.blocks.append({"tag": "sep", "text": "", "pages": []})
        elif t == "br" and self._cur_tag is not None:
            self._cur_text.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style"} and self._skip_depth:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if t == self._cur_tag:
            self._flush_block()

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            if self._cur_tag is None:
                if data.strip():
                    self._cur_tag = "p"
                    self._cur_text.append(data)
            else:
                self._cur_text.append(data)


def read_epub_spine_items(epub_path: Path) -> list[tuple[str, str]]:
    """Return [(item_filename, raw_html), ...] in OPF spine order."""
    with zipfile.ZipFile(epub_path) as zf:
        names = set(zf.namelist())
        opf_path: str | None = None
        if "META-INF/container.xml" in names:
            try:
                c_root = ET.fromstring(zf.read("META-INF/container.xml"))
                ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
                rf = c_root.find(".//c:rootfile", ns)
                if rf is not None:
                    opf_path = rf.get("full-path")
            except ET.ParseError:
                opf_path = None
        if not opf_path:
            opfs = [n for n in sorted(names) if n.lower().endswith(".opf")]
            opf_path = opfs[0] if opfs else None

        items: list[tuple[str, str]] = []
        if opf_path and opf_path in names:
            opf_dir = posixpath.dirname(opf_path)
            try:
                opf_root = ET.fromstring(zf.read(opf_path))
            except ET.ParseError:
                opf_root = None
            if opf_root is not None:
                ns_opf = {"opf": "http://www.idpf.org/2007/opf"}
                manifest_map: dict[str, tuple[str, str]] = {}
                for el in opf_root.findall(".//opf:manifest/opf:item", ns_opf) or opf_root.findall(".//manifest/item"):
                    iid = el.get("id")
                    href = el.get("href")
                    mtype = el.get("media-type", "")
                    if iid and href:
                        manifest_map[iid] = (href, mtype)
                spine = opf_root.find(".//opf:spine", ns_opf)
                if spine is None:
                    spine = opf_root.find(".//spine")
                idrefs = (
                    [ref.get("idref") for ref in (spine.findall("opf:itemref", ns_opf) or spine.findall("itemref"))]
                    if spine is not None
                    else []
                )
                for idref in idrefs:
                    entry = manifest_map.get(idref or "")
                    if not entry:
                        continue
                    href, mtype = entry
                    if mtype and "html" not in mtype and "xml" not in mtype:
                        continue
                    zpath = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href
                    if zpath in names:
                        raw = zf.read(zpath).decode("utf-8", errors="replace")
                        items.append((posixpath.basename(href), raw))
        if not items:
            for name in sorted(names):
                if name.lower().endswith((".xhtml", ".html", ".htm")):
                    raw = zf.read(name).decode("utf-8", errors="replace")
                    items.append((posixpath.basename(name), raw))
    return items


def chunk_epub_source(
    lib_root: Path,
    source: dict[str, Any],
    start_seq: int = 1,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    epub_path = check_path_in_root(lib_root, source["path"])
    spine_items = read_epub_spine_items(epub_path)
    page_rule = source.get("page_rule")
    use_csv = isinstance(page_rule, dict) and page_rule.get("type") == "csv"
    csv_map = load_csv_page_map(lib_root, page_rule["path"]) if use_csv else None

    chunks: list[dict[str, Any]] = []
    seq = start_seq

    for item_name, raw_html in spine_items:
        parser = EPUBItemParser()
        parser.feed(raw_html)
        parser._flush_block()

        # Find first page anchor in this item
        first_item_page: int | None = None
        if csv_map and item_name in csv_map.get("item_to_print", {}):
            first_item_page = csv_map["item_to_print"][item_name]
        for b in parser.blocks:
            if b["pages"]:
                first_item_page = b["pages"][0]
                break
        last_known_print_page: int | None = first_item_page

        current_heading = ""
        buf_paras: list[str] = []
        buf_page: int | None = last_known_print_page
        buf_section = item_name

        def flush_epub_buf() -> None:
            nonlocal buf_paras, seq
            if not buf_paras:
                return
            joined = "\n\n".join(buf_paras).strip()
            buf_paras = []
            if not joined:
                return
            p_print = buf_page
            p_pdf = compute_pdf_page_from_print(p_print, page_rule, csv_map) if (use_csv and p_print is not None) else None
            for piece in split_oversized_text(joined, MAX_CHUNK_CHARS):
                chunks.append(
                    make_chunk_dict(
                        source=source,
                        seq=seq,
                        text=piece,
                        section=buf_section,
                        kind="正文",
                        page_print=p_print,
                        page_pdf=p_pdf,
                        page_est=use_csv and (p_print is not None),
                    )
                )
                seq += 1

        for b in parser.blocks:
            tag = b["tag"]
            txt = b["text"].strip()
            if tag == "sep" and not txt:
                if sum(len(x) + 2 for x in buf_paras) >= MIN_CHUNK_CHARS:
                    flush_epub_buf()
                if b["pages"]:
                    last_known_print_page = b["pages"][-1]
                if not buf_paras:
                    buf_page = last_known_print_page
                continue
            if b["pages"]:
                last_known_print_page = b["pages"][-1]
                if not buf_paras:
                    buf_page = last_known_print_page
            if not txt:
                continue
            if tag in {"h1", "h2", "h3", "h4"}:
                if sum(len(x) for x in buf_paras) >= MIN_CHUNK_CHARS:
                    flush_epub_buf()
                current_heading = txt[:160]
                buf_section = f"{item_name} > {current_heading}" if current_heading else item_name
                if not buf_paras:
                    buf_page = last_known_print_page
                buf_paras.append(txt)
                continue

            new_section = f"{item_name} > {current_heading}" if current_heading else item_name
            cur_len = sum(len(x) + 2 for x in buf_paras)
            if buf_paras and (
                new_section != buf_section
                or (cur_len + len(txt) > MAX_CHUNK_CHARS)
            ):
                flush_epub_buf()
                buf_section = new_section
                buf_page = last_known_print_page

            if not buf_paras:
                buf_section = new_section
                buf_page = last_known_print_page
            buf_paras.append(txt)

        flush_epub_buf()

    return chunks, {"spine_items": len(spine_items)}


# ----------------------------------------------------------------------------
# HTML chunking (keeps source line anchors [Lstart-Lend])
# ----------------------------------------------------------------------------

def read_html_text(path: Path, source: dict[str, Any]) -> str:
    encoding = source.get("encoding", "utf-8-sig")
    text = path.read_bytes().decode(encoding, errors="strict")
    return text.replace("\r\n", "\n").replace("\r", "\n")


class HTMLWitness(html.parser.HTMLParser):
    """Independent visible-text stream for fidelity; no heading or chunk buffering."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head", "noscript"}:
            self.skip += 1

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head", "noscript"} and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


class HTMLFileParser(html.parser.HTMLParser):
    """Parse a standalone HTML/HTM file into text blocks with exact source line spans."""

    BLOCK_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "blockquote", "div", "tr", "pre", "dt", "dd"}
    SKIP_TAGS = {"script", "style", "head", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[dict[str, Any]] = []
        self._skip_depth = 0
        self._cur_tag: str | None = None
        self._cur_text: list[str] = []
        self._cur_start_line: int | None = None
        self._cur_end_line: int | None = None

    def _flush_block(self) -> None:
        if self._cur_tag is None:
            return
        txt = re.sub(r"[ \t\r\f\v]+", " ", "".join(self._cur_text)).strip()
        if txt:
            s_line = self._cur_start_line or 1
            e_line = max(s_line, self._cur_end_line or s_line)
            self.blocks.append(
                {
                    "tag": self._cur_tag,
                    "text": txt,
                    "start_line": s_line,
                    "end_line": e_line,
                }
            )
        self._cur_tag = None
        self._cur_text = []
        self._cur_start_line = None
        self._cur_end_line = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        lineno = self.getpos()[0]
        if t in self.BLOCK_TAGS:
            if self._cur_tag is not None:
                self._flush_block()
            self._cur_tag = t
            self._cur_start_line = lineno
            self._cur_end_line = lineno
        elif t == "br" and self._cur_tag is not None:
            self._cur_text.append("\n")
            self._cur_end_line = max(self._cur_end_line or lineno, lineno)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        lineno = self.getpos()[0]
        if t == self._cur_tag:
            self._cur_end_line = max(self._cur_end_line or lineno, lineno)
            self._flush_block()

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        lineno = self.getpos()[0]
        end_ln = lineno + data.count("\n")
        if self._cur_tag is None:
            if data.strip():
                self._cur_tag = "p"
                self._cur_start_line = lineno
                self._cur_end_line = end_ln
                self._cur_text.append(data)
        else:
            if not self._cur_text and data.strip():
                self._cur_start_line = lineno
            self._cur_text.append(data)
            if data.strip():
                self._cur_end_line = max(self._cur_end_line or end_ln, end_ln)


def chunk_html_source(
    lib_root: Path,
    source: dict[str, Any],
    excludes: list[str] | None = None,
    start_seq: int = 1,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    files = resolve_source_files(lib_root, source, excludes or [])
    chunks: list[dict[str, Any]] = []
    seq = start_seq
    total_blocks = 0

    for html_path in files:
        raw_html = read_html_text(html_path, source)
        parser = HTMLFileParser()
        parser.feed(raw_html)
        parser._flush_block()
        total_blocks += len(parser.blocks)

        fname = html_path.name
        headings: dict[int, str] = {}
        buf_paras: list[str] = []
        buf_start_line: int | None = None
        buf_end_line: int | None = None
        buf_base_section = fname

        def current_base_section() -> str:
            parts = [fname]
            for lvl in sorted(headings.keys()):
                parts.append(headings[lvl])
            return " > ".join(parts)

        def flush_html_buf() -> None:
            nonlocal buf_paras, buf_start_line, buf_end_line, seq
            if not buf_paras:
                return
            joined = "\n\n".join(buf_paras).strip()
            s_ln = buf_start_line or 1
            e_ln = max(s_ln, buf_end_line or s_ln)
            sec_with_lines = f"{buf_base_section} [L{s_ln}-L{e_ln}]"
            buf_paras = []
            buf_start_line = None
            buf_end_line = None
            if not joined:
                return
            for piece in split_oversized_text(joined, MAX_CHUNK_CHARS):
                chunks.append(
                    make_chunk_dict(
                        source=source,
                        seq=seq,
                        text=piece,
                        section=sec_with_lines,
                        kind="正文",
                        page_print=None,
                        page_pdf=None,
                        page_est=False,
                    )
                )
                seq += 1

        for b in parser.blocks:
            tag = b["tag"]
            txt = b["text"].strip()
            if not txt:
                continue
            s_ln = b["start_line"]
            e_ln = b["end_line"]
            if tag in {"h1", "h2", "h3", "h4"}:
                if sum(len(x) + 2 for x in buf_paras) >= MIN_CHUNK_CHARS or buf_paras:
                    flush_html_buf()
                lvl = int(tag[1])
                headings[lvl] = txt[:160]
                for k in list(headings.keys()):
                    if k > lvl:
                        del headings[k]
                buf_base_section = current_base_section()
                buf_start_line = s_ln
                buf_end_line = e_ln
                buf_paras.append(txt)
                continue

            new_base = current_base_section()
            cur_len = sum(len(x) + 2 for x in buf_paras)
            if buf_paras and (new_base != buf_base_section or cur_len + len(txt) > MAX_CHUNK_CHARS):
                flush_html_buf()
            if not buf_paras:
                buf_base_section = new_base
                buf_start_line = s_ln
                buf_end_line = e_ln
            else:
                buf_end_line = max(buf_end_line or e_ln, e_ln)
            buf_paras.append(txt)

        flush_html_buf()

    return chunks, {"files": len(files), "blocks": total_blocks}


# ----------------------------------------------------------------------------
# Markdown and TXT chunking
# ----------------------------------------------------------------------------

def resolve_source_files(lib_root: Path, source: dict[str, Any], excludes: list[str]) -> list[Path]:
    """Resolve source['path'] (string, comma-separated, glob, directory, or list) under root guard."""
    raw_path = source.get("path")
    if isinstance(raw_path, list):
        specs = [str(x).strip() for x in raw_path if str(x).strip()]
    elif isinstance(raw_path, str):
        # Do not split on commas if the file itself exists (e.g. z-library filenames with commas!)
        direct = check_path_in_root(lib_root, raw_path)
        if direct.exists():
            specs = [raw_path]
        elif "," in raw_path:
            specs = [s.strip() for s in raw_path.split(",") if s.strip()]
        else:
            specs = [raw_path]
    else:
        raise ValueError(f"Invalid path field in source {source.get('source_id')}: {raw_path!r}")

    resolved_files: list[Path] = []
    seen: set[Path] = set()
    fmt = source.get("format", "").lower()

    for spec in specs:
        if ".." in Path(spec).parts:
            raise ValueError(f"Path traversal '..' rejected in source {source.get('source_id')}: {spec}")
        if "*" in spec or "?" in spec:
            # Validate parent directory first
            parent_prefix = spec.split("*", 1)[0].split("?", 1)[0]
            if parent_prefix:
                check_path_in_root(lib_root, Path(parent_prefix).parent if not parent_prefix.endswith("/") else parent_prefix)
            matches = sorted(lib_root.glob(spec))
            for m in matches:
                if m.is_file():
                    checked = check_path_in_root(lib_root, m)
                    rel = to_rel_posix(lib_root, checked)
                    if is_excluded(rel, excludes):
                        continue
                    if checked.resolve() not in seen:
                        seen.add(checked.resolve())
                        resolved_files.append(checked)
        else:
            target = check_path_in_root(lib_root, spec)
            if not target.exists():
                raise FileNotFoundError(f"Source file not found for {source.get('source_id')}: {spec}")
            if target.is_dir():
                ext = f".{fmt}" if fmt in {"md", "txt"} else "*"
                for sub in sorted(target.rglob(f"*{ext}" if ext != "*" else "*")):
                    if sub.is_file():
                        checked = check_path_in_root(lib_root, sub)
                        rel = to_rel_posix(lib_root, checked)
                        if is_excluded(rel, excludes):
                            continue
                        if checked.resolve() not in seen:
                            seen.add(checked.resolve())
                            resolved_files.append(checked)
            else:
                rel = to_rel_posix(lib_root, target)
                if is_excluded(rel, excludes):
                    raise ValueError(f"Source file {rel} matches manifest exclude list")
                if target.resolve() not in seen:
                    seen.add(target.resolve())
                    resolved_files.append(target)

    return resolved_files


def label_markdown_volumes(chunks: list[dict[str, Any]], raw: str, source: dict[str, Any]) -> None:
    """Label existing chunks from volume lines, preserving their IDs, boundaries and text."""
    title = source["section_title"]
    for chunk in chunks:
        chunk["section"] = title
    if not source.get("volume_heading_pattern"):
        return
    volume_re = re.compile(source["volume_heading_pattern"])
    end_re = re.compile(source["volume_end_pattern"]) if source.get("volume_end_pattern") else None
    offsets, labels = [0], [""]
    parts: list[str] = []
    offset = 0
    volume = ""
    for line in raw.splitlines():
        line = line.strip()
        if line == "---":
            continue
        heading = volume_re.match(line)
        if heading:
            volume = heading.group(1)
            label = volume
        elif end_re and end_re.match(line):
            volume = label = ""
        elif volume and line.startswith("### "):
            label = f"{volume} > {line[4:].strip()}"
        else:
            label = labels[-1]
        if label != labels[-1]:
            offsets.append(offset)
            labels.append(label)
        part = "".join(line.split())
        parts.append(part)
        offset += len(part)
    # The existing Markdown chunker trims indentation and joins blank lines.
    # Match in source order. Crossing two volumes displays both source labels.
    stream = "".join(parts)
    cursor = 0
    for chunk in chunks:
        needle = "".join(chunk["text"].split())
        pos = stream.find(needle, cursor)
        if pos < 0 or not needle:
            continue
        cursor = pos + len(needle)
        first = bisect_right(offsets, pos) - 1
        last = bisect_right(offsets, cursor - 1) - 1
        covered = labels[first:last + 1]
        if all(covered):
            chunk["section"] = f"{title} > {' ／ '.join(dict.fromkeys(covered))}"


def chunk_markdown_file(
    file_path: Path,
    file_prefix: str,
    source: dict[str, Any],
    start_seq: int,
    target_verify_rule: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Chunk a single Markdown file according to §4 (headings, page markers, kind classification)."""
    raw_text = file_path.read_text(encoding="utf-8")
    source_id = source["source_id"]

    page_rule = source.get("page_rule")
    has_markers = isinstance(page_rule, dict) and page_rule.get("type") == "markers"
    marker_re = re.compile(page_rule["pattern"]) if has_markers and page_rule.get("pattern") else None

    headings: dict[int, str] = {}
    current_page_print: int | None = None
    # Front-matter pages (preface etc.) carry a printed page but no PDF page mapping.
    is_preface_page = False

    def build_section_str() -> str:
        parts: list[str] = []
        if file_prefix:
            parts.append(file_prefix)
        for lvl in sorted(headings.keys()):
            parts.append(headings[lvl])
        return " > ".join(parts)

    def update_page_from_line(line: str, is_heading: bool = False) -> bool:
        """Update current_page_print if line contains page markers. Returns True if line is a standalone page marker."""
        nonlocal current_page_print, is_preface_page
        s = line.strip()
        if marker_re:
            m = marker_re.search(s)
            if m:
                current_page_print = int(m.group(1))
                is_preface_page = False
                # Standalone page marker line like 〔Vol.1 p.46〕 or #### 〔p.11〕
                cleaned = re.sub(r"^#+\s*", "", s).strip()
                if marker_re.fullmatch(cleaned) or re.fullmatch(r"〔[^〕]+〕", cleaned):
                    return True
                return False
        return False

    # Parse file into typed blocks: each block has (section, page_print, is_preface, kind, text, next_page_after)
    raw_blocks: list[dict[str, Any]] = []
    cur_lines: list[str] = []
    cur_block_mode: str | None = None  # 'quote', 'table', 'fig', 'para'

    def flush_cur_lines() -> None:
        nonlocal cur_lines, cur_block_mode, current_page_print
        if not cur_lines:
            cur_block_mode = None
            return
        b_text = "\n".join(cur_lines).strip()
        cur_lines = []
        cur_block_mode = None
        if not b_text or b_text == "---":
            return
        sec_str = build_section_str()
        kind = classify_md_kind(b_text, section=sec_str, source_id=source_id)
        block_page = current_page_print
        raw_blocks.append(
            {
                "section": sec_str,
                "page_print": block_page,
                "is_preface": is_preface_page,
                "kind": kind,
                "text": b_text,
            }
        )
        # If block contains inline page turn marker 〔转 p.XX〕, update current_page_print for subsequent blocks
        m_turn = re.findall(r"〔[转轉]\s*p\.(\d+)〕", b_text)
        if m_turn:
            current_page_print = int(m_turn[-1])

    lines = raw_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            if cur_block_mode != "fig":
                flush_cur_lines()
            i += 1
            continue

        if stripped == "---":
            flush_cur_lines()
            i += 1
            continue

        # Check heading
        m_head = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if m_head:
            flush_cur_lines()
            lvl = len(m_head.group(1))
            is_only_marker = update_page_from_line(stripped, is_heading=True)
            if not is_only_marker:
                # Strip a trailing 〔p.N〕 page marker from the section label
                clean_h = re.sub(r"\s*〔p\.\d+〕\s*$", "", stripped).strip()
                headings[lvl] = clean_h
                for k in list(headings.keys()):
                    if k > lvl:
                        del headings[k]
            i += 1
            continue

        # Check standalone page marker line (e.g., 〔Vol.1 p.46〕)
        if has_markers and re.fullmatch(r"〔[^〕]*p\.\d+[^〕]*〕", stripped) and not stripped.startswith("〔图") and not stripped.startswith("〔圖"):
            flush_cur_lines()
            update_page_from_line(stripped, is_heading=False)
            i += 1
            continue

        # Check figure marker line 〔图：...〕
        if re.match(r"^〔[图圖][：:]", stripped):
            flush_cur_lines()
            update_page_from_line(stripped, is_heading=False)
            fig_lines = [stripped]
            # Look ahead for a short figure caption right after a blank line
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines):
                next_s = lines[j].strip()
                if next_s and len(next_s) <= 30 and not next_s.startswith(("#", ">", "|", "〔")) and "。" not in next_s:
                    fig_lines.append(next_s)
                    i = j
            cur_lines = fig_lines
            cur_block_mode = "fig"
            flush_cur_lines()
            i += 1
            continue

        # Update page if inline marker matches at start
        update_page_from_line(stripped, is_heading=False)

        # Table line
        if stripped.startswith("|"):
            if cur_block_mode != "table":
                flush_cur_lines()
                cur_block_mode = "table"
            cur_lines.append(stripped)
            i += 1
            continue

        # Blockquote line
        if stripped.startswith(">"):
            # If starting a new > （注） inside an existing quote block, flush first
            after_gt = re.sub(r"^>\s*", "", stripped).strip()
            if cur_block_mode != "quote" or re.match(r"^[（(][注註][）)]", after_gt):
                flush_cur_lines()
                cur_block_mode = "quote"
            cur_lines.append(stripped)
            i += 1
            continue

        # Regular paragraph line
        if cur_block_mode != "para":
            flush_cur_lines()
            cur_block_mode = "para"
        cur_lines.append(stripped)
        i += 1

    flush_cur_lines()

    # Merge consecutive blocks that share (section, page_print, is_preface, kind) up to MAX_CHUNK_CHARS
    # Never merge '图' or '表' with other blocks
    merged_blocks: list[dict[str, Any]] = []
    for blk in raw_blocks:
        if (
            merged_blocks
            and blk["kind"] in {"正文", "注", "其他"}
            and merged_blocks[-1]["kind"] == blk["kind"]
            and merged_blocks[-1]["section"] == blk["section"]
            and merged_blocks[-1]["page_print"] == blk["page_print"]
            and merged_blocks[-1]["is_preface"] == blk["is_preface"]
            and len(merged_blocks[-1]["text"]) + 2 + len(blk["text"]) <= MAX_CHUNK_CHARS
            and len(merged_blocks[-1]["text"]) < MIN_CHUNK_CHARS
        ):
            merged_blocks[-1]["text"] = merged_blocks[-1]["text"] + "\n\n" + blk["text"]
        else:
            merged_blocks.append(dict(blk))

    chunks: list[dict[str, Any]] = []
    seq = start_seq
    for blk in merged_blocks:
        p_print = blk["page_print"]
        p_pdf: int | None = None
        if p_print is not None and not blk["is_preface"]:
            p_pdf = compute_pdf_page_from_print(p_print, page_rule, None, target_verify_rule)
        for piece in split_oversized_text(blk["text"], MAX_CHUNK_CHARS):
            chunks.append(
                make_chunk_dict(
                    source=source,
                    seq=seq,
                    text=piece,
                    section=blk["section"],
                    kind=blk["kind"],
                    page_print=p_print,
                    page_pdf=p_pdf,
                    page_est=False,
                )
            )
            seq += 1

    if source.get("section_title"):
        label_markdown_volumes(chunks, raw_text, source)
    return chunks, seq


def chunk_txt_file(
    file_path: Path,
    source: dict[str, Any],
    start_seq: int = 1,
    file_prefix: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Chunk TXT file: supports per-page OCR pNNN.txt, \\f paginated TXT, or blank-line paragraphs."""
    raw = file_path.read_text(encoding="utf-8", errors="replace")
    page_rule = source.get("page_rule")
    chunks: list[dict[str, Any]] = []
    seq = start_seq
    base_title = source.get("title", source["source_id"])
    section = f"{base_title} > {file_prefix}" if file_prefix else base_title

    # Per-page OCR file convention: p001.txt, p023.txt, ...
    m_page_file = re.fullmatch(r"p(\d+)\.txt", file_path.name, re.I)
    if m_page_file and "\x0c" not in raw:
        page_pdf = int(m_page_file.group(1))
        body = raw
        header_print_seen = False
        header_print_val: int | None = None
        header_print_label = ""
        header_has_struct = False

        lines = raw.splitlines()
        if lines and lines[0].lstrip().startswith("【"):
            sep_idx = None
            for idx_ln in range(1, min(len(lines), 12)):
                if lines[idx_ln].strip() == "---":
                    sep_idx = idx_ln
                    break
            if sep_idx is not None:
                for hln in lines[:sep_idx]:
                    hs = hln.strip()
                    if hs.startswith("【印页】"):
                        header_print_seen = True
                        val = hs[len("【印页】"):].strip()
                        m_num = re.match(r"^(\d+)", val)
                        if m_num:
                            header_print_val = int(m_num.group(1))
                        elif val and val not in {"（无）", "(无)", "无", "-"}:
                            header_print_label = val
                    elif hs.startswith("【结构说明】"):
                        header_has_struct = True
                body = "\n".join(lines[sep_idx + 1:]).strip()

        if header_print_seen:
            page_print = header_print_val
        else:
            page_print = apply_page_rule_for_pdf(page_pdf, page_rule)

        label_suffix = f" ({header_print_label})" if header_print_label else ""
        page_section = f"{section} > {file_path.stem}{label_suffix}"
        if not body.strip():
            return chunks, {"pages": 1, "empty_page": True}

        paras = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
        buf = ""
        for para in paras:
            if not buf:
                buf = para
            elif len(buf) + 2 + len(para) <= MAX_CHUNK_CHARS:
                buf = buf + "\n\n" + para
            else:
                for piece in split_oversized_text(buf, MAX_CHUNK_CHARS):
                    kind = "表" if all(ln.strip().startswith("|") for ln in piece.splitlines() if ln.strip()) else ("图" if header_has_struct and "[图式说明" in piece else "正文")
                    chunks.append(make_chunk_dict(source, seq, piece, page_section, kind, page_print, page_pdf))
                    seq += 1
                buf = para
        if buf:
            for piece in split_oversized_text(buf, MAX_CHUNK_CHARS):
                kind = "表" if all(ln.strip().startswith("|") for ln in piece.splitlines() if ln.strip()) else ("图" if header_has_struct and "[图式说明" in piece else "正文")
                chunks.append(make_chunk_dict(source, seq, piece, page_section, kind, page_print, page_pdf))
                seq += 1
        return chunks, {"pages": 1}

    if "\x0c" in raw:
        pages = raw.split("\x0c")
        for idx, page_txt in enumerate(pages):
            if not page_txt.strip():
                continue
            page_pdf = idx + 1
            page_print = apply_page_rule_for_pdf(page_pdf, page_rule)
            paras = [p.strip() for p in re.split(r"\n\s*\n", page_txt) if p.strip()]
            buf = ""
            for para in paras:
                if not buf:
                    buf = para
                elif len(buf) + 2 + len(para) <= MAX_CHUNK_CHARS:
                    buf = buf + "\n\n" + para
                else:
                    for piece in split_oversized_text(buf, MAX_CHUNK_CHARS):
                        chunks.append(make_chunk_dict(source, seq, piece, section, "正文", page_print, page_pdf))
                        seq += 1
                    buf = para
            if buf:
                for piece in split_oversized_text(buf, MAX_CHUNK_CHARS):
                    chunks.append(make_chunk_dict(source, seq, piece, section, "正文", page_print, page_pdf))
                    seq += 1
        return chunks, {"pages": len(pages)}

    paras = [p.strip() for p in re.split(r"\n\s*\n", raw) if p.strip()]
    buf = ""
    for para in paras:
        if not buf:
            buf = para
        elif len(buf) + 2 + len(para) <= MAX_CHUNK_CHARS:
            buf = buf + "\n\n" + para
        else:
            for piece in split_oversized_text(buf, MAX_CHUNK_CHARS):
                chunks.append(make_chunk_dict(source, seq, piece, section, "正文", None, None))
                seq += 1
            buf = para
    if buf:
        for piece in split_oversized_text(buf, MAX_CHUNK_CHARS):
            chunks.append(make_chunk_dict(source, seq, piece, section, "正文", None, None))
            seq += 1
    return chunks, {"paragraphs": len(paras)}


# ============================================================================
# Index build and SQLite
# ============================================================================

def build_library_index(lib_slug: str, registry: dict[str, Any], force: bool = False) -> dict[str, Any]:
    """Rebuild one library's index under an exclusive directory lock (atomic replace)."""
    lib_root = resolve_lib_root(lib_slug, registry)
    idx_dir = index_dir_for(lib_root)
    with dir_lock(idx_dir):
        return _build_library_index_locked(lib_slug, lib_root, force)


def _build_library_index_locked(lib_slug: str, lib_root: Path, force: bool = False) -> dict[str, Any]:
    manifest = load_manifest(lib_root)
    excludes: list[str] = manifest.get("exclude", [])
    sources: list[dict[str, Any]] = manifest.get("sources", [])

    # Validate all exclude and source paths under root guard
    sources_by_id = {s["source_id"]: s for s in sources}
    sources_by_path: dict[str, dict[str, Any]] = {}
    for s in sources:
        p = s.get("path")
        if isinstance(p, str):
            check_path_in_root(lib_root, p.split(",")[0].strip() if "," in p and not (lib_root / p).exists() else p.split("*")[0] or ".")
            sources_by_path[p] = s
        elif isinstance(p, list):
            for item in p:
                check_path_in_root(lib_root, item)
        mvw = s.get("must_verify_with")
        if mvw and mvw not in sources_by_id:
            check_path_in_root(lib_root, mvw)
        prule = s.get("page_rule")
        if isinstance(prule, dict) and prule.get("type") == "csv" and prule.get("path"):
            check_path_in_root(lib_root, prule["path"])

    all_chunks: list[dict[str, Any]] = []
    skipped_items: list[dict[str, Any]] = []
    source_stats: dict[str, Any] = {}

    for source in sources:
        sid = source["source_id"]
        fmt = source.get("format", "").lower()
        role = source.get("role", "")
        tier = source.get("tier", "")

        if tier == "P":
            skipped_items.append({"source_id": sid, "reason": "personal_tier_P"})
            continue

        if fmt == "verify_only" or role == "verify_only":
            # Verify target file exists under root guard, do not chunk
            target = check_path_in_root(lib_root, source["path"])
            if not target.exists():
                raise FileNotFoundError(f"verify_only source file missing: {target}")
            skipped_items.append({"source_id": sid, "reason": "verify_only"})
            source_stats[sid] = {"chunks": 0, "format": fmt, "role": role}
            continue

        # Look up target verify rule if must_verify_with points to another source or path
        mvw = source.get("must_verify_with", "")
        target_verify_src = sources_by_id.get(mvw) or sources_by_path.get(mvw)
        target_verify_rule = target_verify_src.get("page_rule") if target_verify_src else None

        if fmt in ("pdf_text", "pdf_text_export"):
            src_chunks, st = chunk_pdf_source(lib_root, source, start_seq=1)
            all_chunks.extend(src_chunks)
            source_stats[sid] = {"chunks": len(src_chunks), **st}
        elif fmt == "epub":
            src_chunks, st = chunk_epub_source(lib_root, source, start_seq=1)
            all_chunks.extend(src_chunks)
            source_stats[sid] = {"chunks": len(src_chunks), **st}
        elif fmt in {"html", "htm"}:
            src_chunks, st = chunk_html_source(lib_root, source, excludes=excludes, start_seq=1)
            all_chunks.extend(src_chunks)
            source_stats[sid] = {"chunks": len(src_chunks), **st}
        elif fmt == "md":
            files = resolve_source_files(lib_root, source, excludes)
            seq = 1
            src_chunks = []
            multi = len(files) > 1
            for fpath in files:
                prefix = fpath.name if multi else ""
                f_chunks, seq = chunk_markdown_file(
                    file_path=fpath,
                    file_prefix=prefix,
                    source=dict(source, must_verify_with=fpath.relative_to(lib_root).as_posix())
                    if source.get("verify_each_file") else source,
                    start_seq=seq,
                    target_verify_rule=target_verify_rule,
                )
                src_chunks.extend(f_chunks)
            all_chunks.extend(src_chunks)
            source_stats[sid] = {"chunks": len(src_chunks), "files": len(files)}
        elif fmt == "txt":
            files = resolve_source_files(lib_root, source, excludes)
            seq = 1
            src_chunks = []
            multi = len(files) > 1
            for fpath in files:
                f_prefix = fpath.stem if multi else ""
                file_source = source
                if source.get("verify_each_file"):
                    file_source = dict(source, must_verify_with=fpath.relative_to(lib_root).as_posix())
                f_chunks, _ = chunk_txt_file(fpath, file_source, start_seq=seq, file_prefix=f_prefix)
                seq += len(f_chunks)
                src_chunks.extend(f_chunks)
            all_chunks.extend(src_chunks)
            source_stats[sid] = {"chunks": len(src_chunks), "files": len(files)}
        else:
            raise ValueError(f"Unsupported format {fmt!r} in source {sid}")

    return _write_library_index(lib_slug, lib_root, sources, all_chunks, skipped_items, source_stats, "extract")


def _write_library_index(lib_slug, lib_root, sources, all_chunks, skipped_items, source_stats, mode):
    manifest = load_manifest(lib_root)
    idx_dir = index_dir_for(lib_root)
    idx_dir.mkdir(parents=True, exist_ok=True)

    # Write SQLite atomically
    db_path = db_path_for(lib_root, lib_slug)
    fd, tmp_db_str = tempfile.mkstemp(prefix=f".{lib_slug}-", suffix=".sqlite.tmp", dir=idx_dir)
    os.close(fd)
    tmp_db = Path(tmp_db_str)
    try:
        con = sqlite3.connect(tmp_db)
        try:
            con.execute("PRAGMA journal_mode=OFF")
            con.execute("CREATE TABLE sources (source_id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            con.execute(
                """
                CREATE TABLE chunks (
                    chunk_id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL,
                    page_print INTEGER,
                    page_pdf INTEGER,
                    page_est INTEGER,
                    section TEXT,
                    kind TEXT,
                    text TEXT,
                    lang TEXT,
                    tier TEXT,
                    role TEXT,
                    quote_policy TEXT,
                    must_verify_with TEXT,
                    verification_state TEXT
                )
                """
            )
            con.execute(
                """
                CREATE VIRTUAL TABLE fts_chunks USING fts5(
                    chunk_id UNINDEXED,
                    source_id UNINDEXED,
                    section,
                    text,
                    tokenize='trigram'
                )
                """
            )
            con.executemany(
                "INSERT INTO sources(source_id, data) VALUES (?, ?)",
                [(s["source_id"], json.dumps(s, ensure_ascii=False)) for s in sources],
            )
            con.executemany(
                """
                INSERT INTO chunks(
                    chunk_id, source_id, page_print, page_pdf, page_est,
                    section, kind, text, lang, tier, role, quote_policy,
                    must_verify_with, verification_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        c["chunk_id"],
                        c["source_id"],
                        c["page_print"],
                        c["page_pdf"],
                        1 if c.get("page_est") else 0,
                        c["section"],
                        c["kind"],
                        c["text"],
                        c["lang"],
                        c["tier"],
                        c["role"],
                        c["quote_policy"],
                        c["must_verify_with"],
                        c["verification_state"],
                    )
                    for c in all_chunks
                ],
            )
            norm_table = build_char_norm_table(manifest.get("search_char_groups"))
            con.executemany(
                "INSERT INTO fts_chunks(chunk_id, source_id, section, text) VALUES (?, ?, ?, ?)",
                [
                    (
                        c["chunk_id"],
                        c["source_id"],
                        normalize_search_text(c["section"], norm_table),
                        normalize_search_text(c["text"], norm_table),
                    )
                    for c in all_chunks
                ],
            )
            con.commit()
            chk = con.execute("PRAGMA integrity_check").fetchone()[0]
            if chk != "ok":
                raise RuntimeError(f"SQLite integrity_check failed: {chk}")
        finally:
            con.close()
        os.replace(tmp_db, db_path)
    finally:
        if tmp_db.exists():
            tmp_db.unlink()

    write_jsonl_atomic(idx_dir / CHUNKS_JSONL_FILENAME, all_chunks)

    role_counts: dict[str, int] = {}
    null_page_count = 0
    for c in all_chunks:
        r = c["role"]
        role_counts[r] = role_counts.get(r, 0) + 1
        if c["page_print"] is None:
            null_page_count += 1

    log_record = {
        "event": "index_build",
        "mode": mode,
        "lib": lib_slug,
        "sources_total": len(sources),
        "chunks_total": len(all_chunks),
        "role_counts": role_counts,
        "null_page_print_chunks": null_page_count,
        "skipped": skipped_items,
        "source_stats": source_stats,
    }
    append_build_log(lib_root, log_record)

    # Refresh the generated count report. A report that was edited by hand (its
    # trailing hash no longer matches) is preserved.
    report_path = idx_dir / BUILD_REPORT_FILENAME
    managed_report = True
    generated = False
    if managed_report and report_path.is_file():
        body, _, mark = report_path.read_text(encoding='utf-8').rpartition('<!-- generated-sha256: ')
        generated = bool(mark and mark.strip() == hashlib.sha256(body.encode()).hexdigest() + ' -->')
    if not report_path.exists() or generated:
        lines = [
            f"# BUILD_REPORT · {lib_slug}",
            "",
            "## 1. Build counts",
            f"- sources: {len(sources)}",
            f"- chunks: {len(all_chunks)}",
            f"- chunks per role: `{json.dumps(role_counts, ensure_ascii=False)}`",
            f"- chunks without printed page (`page_print is null`): {null_page_count}",
            "",
        ]
        body = "\n".join(lines)
        if managed_report:
            body += '<!-- generated-sha256: ' + hashlib.sha256(body.encode()).hexdigest() + ' -->\n'
        report_path.write_text(body, encoding="utf-8")

    return log_record


# ============================================================================
# Search and library-level search character normalisation
# ============================================================================

def build_char_norm_table(char_groups: list[list[str]] | None) -> dict[int, str]:
    """Build a 1:1 str.maketrans table mapping equivalence groups to each group's first char."""
    if not char_groups:
        return {}
    mapping: dict[str, str] = {}
    for group in char_groups:
        if not isinstance(group, list) or len(group) < 2:
            continue
        canonical = str(group[0])
        if len(canonical) != 1:
            raise ValueError(f"search_char_groups entries must be single characters, got {canonical!r}")
        for ch in group[1:]:
            s = str(ch)
            if len(s) != 1:
                raise ValueError(f"search_char_groups entries must be single characters, got {s!r}")
            mapping[s] = canonical
    return str.maketrans(mapping) if mapping else {}


def normalize_search_text(text: str | None, norm_table: dict[int, str] | None) -> str:
    """Apply Unicode NFKC and optional 1:1 library-level search character normalization."""
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    if not norm_table:
        return normalized
    return normalized.translate(norm_table)


def get_lib_search_norm_table(lib_root: Path) -> dict[int, str]:
    mpath = manifest_path_for(lib_root)
    if not mpath.is_file():
        return {}
    manifest = load_manifest(lib_root)
    return build_char_norm_table(manifest.get("search_char_groups"))


def get_lib_sensitive_patterns(lib_root: Path) -> list[str]:
    mpath = manifest_path_for(lib_root)
    if not mpath.is_file():
        return []
    manifest = load_manifest(lib_root)
    raw = manifest.get("sensitive_patterns") or []
    if not isinstance(raw, list):
        return []
    return [str(p).strip().lower() for p in raw if isinstance(p, str) and str(p).strip()]


def is_sensitive_hit(query: str, text: str, patterns: list[str]) -> bool:
    if not patterns:
        return False
    q_low = f" {query.lower()} "
    t_low = f" {text.lower()} "
    return any(pat in q_low or pat in t_low for pat in patterns)


def make_snippet(text: str, query: str, radius: int = 60, norm_table: dict[int, str] | None = None) -> str:
    clean = re.sub(r"\s+", " ", text).strip()
    if not clean:
        return ""
    q_clean = query.strip()
    clean_match = normalize_search_text(clean, norm_table).lower()
    q_match = normalize_search_text(q_clean, norm_table).lower()
    pos = clean_match.find(q_match)
    if pos < 0 and q_match:
        first_tok = q_match.split()[0]
        pos = clean_match.find(first_tok)
    if pos < 0:
        return (clean[: radius * 2] + "…") if len(clean) > radius * 2 else clean
    pos = min(pos, len(clean))
    start = max(0, pos - radius)
    end = min(len(clean), pos + len(q_clean) + radius)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(clean) else ""
    return f"{prefix}{clean[start:end]}{suffix}"


def parse_page_filter(page_arg: str | None) -> tuple[int, int] | None:
    if not page_arg:
        return None
    s = page_arg.strip()
    m_range = re.fullmatch(r"(\d+)\s*-\s*(\d+)", s)
    if m_range:
        return int(m_range.group(1)), int(m_range.group(2))
    if s.isdigit():
        v = int(s)
        return v, v
    raise ValueError(f"Invalid --page format {page_arg!r}; expected N or A-B")


def search_library(
    lib_slug: str,
    registry: dict[str, Any],
    query: str,
    source_filter: str | None = None,
    kind_filter: str | None = None,
    role_filter: str | None = None,
    tier_filter: str | None = None,
    page_filter: str | None = None,
    limit: int = 8,
    literal: bool = False,
    show_sensitive: bool = False,
) -> dict[str, Any]:
    lib_root = resolve_lib_root(lib_slug, registry)
    db_path = db_path_for(lib_root, lib_slug)
    if not db_path.is_file():
        raise FileNotFoundError(f"Index database not found: {db_path}. Run: loclib index build {lib_slug}")

    page_range = parse_page_filter(page_filter)
    q_stripped = query.strip()
    if not q_stripped:
        raise ValueError("Search query must not be empty")

    norm_table = get_lib_search_norm_table(lib_root)
    sensitive_patterns = [] if show_sensitive else get_lib_sensitive_patterns(lib_root)
    q_norm = normalize_search_text(q_stripped, norm_table)

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        n_sources = con.execute("SELECT count(*) FROM sources").fetchone()[0]
        n_chunks = con.execute("SELECT count(*) FROM chunks").fetchone()[0]
        source_rows = con.execute("SELECT source_id, data FROM sources").fetchall()
        errata_map: dict[tuple[str, int], list[str]] = {}
        source_notes_map: dict[str, str] = {}
        for srow in source_rows:
            sdata = json.loads(srow["data"])
            snote = str(sdata.get("source_note") or "").strip()
            if snote:
                source_notes_map[srow["source_id"]] = snote
            for err in sdata.get("known_errata") or []:
                if "note" in err:
                    pg = err.get("page")
                    key = (srow["source_id"], int(pg) if pg is not None else None)
                    errata_map.setdefault(key, []).append(str(err["note"]))

        where_clauses: list[str] = []
        filter_params: list[Any] = []
        if source_filter:
            where_clauses.append("c.source_id = ?")
            filter_params.append(source_filter)
        if kind_filter:
            where_clauses.append("c.kind = ?")
            filter_params.append(kind_filter)
        if role_filter:
            where_clauses.append("c.role = ?")
            filter_params.append(role_filter)
        if tier_filter:
            where_clauses.append("c.tier = ?")
            filter_params.append(tier_filter)
        if page_range:
            where_clauses.append("c.page_print IS NOT NULL AND c.page_print BETWEEN ? AND ?")
            filter_params.extend([page_range[0], page_range[1]])

        if literal:
            where_clauses.append("(instr(c.text, ?) > 0 OR instr(c.section, ?) > 0)")
            filter_params.extend([q_stripped, q_stripped])
        extra_sql = (" AND " + " AND ".join(where_clauses)) if where_clauses else ""

        merged_by_id: dict[str, dict[str, Any]] = {}
        primary_layer = "trigram" if len(q_norm) >= 3 else "like"

        role_bonus = {
            "source_text": -1.5,
            "structured_extract": -1.5,
            "transcription": -1.5,
            "commentary": -1.0,
            "translation": -0.5,
            "notes": 0.0,
        }

        # Route 1: FTS5 trigram MATCH for queries >= 3 chars
        if len(q_norm) >= 3:
            fts_q = '"' + q_norm.replace('"', '""') + '"'
            sql_fts = f"""
                SELECT c.*, bm25(fts_chunks, 0.0, 0.0, 8.0, 1.0) AS rank
                FROM fts_chunks
                JOIN chunks c ON c.chunk_id = fts_chunks.chunk_id
                WHERE fts_chunks MATCH ? {extra_sql}
                ORDER BY rank ASC, c.chunk_id ASC
            """
            q_low = q_norm.lower()
            for row in con.execute(sql_fts, [fts_q, *filter_params]).fetchall():
                item = dict(row)
                txt_cmp = normalize_search_text(item.get("text") or "", norm_table).lower()
                sec_cmp = normalize_search_text(item.get("section") or "", norm_table).lower()
                txt_cnt = txt_cmp.count(q_low)
                in_sec = q_low in sec_cmp
                sec_bonus = (-6.0 if txt_cnt > 0 else -2.0) if in_sec else 0.0
                item["rank"] = round(
                    float(item["rank"]) + role_bonus.get(item.get("role", ""), 0.0) + sec_bonus - (min(txt_cnt, 4) * 1.2),
                    4,
                )
                item["layer"] = "trigram"
                merged_by_id[item["chunk_id"]] = item

        # Route 2: LIKE '%q%' scan for queries < 3 chars (always apply NFKC + norm_table)
        if len(q_norm) < 3:
            escaped = q_norm.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            like_pat = f"%{escaped}%"
            con.create_function(
                "loc_norm",
                1,
                lambda s: normalize_search_text(s, norm_table) if isinstance(s, str) else s,
            )
            sql_like = f"""
                SELECT c.*
                FROM chunks c
                WHERE (loc_norm(c.text) LIKE ? ESCAPE '!' COLLATE NOCASE OR loc_norm(c.section) LIKE ? ESCAPE '!' COLLATE NOCASE) {extra_sql}
                ORDER BY c.chunk_id ASC
            """
            q_low = q_norm.lower()
            for row in con.execute(sql_like, [like_pat, like_pat, *filter_params]).fetchall():
                item = dict(row)
                txt_cmp = normalize_search_text(item.get("text") or "", norm_table).lower()
                sec_cmp = normalize_search_text(item.get("section") or "", norm_table).lower()
                sec_hit = 1 if q_low in sec_cmp else 0
                txt_cnt = txt_cmp.count(q_low)
                txt_len = max(len(item.get("text") or ""), 80)
                has_err = (item["source_id"], item.get("page_print")) in errata_map
                r_bonus = role_bonus.get(item.get("role", ""), 0.0)
                # Lower (more negative) rank is better, matching bm25 convention
                rank_score = -(sec_hit * 8.0 + txt_cnt * 1.5 + (txt_cnt / txt_len) * 100.0 + (5.0 if has_err else 0.0)) + r_bonus
                item["rank"] = round(rank_score, 4)
                item["layer"] = "like"
                if item["chunk_id"] not in merged_by_id:
                    merged_by_id[item["chunk_id"]] = item

        all_hits = sorted(merged_by_id.values(), key=lambda x: (x["rank"], x["chunk_id"]))
        total_hits = len(all_hits)

        # Diversify top `limit` window across matching sources + errata hits (preserving #1 hit)
        selected: list[dict[str, Any]] = all_hits[:limit]
        if total_hits > limit and limit >= 2:
            seen_ids = {h["chunk_id"] for h in selected}
            seen_sources = {h["source_id"] for h in selected}
            extras: list[dict[str, Any]] = []
            # 1) Ensure any matching chunk with known_errata is visible
            for h in all_hits[limit:]:
                if (h["source_id"], h.get("page_print")) in errata_map and h["chunk_id"] not in seen_ids:
                    extras.append(h)
                    seen_ids.add(h["chunk_id"])
                    seen_sources.add(h["source_id"])
                    break
            # 2) Ensure top hit from each other matching source is visible
            for h in all_hits[limit:]:
                if h["source_id"] not in seen_sources and h["chunk_id"] not in seen_ids:
                    extras.append(h)
                    seen_ids.add(h["chunk_id"])
                    seen_sources.add(h["source_id"])
            if extras:
                keep_count = max(1, limit - len(extras))
                selected = selected[:keep_count] + extras[: limit - keep_count]

        formatted_hits: list[dict[str, Any]] = []
        for h in selected:
            err_notes = list(errata_map.get((h["source_id"], None), []))
            if h.get("page_print") is not None:
                err_notes.extend(errata_map.get((h["source_id"], h.get("page_print")), []))
            is_deriv = h.get("role") in DERIVATIVE_ROLES
            raw_snippet = make_snippet(h.get("text") or "", q_stripped, norm_table=norm_table)
            redacted = bool(sensitive_patterns and is_sensitive_hit(q_stripped, raw_snippet, sensitive_patterns))
            hit_obj = {
                "chunk_id": h["chunk_id"],
                "source_id": h["source_id"],
                "page_print": h["page_print"],
                "page_pdf": h["page_pdf"],
                "page_est": bool(h.get("page_est")),
                "section": h["section"],
                "kind": h["kind"],
                "tier": h["tier"],
                "role": h["role"],
                "quote_policy": h["quote_policy"],
                "must_verify_with": h["must_verify_with"],
                "verification_state": "locator_only",
                "non_original": is_deriv,
                "layer": h["layer"],
                "rank": h["rank"],
                "snippet": SENSITIVE_REDACTED_SNIPPET if redacted else raw_snippet,
                "errata": err_notes,
            }
            if redacted:
                hit_obj["sensitive_redacted"] = True
            if h["source_id"] in source_notes_map:
                hit_obj["source_note"] = source_notes_map[h["source_id"]]
            formatted_hits.append(hit_obj)

        return {
            "lib": lib_slug,
            "query": q_stripped,
            "layer": primary_layer,
            "sources_count": n_sources,
            "chunks_count": n_chunks,
            "total_hits": total_hits,
            "hits": formatted_hits,
            "notice": "locator_only: verify against the original page before quoting",
        }
    finally:
        con.close()


def format_search_human(result: dict[str, Any]) -> str:
    if result["total_hits"] == 0:
        return (
            f"0 hits (lib: {result['lib']}, sources {result['sources_count']}, "
            f"chunks {result['chunks_count']}, tokenizer trigram+like)"
        )
    lines: list[str] = [
        f"=== {result['total_hits']} hits (showing {len(result['hits'])}, layer={result['layer']}) ==="
    ]
    for h in result["hits"]:
        prefix = "【非原件】" if h.get("non_original") else ""
        p_print = f"{h['page_print']}" if h["page_print"] is not None else "-"
        if h.get("page_est") and h["page_print"] is not None:
            p_print = f"{h['page_print']}(est)"
        p_pdf = f"{h['page_pdf']}" if h["page_pdf"] is not None else "-"
        src_col = f"{h['source_id']}（{h['source_note']}）" if h.get("source_note") else h["source_id"]
        line = (
            f"{prefix}{h['chunk_id']} | {src_col} | p.{p_print}（PDF {p_pdf}） | "
            f"{h['section']} | {h['kind']} | {h['tier']}/{h['role']}/{h['quote_policy']} | "
            f"{h['snippet']} | {h['must_verify_with']}"
        )
        lines.append(line)
        for note in h.get("errata") or []:
            lines.append(f"  ⚠ errata (p.{h['page_print']}): {note}")
    lines.append("locator_only: verify against the original page before quoting")
    return "\n".join(lines)


# ============================================================================
# Verify / Page / Fidelity / Grep-Personal
# ============================================================================

def verify_chunk(lib_slug: str, registry: dict[str, Any], chunk_id: str) -> dict[str, Any]:
    lib_root = resolve_lib_root(lib_slug, registry)
    db_path = db_path_for(lib_root, lib_slug)
    if not db_path.is_file():
        raise FileNotFoundError(f"Index database missing: {db_path}")

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        crow = con.execute("SELECT * FROM chunks WHERE chunk_id = ?", (chunk_id,)).fetchone()
        if crow is None:
            raise ValueError(f"Unknown chunk_id: {chunk_id}")
        srows = con.execute("SELECT source_id, data FROM sources").fetchall()
    finally:
        con.close()

    sources_by_id = {r["source_id"]: json.loads(r["data"]) for r in srows}
    sources_by_path = {
        s["path"]: s for s in sources_by_id.values() if isinstance(s.get("path"), str)
    }

    chunk = dict(crow)
    src = sources_by_id[chunk["source_id"]]
    mvw = chunk.get("must_verify_with") or ""
    matched_target = sources_by_id.get(mvw) or sources_by_path.get(mvw)
    target_src = matched_target or src
    target_rel_path = (
        matched_target["path"]
        if (matched_target and isinstance(matched_target.get("path"), str))
        else (mvw if mvw else src["path"])
    )
    target_abs_path = check_path_in_root(lib_root, target_rel_path)

    page_print = chunk.get("page_print")
    page_pdf = chunk.get("page_pdf")
    spread_side: str | None = None
    t_rule = target_src.get("page_rule")

    if isinstance(t_rule, dict) and t_rule.get("type") == "spread" and page_print is not None:
        page_pdf, spread_side = spread_print_to_pdf(int(page_print), t_rule)
    elif page_pdf is None and page_print is not None and isinstance(t_rule, dict):
        page_pdf = compute_pdf_page_from_print(int(page_print), t_rule)

    role = chunk.get("role")
    target_fmt = target_src.get("format", "")
    m_line = re.search(r"\[L(\d+)-L(\d+)\]\s*$", chunk.get("section") or "")
    line_start = int(m_line.group(1)) if m_line else None
    line_end = int(m_line.group(2)) if m_line else None

    cmd_str = ""
    if target_fmt == 'pdf_text_export' and page_pdf is not None:
        cmd_str = shlex.join(["loclib", "page", lib_slug, target_src["source_id"], "--pdf", str(page_pdf)])
    elif line_start is not None and line_end is not None and str(target_abs_path).lower().endswith((".htm", ".html")):
        cmd_str = f'sed -n \'{line_start},{line_end}p\' "{target_abs_path}"'
    elif src.get("verify_each_file") and target_abs_path.is_file():
        cmd_str = "open " + shlex.quote(str(target_abs_path))
    elif role == "transcription" or target_fmt == "verify_only" and isinstance(t_rule, dict) and t_rule.get("type") == "spread":
        if str(target_abs_path).lower().endswith(".pdf") and page_pdf is not None:
            out_prefix = f"/tmp/verify_{chunk['source_id']}_p{page_print or page_pdf}"
            cmd_str = f'pdftoppm -png -r 200 -f {page_pdf} -l {page_pdf} "{target_abs_path}" "{out_prefix}"'
        else:
            cmd_str = f'ls -la "{target_abs_path}"'
    elif str(target_abs_path).lower().endswith(".pdf") and page_print is not None:
        cmd_str = f"loclib page {lib_slug} {target_src['source_id']} --print-page {page_print}"
    elif str(target_abs_path).lower().endswith(".pdf") and page_pdf is not None:
        cmd_str = f"loclib page {lib_slug} {target_src['source_id']} --pdf {page_pdf}"
    else:
        cmd_str = f'open "{target_abs_path}"'

    errata_notes = [
        e["note"]
        for e in (src.get("known_errata") or [])
        if e.get("note") and (e.get("page") is None or e.get("page") == page_print)
    ]

    info = {
        "chunk_id": chunk_id,
        "source_id": chunk["source_id"],
        "role": role,
        "tier": chunk["tier"],
        "page_print": page_print,
        "page_pdf": page_pdf,
        "spread_side": spread_side,
        "must_verify_with": str(target_abs_path),
        "command": cmd_str,
        "errata": errata_notes,
        "verification_state": "locator_only",
    }
    if target_fmt == 'pdf_text_export':
        info.update(witness_kind='pdf_text_export')
    if line_start is not None and line_end is not None:
        info["line_start"] = line_start
        info["line_end"] = line_end
    return info


def extract_realtime_page(
    lib_slug: str,
    registry: dict[str, Any],
    source_id: str,
    print_page: int | None = None,
    pdf_page: int | None = None,
) -> str:
    """Real-time pdftotext extraction for a single print page or PDF page (§6 page command)."""
    if (print_page is None) == (pdf_page is None):
        raise ValueError("Specify exactly one of --print-page or --pdf")
    if pdf_page is not None and pdf_page < 1:
        raise ValueError("--pdf must be >= 1")
    lib_root = resolve_lib_root(lib_slug, registry)
    manifest = load_manifest(lib_root)
    sources_by_id = {s["source_id"]: s for s in manifest.get("sources", [])}
    sources_by_path = {s["path"]: s for s in manifest.get("sources", []) if isinstance(s.get("path"), str)}
    if source_id not in sources_by_id:
        raise ValueError(f"Unknown source_id {source_id!r} in library {lib_slug}")

    src = sources_by_id[source_id]
    if src.get("format") == "pdf_text_export":
        if pdf_page is None:
            raise ValueError("A PDF text export is addressed by physical PDF page only (--pdf)")
        pages = page_export(check_path_in_root(lib_root, src["path"]))
        if pdf_page > len(pages):
            raise ValueError("PDF page beyond the end of the export")
        return pages[pdf_page-1]
    target_src = src
    if src.get("format") not in {"pdf_text", "verify_only"} or not str(src.get("path", "")).lower().endswith(".pdf"):
        mvw = src.get("must_verify_with", "")
        target_src = sources_by_id.get(mvw) or sources_by_path.get(mvw) or src

    pdf_rel = target_src.get("path")
    if (not isinstance(pdf_rel, str) or not pdf_rel.lower().endswith(".pdf")) and isinstance(src.get("must_verify_with"), str) and src["must_verify_with"].lower().endswith(".pdf"):
        pdf_rel = src["must_verify_with"]
    if not isinstance(pdf_rel, str) or not pdf_rel.lower().endswith(".pdf"):
        raise ValueError(f"Source {source_id} does not point to a PDF file for real-time pdftotext")

    pdf_path = check_path_in_root(lib_root, pdf_rel)
    if pdf_page is None:
        assert print_page is not None
        rule = target_src.get("page_rule") or src.get("page_rule")
        csv_map = (
            load_csv_page_map(lib_root, rule["path"])
            if isinstance(rule, dict) and rule.get("type") == "csv"
            else None
        )
        pdf_page = compute_pdf_page_from_print(print_page, rule, csv_map)
        if pdf_page is None:
            if rule and rule.get("first_numbered_pdf"):
                raise ValueError("This printed page is outside the verified page range")
            pdf_page = print_page

    pdftotext = find_binary("pdftotext")
    if not pdftotext:
        raise RuntimeError("pdftotext not found")
    proc = subprocess.run(
        [pdftotext, "-f", str(pdf_page), "-l", str(pdf_page), str(pdf_path), "-"],
        capture_output=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"pdftotext failed: {proc.stderr.decode('utf-8', 'replace')[:200]}")
    text = proc.stdout.decode("utf-8", errors="replace").replace("\x0c", "").strip()
    if print_page is not None:
        header = f"=== {lib_slug} | {source_id} | print p.{print_page} -> PDF p.{pdf_page} ({pdf_path.name}) ==="
        tag = f"p{print_page}"
    else:
        header = f"=== {lib_slug} | {source_id} | PDF p.{pdf_page} ({pdf_path.name}) ==="
        tag = f"pdf{pdf_page}"
    if not text:
        # Say so explicitly for scans without a text layer, and give the page-image command.
        text = (
            f"(no text layer on this page: scanned image. View it with: pdftoppm -png -r 200 -f {pdf_page} -l {pdf_page} "
            f"\"{pdf_path}\" /tmp/page_{source_id}_{tag})"
        )
    return f"{header}\n{text}\nlocator_only: verify against the original page before quoting"


def normalize_for_fidelity(text: str) -> str:
    """Strip markdown blockquote markers, inline 〔...〕 locators, and all whitespace."""
    t = re.sub(r"^>\s*", "", text, flags=re.M)
    t = re.sub(r"〔[^〕\n]{1,40}〕", "", t)
    t = re.sub(r"\s+", "", t)
    return t


def run_fidelity(lib_slug: str, registry: dict[str, Any], sample_size: int = 30, seed: int = 42) -> dict[str, Any]:
    """Randomly sample chunks and verify whitespace-stripped substring against re-extracted source."""
    lib_root = resolve_lib_root(lib_slug, registry)
    db_path = db_path_for(lib_root, lib_slug)
    if not db_path.is_file():
        raise FileNotFoundError(f"Index database missing: {db_path}")

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        srows = con.execute("SELECT source_id, data FROM sources").fetchall()
        crows = con.execute("SELECT * FROM chunks ORDER BY chunk_id ASC").fetchall()
    finally:
        con.close()

    sources_by_id = {r["source_id"]: json.loads(r["data"]) for r in srows}
    sources_by_path = {s["path"]: s for s in sources_by_id.values() if isinstance(s.get("path"), str)}
    chunks_by_source: dict[str, list[dict[str, Any]]] = {}
    for r in crows:
        c = dict(r)
        chunks_by_source.setdefault(c["source_id"], []).append(c)

    rng = random.Random(seed)
    source_reports: list[dict[str, Any]] = []
    transcription_to_verify: list[dict[str, Any]] = []
    total_tested = 0
    total_passed = 0

    for sid, src in sources_by_id.items():
        fmt = src.get("format", "")
        role = src.get("role", "")
        src_chunks = chunks_by_source.get(sid, [])

        if fmt == "verify_only" or role == "verify_only":
            continue

        if role == "transcription":
            mvw = str(src.get("must_verify_with", "") or "")
            target_is_verify_only = (mvw in sources_by_id and sources_by_id[mvw].get("format") == "verify_only")
            is_self_text = (
                fmt in {"txt", "md", "html", "htm"}
                and bool(mvw)
                and not target_is_verify_only
                and not mvw.lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff"))
                and (src.get("verify_each_file") or mvw == str(src.get("path", "")) or str(src.get("path", "")).startswith(mvw + "/"))
            )
            transcription_to_verify.append(
                {
                    "source_id": sid,
                    "chunks_count": len(src_chunks),
                    "must_verify_with": mvw,
                    "status": "self-text sampled (speech-recognition errors still need the original audio/scan)" if is_self_text else "manual_page_check",
                }
            )
            if not is_self_text:
                source_reports.append(
                    {
                        "source_id": sid,
                        "role": role,
                        "format": fmt,
                        "status": "manual_page_check",
                        "sampled": 0,
                        "passed": 0,
                        "rate": None,
                    }
                )
                continue

        if role in DERIVATIVE_ROLES:
            source_reports.append(
                {
                    "source_id": sid,
                    "role": role,
                    "format": fmt,
                    "status": "derivative_skipped",
                    "sampled": 0,
                    "passed": 0,
                    "rate": None,
                }
            )
            continue

        # Text-layer sources: pdf_text, structured_extract, epub source_text, txt source_text
        if not src_chunks:
            continue

        # Prepare re-extracted clean text from original source
        if fmt in ("pdf_text", "pdf_text_export"):
            pdf_path = check_path_in_root(lib_root, src["path"])
            pages = page_export(pdf_path) if fmt == "pdf_text_export" else extract_pdf_pages_raw(pdf_path)
            rheaders = detect_pdf_running_headers(pages)
            cleaned_pages = [clean_pdf_page_lines(p, rheaders)[0] for p in pages]
            full_clean = normalize_for_fidelity("".join(cleaned_pages))
        elif role == "structured_extract":
            mvw = src.get("must_verify_with", "")
            target_src = sources_by_id.get(mvw) or sources_by_path.get(mvw)
            pdf_rel = target_src["path"] if target_src else mvw
            pdf_path = check_path_in_root(lib_root, pdf_rel)
            pages = extract_pdf_pages_raw(pdf_path)
            rheaders = detect_pdf_running_headers(pages)
            cleaned_pages = [clean_pdf_page_lines(p, rheaders)[0] for p in pages]
            full_clean = normalize_for_fidelity("".join(cleaned_pages))
        elif fmt == "epub":
            epub_path = check_path_in_root(lib_root, src["path"])
            items = read_epub_spine_items(epub_path)
            texts: list[str] = []
            for _, raw_html in items:
                p = EPUBItemParser()
                p.feed(raw_html)
                p._flush_block()
                texts.extend(b["text"] for b in p.blocks if b["text"])
            full_clean = normalize_for_fidelity("".join(texts))
        elif fmt in {"html", "htm"}:
            files = resolve_source_files(lib_root, src, [])
            texts = []
            for f in files:
                witness = HTMLWitness()
                witness.feed(read_html_text(f, src))
                witness.close()
                texts.extend(witness.parts)
            full_clean = normalize_for_fidelity("".join(texts))
        else:
            files = resolve_source_files(lib_root, src, [])
            full_clean = normalize_for_fidelity("".join(f.read_text(encoding="utf-8", errors="replace") for f in files))

        k = min(sample_size, len(src_chunks))
        sampled = rng.sample(src_chunks, k)
        passed = 0
        failures: list[str] = []
        for ch in sampled:
            needle = normalize_for_fidelity(ch["text"])
            if not needle or needle in full_clean:
                passed += 1
            else:
                failures.append(ch["chunk_id"])

        total_tested += k
        total_passed += passed
        rate = (passed / k * 100.0) if k else 100.0
        source_reports.append(
            {
                "source_id": sid,
                "role": role,
                "format": fmt,
                "status": "ok" if passed == k else "fail",
                "sampled": k,
                "passed": passed,
                "rate": round(rate, 2),
                "failures": failures,
            }
        )

    overall_rate = (total_passed / total_tested * 100.0) if total_tested else 100.0
    return {
        "lib": lib_slug,
        "seed": seed,
        "sample_per_source": sample_size,
        "total_tested": total_tested,
        "total_passed": total_passed,
        "overall_rate": round(overall_rate, 2),
        "sources": source_reports,
        "transcription_manual_verify": transcription_to_verify,
    }


# Built-in personal-data detectors. They catch typical leaks of private notes
# into a corpus: e-mail addresses, phone numbers and timestamped dates that look
# like personal records. A private rules file can add literal strings.
BUILTIN_PERSONAL_REGEXES = {
    "email": r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",
    "phone_intl": r"(?<![\w+])\+\d{1,3}[ -]?\d{2,4}[ -]?\d{3,4}[ -]?\d{3,4}(?!\d)",
    "phone_cn_mobile": r"(?<!\d)1[3-9]\d{9}(?!\d)",
    "datetime_stamp": r"(?<!\d)\d{4}-\d{1,2}-\d{1,2}[ T]\d{1,2}:\d{2}(?!\d)",
}


def personal_rules_path() -> Path:
    return Path(os.environ.get("LOCLIB_PERSONAL_PATTERNS",
                               Path.home() / ".config/locatorlib/personal_patterns.json")).expanduser()


def personal_rules() -> dict[str, Any]:
    """Load optional private rules.

    Format: {"patterns": [literal strings], "exemptions": {lib: [regex, ...]}, "disable_builtin": [names]}.
    The file must be owned by the current user with mode 600, because the literal
    patterns are themselves private. Without the file only the built-in detectors run.
    """
    path = personal_rules_path()
    if not path.exists():
        return {"patterns": [], "exemptions": {}, "disable_builtin": []}
    try:
        with path.open(encoding="utf-8") as stream:
            st = os.fstat(stream.fileno())
            if st.st_mode & 0o777 != 0o600 or st.st_uid != os.getuid():
                raise ValueError(f"Personal-pattern rules must be owned by you with mode 600: {path}")
            try:
                rules = json.load(stream)
            except (ValueError, UnicodeError):
                raise ValueError(f"Personal-pattern rules are not valid JSON: {path}") from None
    except OSError as exc:
        raise ValueError(f"Cannot read personal-pattern rules: {path} ({exc.strerror})") from None

    def string_list(values):
        return isinstance(values, list) and all(isinstance(x, str) and x.strip() for x in values)

    if not isinstance(rules, dict):
        raise ValueError(f"Personal-pattern rules must be a JSON object: {path}")
    if not string_list(rules.get("patterns", [])):
        raise ValueError(f"'patterns' must be a list of non-empty strings: {path}")
    exemptions = rules.get("exemptions", {})
    if not isinstance(exemptions, dict) or not all(string_list(v) for v in exemptions.values()):
        raise ValueError(f"'exemptions' must map library names to regex lists: {path}")
    if not string_list(rules.get("disable_builtin", [])):
        raise ValueError(f"'disable_builtin' must be a list of detector names: {path}")
    return {"patterns": rules.get("patterns", []), "exemptions": exemptions,
            "disable_builtin": rules.get("disable_builtin", [])}


def run_grep_personal(lib_slug: str, registry: dict[str, Any]) -> dict[str, Any]:
    """Scan indexed section and text fields for non-exempt personal-data matches."""
    lib_root = resolve_lib_root(lib_slug, registry)
    rules = personal_rules()
    patterns = rules["patterns"]
    disabled = set(rules.get("disable_builtin", []))
    detectors = {name: re.compile(expr) for name, expr in BUILTIN_PERSONAL_REGEXES.items() if name not in disabled}
    library_exemptions = rules.get("exemptions", {})
    db_path = db_path_for(lib_root, lib_slug)
    if not db_path.is_file():
        raise FileNotFoundError(f"Index database missing: {db_path}")

    try:
        exemptions = [re.compile(expr) for expr in library_exemptions.get(lib_slug, [])]
    except re.error:
        raise ValueError(f"Invalid exemption regex for {lib_slug}") from None
    hits: list[dict[str, Any]] = []
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT chunk_id, source_id, section, text FROM chunks").fetchall()
        for row in rows:
            hay = f"{row['section'] or ''}\n{row['text'] or ''}"
            spans = [m.span() for expr in exemptions for m in expr.finditer(hay)]

            def exempt(lo: int, hi: int) -> bool:
                return any(a <= lo and hi <= b for a, b in spans)

            for pat in patterns:
                pos = hay.find(pat)
                while pos >= 0:
                    if not exempt(pos, pos + len(pat)):
                        hits.append({"chunk_id": row["chunk_id"], "source_id": row["source_id"], "pattern": pat})
                        break
                    pos = hay.find(pat, pos + 1)
            for name, expr in detectors.items():
                if any(not exempt(*m.span()) for m in expr.finditer(hay)):
                    hits.append({"chunk_id": row["chunk_id"], "source_id": row["source_id"], "pattern": f"<{name}>"})
    finally:
        con.close()

    return {
        "lib": lib_slug,
        "patterns_checked": len(patterns) + len(detectors),
        "chunks_scanned": len(rows),
        "hits_count": len(hits),
        "hits": hits,
    }


# ============================================================================
# CLI command handlers
# ============================================================================

def cmd_libs(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    libs = registry.get("libs", {})
    rows: list[dict[str, Any]] = []
    for slug, root_str in libs.items():
        root_p = lib_root_path(registry, slug)
        m_ok = (root_p / INDEX_DIRNAME / MANIFEST_FILENAME).is_file()
        db_ok = (root_p / INDEX_DIRNAME / f"{slug}.sqlite").is_file()
        rows.append(
            {
                "lib": slug,
                "root": root_str,
                "root_exists": root_p.is_dir(),
                "manifest": "ok" if m_ok else "missing",
                "sqlite": "ok" if db_ok else "missing",
            }
        )
    if getattr(args, "json", False):
        print(json.dumps({"libs": rows, "external_readonly": registry.get("external_readonly", {})}, ensure_ascii=False, indent=2))
        return 0
    for r in rows:
        print(f"{r['lib']} | root={'ok' if r['root_exists'] else 'missing'} | manifest={r['manifest']} | sqlite={r['sqlite']} | {r['root']}")
    ext = registry.get("external_readonly", {})
    if ext:
        for k, v in ext.items():
            print(f"[external_readonly] {k}: {v}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    lib_root = resolve_lib_root(args.lib, registry)
    mpath = manifest_path_for(lib_root)
    dbpath = db_path_for(lib_root, args.lib)
    pdftotext = find_binary("pdftotext")

    fts_ok = False
    try:
        con = sqlite3.connect(":memory:")
        con.execute("CREATE VIRTUAL TABLE _t USING fts5(x, tokenize='trigram')")
        con.close()
        fts_ok = True
    except sqlite3.Error:
        fts_ok = False

    status = {
        "lib": args.lib,
        "root": str(lib_root),
        "root_ok": lib_root.is_dir(),
        "manifest": "ok" if mpath.is_file() else "missing",
        "sqlite": "ok" if dbpath.is_file() else "missing",
        "pdftotext": pdftotext or "missing",
        "fts5_trigram": "ok" if fts_ok else "fail",
    }
    needs_pdftotext = False
    if mpath.is_file():
        for src in load_manifest(lib_root).get("sources", []):
            paths = src.get("path") if isinstance(src.get("path"), list) else [str(src.get("path", ""))]
            if src.get("format") == "pdf_text" or any(str(x).lower().endswith(".pdf") for x in paths):
                needs_pdftotext = True
    status["pdftotext_required"] = needs_pdftotext
    all_ok = (
        status["root_ok"]
        and status["manifest"] == "ok"
        and status["sqlite"] == "ok"
        and (status["pdftotext"] != "missing" or not needs_pdftotext)
        and status["fts5_trigram"] == "ok"
    )
    if getattr(args, "json", False):
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        print(f"lib: {status['lib']}")
        print(f"root: {status['root']} ({'ok' if status['root_ok'] else 'missing'})")
        print(f"manifest: {status['manifest']} ({mpath})")
        print(f"sqlite: {status['sqlite']} ({dbpath})")
        print(f"pdftotext: {status['pdftotext']}")
        print(f"fts5_trigram: {status['fts5_trigram']}")
        print(f"doctor: {'ok' if all_ok else 'incomplete'}")
    return 0 if all_ok else 1


def cmd_manifest_show(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    lib_root = resolve_lib_root(args.lib, registry)
    manifest = load_manifest(lib_root)
    if getattr(args, "json", False):
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0
    print(f"lib: {args.lib} ({lib_root})")
    for s in manifest.get("sources", []):
        print(
            f"{s['source_id']} | {s.get('format')} | {s.get('tier')} | "
            f"{s.get('role')} | {s.get('quote_policy')} | {s.get('path')}"
        )
    return 0


def cmd_index_build(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    res = build_library_index(args.lib, registry, force=args.force)
    print(
        f"built {args.lib}: {res['sources_total']} sources, "
        f"{res['chunks_total']} chunks (null_page_print={res['null_page_print_chunks']})"
    )
    return 0


def cmd_index_status(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    lib_root = resolve_lib_root(args.lib, registry)
    db_path = db_path_for(lib_root, args.lib)
    if not db_path.is_file():
        print(f"sqlite: missing ({db_path})")
        return 1
    con = sqlite3.connect(db_path)
    try:
        n_sources = con.execute("SELECT count(*) FROM sources").fetchone()[0]
        n_chunks = con.execute("SELECT count(*) FROM chunks").fetchone()[0]
        role_rows = con.execute("SELECT role, count(*) FROM chunks GROUP BY role ORDER BY role").fetchall()
        null_pages = con.execute("SELECT count(*) FROM chunks WHERE page_print IS NULL").fetchone()[0]
    finally:
        con.close()
    role_counts = {r[0]: r[1] for r in role_rows}
    info = {
        "lib": args.lib,
        "db": str(db_path),
        "sources": n_sources,
        "chunks": n_chunks,
        "role_counts": role_counts,
        "null_page_print_chunks": null_pages,
    }
    if getattr(args, "json", False):
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(f"lib: {args.lib}")
        print(f"sources: {n_sources}")
        print(f"chunks: {n_chunks}")
        print(f"roles: {json.dumps(role_counts, ensure_ascii=False)}")
        print(f"null_page_print_chunks: {null_pages}")
        print(f"db: {db_path}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    res = search_library(
        lib_slug=args.lib,
        registry=registry,
        query=args.query,
        source_filter=args.source,
        kind_filter=args.kind,
        role_filter=args.role,
        tier_filter=args.tier,
        page_filter=args.page,
        limit=args.limit,
        show_sensitive=getattr(args, "show_sensitive", False),
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_search_human(res))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    info = verify_chunk(args.lib, registry, args.chunk_id)
    if getattr(args, "json", False):
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    print(f"chunk_id: {info['chunk_id']}")
    print(f"source_id: {info['source_id']} ({info['tier']}/{info['role']})")
    p_print = info["page_print"] if info["page_print"] is not None else "-"
    p_pdf = info["page_pdf"] if info["page_pdf"] is not None else "-"
    side_str = f" {info['spread_side']}" if info.get("spread_side") else ""
    print(f"page_print: p.{p_print}")
    print(f"page_pdf: PDF {p_pdf}{side_str}")
    if info.get("line_start") is not None and info.get("line_end") is not None:
        print(f"lines: L{info['line_start']}-L{info['line_end']}")
    print(f"must_verify_with: {info['must_verify_with']}")
    print(f"verify_command: {info['command']}")
    for note in info.get("errata") or []:
        print(f"⚠ errata: {note}")
    print("verification_state: locator_only")
    return 0


def cmd_page(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    out = extract_realtime_page(
        args.lib,
        registry,
        args.source_id,
        print_page=args.print_page,
        pdf_page=args.pdf,
    )
    print(out)
    return 0


def cmd_fidelity(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    rep = run_fidelity(args.lib, registry, sample_size=args.sample, seed=args.seed)
    if getattr(args, "json", False):
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(f"fidelity ({rep['lib']}): {rep['total_passed']}/{rep['total_tested']} ({rep['overall_rate']}%)")
        for s in rep["sources"]:
            if s["status"] == "manual_page_check":
                print(f"  - {s['source_id']} [{s['role']}]: manual page check needed (skipped)")
            elif s["status"] == "derivative_skipped":
                print(f"  - {s['source_id']} [{s['role']}]: derivative (skipped)")
            else:
                print(f"  - {s['source_id']} [{s['format']}/{s['role']}]: {s['passed']}/{s['sampled']} ({s['rate']}%)")
        if rep["transcription_manual_verify"]:
            print("needs manual check against page images:")
            for t in rep["transcription_manual_verify"]:
                print(f"  * {t['source_id']} ({t['chunks_count']} chunks) -> {t['must_verify_with']}")
    return 0 if rep["total_passed"] == rep["total_tested"] else 1


def cmd_grep_personal(args: argparse.Namespace) -> int:
    registry = load_registry(args.registry)
    rep = run_grep_personal(args.lib, registry)
    if getattr(args, "json", False):
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(
            f"grep-personal ({rep['lib']}): {rep['hits_count']} hits "
            f"(scanned {rep['chunks_scanned']} chunks against {rep['patterns_checked']} patterns)"
        )
        for h in rep["hits"]:
            print(f"  ! HIT {h['chunk_id']} ({h['source_id']}): {h['pattern']}")
    return 0 if rep["hits_count"] == 0 else 2


# ============================================================================
# ArgumentParser
# ============================================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="loclib",
        description="locatorlib core — single-library locator engine (locator_only, hard library isolation)",
    )
    parser.add_argument(
        "--registry",
        type=Path,
        default=None,
        help="Path to registry.json (defaults to $LOCLIB_REGISTRY, then ./registry.json)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. libs
    p_libs = sub.add_parser("libs", help="list registered libraries and their state")
    p_libs.add_argument("--json", action="store_true", help="JSON output")
    p_libs.set_defaults(func=cmd_libs)

    # 2. doctor <lib>
    p_doc = sub.add_parser("doctor", help="check root, manifest, sqlite, pdftotext and FTS5 trigram support")
    p_doc.add_argument("lib", help="library name (slug registered in registry.json)")
    p_doc.add_argument("--json", action="store_true", help="JSON output")
    p_doc.set_defaults(func=cmd_doctor)

    # 3. manifest show <lib>
    p_man = sub.add_parser("manifest", help="show the hand-written library.json manifest")
    p_man_sub = p_man.add_subparsers(dest="manifest_command", required=True)
    p_man_show = p_man_sub.add_parser("show", help="print the manifest (written by hand; the engine never generates it)")
    p_man_show.add_argument("lib", help="library name")
    p_man_show.add_argument("--json", action="store_true", help="JSON output")
    p_man_show.set_defaults(func=cmd_manifest_show)

    # 4 & 5. index build <lib> [--force] / index status <lib>
    p_idx = sub.add_parser("index", help="build or inspect the SQLite FTS5 index")
    p_idx_sub = p_idx.add_subparsers(dest="index_command", required=True)
    p_idx_build = p_idx_sub.add_parser("build", help="build the index; writes chunks.jsonl, build-log.jsonl and BUILD_REPORT counts")
    p_idx_build.add_argument("lib", help="library name")
    p_idx_build.add_argument("--force", action="store_true", help="force a rebuild")
    p_idx_build.set_defaults(func=cmd_index_build)

    p_idx_status = p_idx_sub.add_parser("status", help="show source and chunk counts")
    p_idx_status.add_argument("lib", help="library name")
    p_idx_status.add_argument("--json", action="store_true", help="JSON output")
    p_idx_status.set_defaults(func=cmd_index_status)

    # 6. search <lib> "<q>" [filters] [--json]
    p_search = sub.add_parser("search", help="search one library (>=3 chars: FTS5 trigram; <3 chars: LIKE scan)")
    p_search.add_argument("lib", help="library name (`all` is rejected)")
    p_search.add_argument("query", help="query")
    p_search.add_argument("--source", default=None, help="filter by source_id")
    p_search.add_argument("--kind", default=None, help="filter by kind (正文 body / 注 note / 表 table / 图 figure / 标题 heading / 其他 other)")
    p_search.add_argument("--role", default=None, help="filter by role")
    p_search.add_argument("--tier", default=None, help="filter by tier")
    p_search.add_argument("--page", default=None, help="filter by printed page or range (e.g. 82 or 46-83)")
    p_search.add_argument("--limit", type=int, default=8, help="maximum hits (default 8)")
    p_search.add_argument("--show-sensitive", action="store_true", help="show snippets that match the library's sensitive_patterns")
    p_search.add_argument("--json", action="store_true", help="JSON output")
    p_search.set_defaults(func=cmd_search)

    # 7. verify <lib> <chunk_id>
    p_ver = sub.add_parser("verify", help="print original file, printed page, PDF page and a command to open it")
    p_ver.add_argument("lib", help="library name")
    p_ver.add_argument("chunk_id", help="chunk_id")
    p_ver.add_argument("--json", action="store_true", help="JSON output")
    p_ver.set_defaults(func=cmd_verify)

    # 8. page <lib> <source_id> (--print-page N | --pdf N)
    p_page = sub.add_parser("page", help="extract one printed page or physical PDF page live from the original (not from the index)")
    p_page.add_argument("lib", help="library name")
    p_page.add_argument("source_id", help="source_id")
    p_page_grp = p_page.add_mutually_exclusive_group(required=True)
    p_page_grp.add_argument("--print-page", type=int, default=None, help="printed page N")
    p_page_grp.add_argument("--pdf", type=int, default=None, help="physical PDF page N")
    p_page.set_defaults(func=cmd_page)

    # 9. fidelity <lib> [--sample 30] [--seed S]
    p_fid = sub.add_parser("fidelity", help="sample chunks, re-extract the original and assert whitespace-stripped substring match; text-layer sources must reach 100%%")
    p_fid.add_argument("lib", help="library name")
    p_fid.add_argument("--sample", type=int, default=30, help="chunks sampled per source (default 30)")
    p_fid.add_argument("--seed", type=int, default=42, help="random seed (default 42)")
    p_fid.add_argument("--json", action="store_true", help="JSON output")
    p_fid.set_defaults(func=cmd_fidelity)

    # 10. grep-personal <lib>
    p_gp = sub.add_parser("grep-personal", help="scan the whole index for personal data (built-in detectors + optional private literals); non-zero exit on any hit")
    p_gp.add_argument("lib", help="library name")
    p_gp.add_argument("--json", action="store_true", help="JSON output")
    p_gp.set_defaults(func=cmd_grep_personal)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
