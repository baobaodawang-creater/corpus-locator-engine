#!/usr/bin/env python3
"""Read-only lookup over hand-built reference tables of one library.

A reference table is a JSON file ``<data>/<lib>/ref_<table>.json`` holding
``items``. Every quoted entry inside an item must carry its chunk_id, PDF page,
printed page, quote_policy and verification status, so a table row is always a
pointer back into the indexed library. Conflicting statements are listed side by
side; this module never picks one. It never writes anything.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path

TABLE_RE = re.compile(r'[a-z0-9_]{1,64}')
NOTICE = 'Entries are quoted from the indexed text (locator_only); verify against the original page before quoting.'

_OPENCC_T2S = None


def _norm(text: str | None) -> str:
    s = unicodedata.normalize('NFKC', (text or '').strip())
    if not s:
        return ''
    global _OPENCC_T2S
    if _OPENCC_T2S is None:
        try:
            from opencc import OpenCC
            _OPENCC_T2S = OpenCC('t2s')
        except Exception:
            _OPENCC_T2S = False
    if _OPENCC_T2S:
        s = _OPENCC_T2S.convert(s)
    return s.lower()


def resolve_ref_file(lib_slug: str, table: str, data_dir: Path | None = None) -> Path | None:
    if not TABLE_RE.fullmatch(table or ''):
        raise ValueError(f'Invalid table name: {table!r} (use [a-z0-9_])')
    if data_dir is None:
        from . import engine
        data_dir = engine.data_root()
    base = Path(data_dir).expanduser().resolve()
    cand = base / lib_slug / f'ref_{table}.json'
    return cand if cand.is_file() else None


def query_ref(lib_slug: str, table: str, query: str | None = None, data_dir: Path | None = None) -> dict:
    from . import core
    registry = core.load_registry()
    core.resolve_lib_root(lib_slug, registry)  # same isolation rules as every other command
    path = resolve_ref_file(lib_slug, table, data_dir=data_dir)
    if path is None:
        return {
            'lib': lib_slug, 'table': table, 'query': query or '', 'status': 'not_built',
            'message': f'{lib_slug} / {table}: reference table not built.', 'matches': [], 'notice': NOTICE,
        }
    data = json.loads(path.read_text(encoding='utf-8'))
    items = data.get('items', [])
    q = (query or '').strip()
    if not q:
        return {
            'lib': lib_slug, 'table': table, 'query': '', 'status': 'ok', 'data_path': str(path),
            'total_items': len(items), 'scope_note': data.get('scope_note', ''),
            'matches': items, 'notice': data.get('notice', NOTICE),
        }
    nq = _norm(q)
    tokens = [t for t in re.split(r'[\s、,，/／]+', nq) if t]
    exact_hits, partial_hits, text_hits = [], [], []
    for item in items:
        title = _norm(item.get('topic') or item.get('name') or '')
        aliases = [_norm(a) for a in item.get('aliases', [])]
        cat = _norm(item.get('category', ''))
        all_names = [title] + aliases
        if nq in all_names or any(t in all_names for t in tokens):
            exact_hits.append(item)
        elif any((t in name or name in t) for t in tokens for name in all_names if name) or (nq and nq in cat):
            partial_hits.append(item)
        else:
            hay = _norm(' '.join([
                item.get('rule', ''), item.get('primary', ''), item.get('secondary', ''),
                item.get('counter', ''),
                ' '.join(e.get('quote', '') for e in item.get('entries', [])),
            ]))
            if all(t in hay for t in tokens):
                text_hits.append(item)
    matches = exact_hits or partial_hits or text_hits
    return {
        'lib': lib_slug, 'table': table, 'query': q, 'status': 'ok' if matches else 'no_hit',
        'data_path': str(path), 'matches': matches, 'notice': data.get('notice', NOTICE),
    }


def _fmt_cite(e: dict) -> list[str]:
    pdf = e['page_pdf'] if e.get('page_pdf') is not None else '-'
    pr = e['page_print'] if e.get('page_print') is not None else '-'
    side = f"[{e['side']}] " if e.get('side') else ''
    lbl = f"{e['label']} | " if e.get('label') else ''
    crop = f" | crop: {e['evidence_crop']}" if e.get('evidence_crop') else ''
    meta = f"{e['chunk_id']} | PDF {pdf} | p.{pr} | {e.get('quote_policy', '')} | {e.get('verify_status', 'unchecked')}{crop}"
    out = [f"  - {side}{lbl}{meta}", f"    \"{e['quote']}\""]
    if e.get('verify_note'):
        out.append(f"    note: {e['verify_note']}")
    return out


def format_ref(result: dict) -> str:
    lines = [f"[ref | {result['lib']} / {result['table']}] query: {result.get('query') or '(whole table)'}"]
    if result['status'] == 'not_built':
        lines += [result['message'], result.get('notice', NOTICE)]
        return '\n'.join(lines) + '\n'
    if result['status'] == 'no_hit':
        lines.append('No matching entry (this does not mean the source is silent; try a full-text search).')
        lines.append(result.get('notice', NOTICE))
        return '\n'.join(lines) + '\n'
    if result.get('scope_note'):
        lines.append(result['scope_note'])
    for item in result.get('matches', []):
        head = item.get('topic') or item.get('name') or ''
        sig = f" ({item['signature']})" if item.get('signature') else ''
        cat = f"[{item['category']}] " if item.get('category') else ''
        lines.append(f"\n* {cat}{head}{sig}")
        for key, label in (('primary', 'primary'), ('secondary', 'secondary'),
                           ('counter', 'counter-evidence'), ('rule', 'rule')):
            if item.get(key):
                lines.append(f"  {label}: {item[key]}")
        for e in item.get('entries', []):
            lines.extend(_fmt_cite(e))
    lines.append('')
    lines.append(result.get('notice', NOTICE))
    return '\n'.join(lines) + '\n'


def cli(tokens: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog='loclib ref', description='Read-only reference-table lookup for one library')
    p.add_argument('lib')
    p.add_argument('--table', required=True)
    p.add_argument('--query', default='')
    p.add_argument('--data-dir', type=Path, default=None)
    p.add_argument('--json', action='store_true')
    args = p.parse_args(tokens)
    res = query_ref(args.lib, args.table, args.query, data_dir=args.data_dir)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_ref(res), end='')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(cli(sys.argv[1:]))
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(str(exc))
