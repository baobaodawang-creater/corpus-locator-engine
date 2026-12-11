"""Topic pages: registered derivative pages that line up what several sources say, plus their mechanical checks.

A topic page is a hand-written Markdown file outside every library root. Each
quoted entry points at an indexed chunk; `topic_lint` re-checks every quote
against the index verbatim. This module never edits a page.

Entry tags: 【書】 quote from a source chunk (B##), 【異】 relation between two quotes (Y##),
【議】 the page author's own remark, signed and dated (P##), 【驗】 pointer to a
verification record file (V##).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from datetime import date, datetime
from pathlib import Path

from . import core
from .engine import TOPIC_NOTICE, forms, sha256

ID = r'[BYPV][0-9]{2,}'
ENTRY = re.compile(rf'^- \[({ID})\]\s*【(書|異|議|驗)】\s*(.*)$')
REF = re.compile(rf'\[({ID})\]')
MODERN_HEAD = re.compile(r'^##\s+(?:今人说法|今人說法)(?:[（(][^）)]*[）)])?\s*$')
MODERN_REF = re.compile(r'\[[BYPV][0-9]+\]')
TAG = dict(B='書', Y='異', P='議', V='驗')
ENDS = '。！？；：」』.!?;:“”‘’'
LINT_VERSION = 4
NO_TOPICS = 'no topic pages for this library (0 pages)'
# A guide line that mentions a book title (《...》) or "the book says" must cite an entry number.
GUIDE_SOURCE_BASE = r'《|书上|書上'


def guide_source_re(lib):
    """Guide-section mentions that must carry an entry number. Libraries can add
    author or title names via ``guide_source_names`` in library.json."""
    names = [re.escape(n) for n in lib.manifest_data.get('guide_source_names', []) if isinstance(n, str) and n.strip()]
    return re.compile(GUIDE_SOURCE_BASE + (r'|\b(?:' + '|'.join(names) + r')\b' if names else ''), re.I)


def row_get(row, key, default=None):
    return row[key] if key in row.keys() else default


def unverified_stats(entries):
    book_entries = [e for e in entries.values() if e['tag'] == '書']
    total = len(book_entries)
    unverified = sum(1 for e in book_entries if len(e['fields']) > 3 and e['fields'][3] in ('未回图', '未回圖'))
    return unverified, total


class Unregistered(ValueError):
    """The line has no entry in topics.json."""


def compact(s):
    return ''.join(s.split())


def dated(s):
    match = re.fullmatch(r'(.+?)\s+(\d{4}-\d{2}-\d{2})', s.strip())
    if not match:
        return False
    try:
        date.fromisoformat(match[2])
        return True
    except ValueError:
        return False


def lint_version(lib):
    return LINT_VERSION


def folder(lib):
    registry = lib.data.parent / 'topics.json'
    if not registry.is_file():
        raise Unregistered(f'no topics.json registry: {registry}')
    mapping = json.loads(registry.read_text())
    if lib.slug not in mapping:
        raise Unregistered(f'no topic folder registered for: {lib.slug}')
    raw = Path(mapping[lib.slug]).expanduser()
    if not raw.is_absolute():
        raw = registry.parent / raw
    path = raw.resolve(strict=True)
    if not path.is_dir() or any(path.is_relative_to(core.lib_root_path(lib.registry, name)) for name in lib.registry['libs']):
        raise ValueError('The topic folder must lie outside every library root')
    return path


def page_path(base, name):
    if not name or name in ('.', '..') or '/' in name or '\\' in name or '\x00' in name:
        raise ValueError('无效页名')
    name = name if name.endswith('.md') else name + '.md'
    return core.check_path_in_root(base, name)


def parse_full(text, modern_book_mentions=None):
    lines = text.splitlines()
    entries, guide, errors, head, modern_notes = {}, [], [], [], []
    mode = 'head'
    active = None
    active_modern = None
    guides = sections = modern_sections = 0
    for line_no, line in enumerate(lines, 1):
        if re.match(r'^##\s+', line):
            active = None
            active_modern = None
            if re.match(r'^##\s+(?:导读|導讀)', line):
                mode = 'guide'
                guides += 1
                m = re.fullmatch(r'##\s+(?:导读|導讀)\s*【議】\s*(.+)', line.strip())
                if not m or not dated(m[1]):
                    errors.append(f'L{line_no} 导读缺【議】或作者日期')
            elif re.fullmatch(r'##\s+(条目|條目)\s*', line):
                mode = 'entries'
                sections += 1
            elif MODERN_HEAD.fullmatch(line):
                mode = 'modern'
                modern_sections += 1
                if sections == 0 or modern_sections > 1:
                    errors.append(f'L{line_no} 今人说法节须位于条目节之后且至多一节')
            else:
                mode = 'other'
                errors.append(f'L{line_no} 未识别的节')
            continue
        if mode == 'head':
            head.append(line)
        if mode == 'guide':
            guide.append((line_no, line))
        if mode == 'modern':
            if modern_book_mentions is not None:
                modern_book_mentions.extend((line_no, title) for title in re.findall(r'《([^《》]+)》', line))
            if re.search(r"【[書书]】", line):
                errors.append(f"L{line_no} 今人说法节内不得标作书证")
            if not line.strip():
                continue
            if active_modern is None and not modern_notes and line.lstrip().startswith('>') and not re.match(r'^(?: {2,}|\t)', line):
                if MODERN_REF.search(line):
                    errors.append(f'L{line_no} 今人说法节内条目不得编 B 号')
                continue
            if re.match(r'^-\s+\S', line):
                if MODERN_REF.search(line):
                    errors.append(f'L{line_no} 今人说法节内条目不得编 B 号')
                active_modern = dict(line=line_no, text=line[1:].strip(), raw=[line])
                modern_notes.append(active_modern)
                continue
            if active_modern and re.match(r'^(?: {2,}|\t)', line):
                if MODERN_REF.search(line):
                    errors.append(f'L{line_no} 今人说法节内条目不得编 B 号')
                active_modern['raw'].append(line)
                continue
            errors.append(f'L{line_no} 今人说法节内条目格式错误')
            active_modern = None
            continue
        if mode != 'entries' or not line.strip():
            continue
        m = ENTRY.fullmatch(line)
        if m:
            key, tag, fields = m.groups()
            if key in entries or TAG[key[0]] != tag:
                errors.append(f'L{line_no} 编号重复或与标记不符：{key}')
            active = dict(key=key, tag=tag, fields=[x.strip() for x in re.split(r'[｜|]', fields)],
                          body=[], gloss=None, collation=None, raw=[line], line=line_no)
            entries[key] = active
            continue
        if not active or not re.match(r'^(?: {2,}|\t)', line) or re.match(r'^\s*- \[', line):
            errors.append(f'L{line_no} 条目外或无标记文字')
            active = None
            continue
        body = line.lstrip()
        if active['tag'] == '書' and body.startswith(('白话：', '白話：')):
            if active['gloss'] is not None or not active['body'] or not body[3:].strip():
                errors.append(f'L{line_no} 白话为空或重复')
            active['gloss'] = body[3:].strip()
            active['raw'].append(line)
            continue
        if active['tag'] == '書' and body.startswith(('印页校记：', '印頁校記：', '印页校记:', '印頁校記:')):
            note_val = re.sub(r'^印[页頁]校[记記][：:]\s*', '', body).strip()
            if not note_val:
                errors.append(f'L{line_no} 印页校记为空')
            else:
                active['collation'] = (active['collation'] + '\n' + note_val) if active['collation'] else note_val
            active['raw'].append(line)
            continue
        if active['tag'] == '書':
            if not body.startswith('>'):
                errors.append(f'L{line_no} 引文行缺 >')
            body = body.removeprefix('>').lstrip()
        active['body'].append(body)
        active['raw'].append(line)
    if guides != 1 or sections != 1:
        errors.append('须有唯一导读节和条目节')
    if not entries:
        errors.append('条目为空')
    return entries, guide, errors, head, modern_notes


def parse(text):
    return parse_full(text)[:4]


def parse_modern_notes(text):
    return parse_full(text)[4]


def boundaries(body, quote, boundary=None):
    # Evaluate every match position, preserving original newlines while ignoring whitespace for matching.
    positions = [i for i, char in enumerate(body) if not char.isspace()]
    flat = compact(body)
    start = flat.find(quote)
    while start != -1:
        end = start + len(quote)
        before = body[positions[start - 1] + 1:positions[start]] if start else ''
        after = body[positions[end - 1] + 1:positions[end]] if end < len(flat) else ''
        left = not start or flat[start - 1] in ENDS or '\n' in before
        right = end == len(flat) or flat[end - 1] in ENDS or '\n' in after
        if left and right and (boundary is None or start < boundary < end):
            return True
        start = flat.find(quote, start + 1)
    return False


def source_hint(cid, lib):
    return next((sid for sid in sorted(lib.books, key=len, reverse=True)
                 if cid.startswith(sid + '_')), None)


def chunked_books(lib, conn):
    """Sources that actually have chunks, in manifest order. verify_only never counts."""
    counts = {r[0]: r[1] for r in conn.execute('SELECT source_id, COUNT(*) FROM chunks GROUP BY source_id')}
    return [b for b in lib.sources if counts.get(b['source_id']) and
            'verify_only' not in ((b.get('format') or '').lower(), b.get('role'))]


def coverage(lib, text, books):
    """Read-only count of chunked sources cited by at least one 【書】 entry."""
    cited = set()
    for entry in parse(text)[0].values():
        if entry['tag'] == '書' and entry['fields'] and '仅定位' not in entry['fields']:
            cited.update(source_hint(cid.strip(), lib) for cid in entry['fields'][0].split('+'))
    uncited = [dict(source_id=b['source_id'], title=b.get('title', b['source_id']))
               for b in books if b['source_id'] not in cited]
    return dict(cited=len(books) - len(uncited), total=len(books), uncited=uncited)


def coverage_label(cov):
    label = f"覆盖 {cov['cited']}/{cov['total']} 本书"
    if cov['uncited']:
        label += '；未引：' + '、'.join(b['title'] for b in cov['uncited'])
    return label


def page_label(s, prefix, actual):
    m = re.fullmatch(prefix + r'\s+(\d+|无|無|—|-|None|null)', s)
    return bool(m and (int(m[1]) if m[1].isdigit() else None) == actual)


def parse_collation(collation):
    """Extract declared (ocr_text, image_text) pairs and crop image paths from 印页校记."""
    if not collation:
        return [], []
    pairs = []
    seen = set()

    def _add(ocr_s, img_s):
        ocr_s, img_s = ocr_s.strip(), img_s.strip()
        if ocr_s and img_s and ocr_s != img_s and (ocr_s, img_s) not in seen:
            seen.add((ocr_s, img_s))
            pairs.append((ocr_s, img_s))

    for seg in re.findall(r'校字[：:]\s*([^；;。，,）)\n]+)', collation):
        for tok in re.split(r'[、,，]', seg):
            m = re.fullmatch(r'\s*(.+?)\s*(?:→|->)\s*(.+?)\s*', tok)
            if m:
                _add(m[1], m[2])
    for m in re.finditer(r'原[图圖]作「([^」]+)」[，,、\s]*(?:[库庫][内內]?)?(?:OCR|底本|原[录錄])?[误誤]?作「([^」]+)」', collation, re.I):
        _add(m[2], m[1])
    for m in re.finditer(r'(?:[库庫][内內]?)?(?:OCR|底本|原[录錄])?[误誤]?作「([^」]+)」[，,、\s]*原[图圖]作「([^」]+)」', collation, re.I):
        _add(m[1], m[2])

    crops = []
    for m in re.finditer(r'裁[图圖](?:路[径徑])?[：:]\s*([^\s，,；;）)。]+)', collation):
        raw_p = m[1].strip('`"\' ')
        if raw_p and raw_p not in crops:
            crops.append(raw_p)
    return pairs, crops


def _resolve_crop(raw_path, base=None):
    p = Path(raw_path).expanduser()
    if p.is_absolute():
        return p
    return (base / p).resolve() if base is not None else p.resolve()


def collated_match(flat, quote, pairs, boundary=None):
    """Find verbatim match in flat allowing ONLY explicitly declared (ocr, img) substitutions."""
    img_to_alts = {}
    for ocr_s, img_s in pairs:
        img_to_alts.setdefault(img_s, [img_s])
        if ocr_s not in img_to_alts[img_s]:
            img_to_alts[img_s].append(ocr_s)
    keys = sorted(img_to_alts, key=len, reverse=True)
    splitter = re.compile('(' + '|'.join(re.escape(k) for k in keys) + ')')
    parts = []
    for seg in splitter.split(quote):
        if not seg:
            continue
        if seg in img_to_alts:
            parts.append('(?:' + '|'.join(re.escape(a) for a in img_to_alts[seg]) + ')')
        else:
            parts.append(re.escape(seg))
    pat = re.compile(''.join(parts))
    for m in pat.finditer(flat):
        if boundary is None or (m.start() < boundary < m.end()):
            return m.group(0)
    return None


def check_book(lib, conn, fields, quote, entries, errors, warnings, gloss=None, raw=None, collation=None, base=None):
    if len(fields) != 5:
        errors.append('【書】需要片段、PDF、印页、核验状态、适用范围')
        return False
    loc, pdf, printed, state, scope = fields
    if state not in ('未回图', '未回圖', '仅定位') and not (
            state.startswith(('已回图 ', '已回圖 ')) and dated(state[4:])):
        errors.append('核验状态格式错误')
    inferred = re.search(r'\s*[（(](?:推断|推斷)\s*(?:\[([A-Z]\d+)\])?\s*[)）]\s*$', scope)
    if inferred:
        if entries.get(inferred[1], {}).get('tag') != '議':
            errors.append('推断的适用范围缺有效【議】编号')
        scope = scope[:inferred.start()]
    if not re.fullmatch(r'(?:适用|適用)[：:]\s*(?:通用|限定[：:]\s*\S.*)', scope):
        errors.append('适用范围格式错误')
    ids = [x.strip() for x in loc.split('+')]
    if not 1 <= len(ids) <= 2:
        errors.append('只支持相邻两个片段')
        return False
    rows = [conn.execute('SELECT * FROM chunks WHERE chunk_id=?', (cid,)).fetchone() for cid in ids]
    if any(r is None for r in rows):
        errors.append('片段不存在')
        sid = source_hint(ids[0], lib)
        if sid:
            previous = None
            for row in conn.execute('SELECT chunk_id,text FROM chunks WHERE source_id=? ORDER BY chunk_id', (sid,)):
                current = compact(row['text'])
                if quote in current:
                    warnings.append(f"需重指：{row['chunk_id']}")
                elif previous and quote not in previous[1] and quote in previous[1] + current:
                    warnings.append(f"需重指：{previous[0]}+{row['chunk_id']}")
                previous = (row['chunk_id'], current)
        return False
    if state == '仅定位':
        if len(rows) != 1 or quote or gloss:
            errors.append('仅定位条目只收单一片段与页码，不得有引文或译文')
        if not page_label(pdf, 'PDF', row_get(rows[0], 'page_pdf')) or not page_label(printed, '印', row_get(rows[0], 'page_print')):
            errors.append('仅定位页码与所指片段不符')
        return False
    is_forbidden = any(row_get(r, 'quote_policy') in ('forbidden', 'paraphrase_only') for r in rows)
    # library.json "topics_strict_quote_policy": true turns quoting a forbidden /
    # paraphrase-only source into an error (use a 仅定位 locator-only entry instead).
    strict = bool(lib.manifest_data.get('topics_strict_quote_policy', False))
    if strict and is_forbidden:
        errors.append('本线禁引或仅转述来源请使用仅定位')
    forbidden_unverified = False
    if state in ('未回图', '未回圖') and is_forbidden and not strict:
        forbidden_unverified = True
        warnings.append('禁引源且未回图，引用前须回原图核验')
    if any(row_get(r, 'role') == 'modern_illustration' for r in rows):
        warnings.append('来源为现代白话图解（modern_illustration），非原典正文')
    if len(quote) < 6:
        errors.append('引文过短')
        return forbidden_unverified
    if len(rows) == 2:
        first, last = rows
        next_row = conn.execute('SELECT chunk_id FROM chunks WHERE source_id=? AND chunk_id>? ORDER BY chunk_id LIMIT 1',
                                (first['source_id'], ids[0])).fetchone()
        if not next_row or next_row[0] != ids[1]:
            errors.append('跨片段必须同源、按正序相邻')
    if not page_label(pdf, 'PDF', row_get(rows[0], 'page_pdf')):
        errors.append('PDF 页不符')
    entry_text = '\n'.join(raw or [])
    has_print_note = bool(collation) or ('印页校记' in entry_text) or ('印頁校記' in entry_text)
    if not re.fullmatch(r'印\s+(?:\d+|无|無|—|-|None|null)', printed):
        if not (has_print_note and re.match(r'^印\s+\S', printed)):
            errors.append('印页格式错误')
    else:
        actual_print = row_get(rows[0], 'page_print')
        if actual_print is not None and not has_print_note and not page_label(printed, '印', actual_print):
            errors.append('印页与所指片段不符')
    body = '\n'.join(row['text'] for row in rows)
    flat = compact(body)
    boundary = len(compact(rows[0]['text'])) if len(rows) == 2 else None
    pairs, crops = parse_collation(collation)
    missing_crops = [c for c in crops if not _resolve_crop(c, base).is_file()]
    valid_crops = [c for c in crops if _resolve_crop(c, base).is_file()]
    if quote in flat:
        if missing_crops:
            warnings.append('印页校记裁图不存在：' + '、'.join(missing_crops))
        if boundary is not None:
            if flat.find(quote, max(0, boundary-len(quote)+1), boundary+len(quote)-1) < 0:
                errors.append('引文未跨过所标两个片段的交界')
        if not boundaries(body, quote, boundary):
            warnings.append('可能截了半句')
    elif pairs:
        if missing_crops:
            errors.append('印页校记裁图不存在：' + '、'.join(missing_crops))
        if not valid_crops:
            errors.append('印页校记校字缺有效裁图路径')
            errors.append('引文与片段正文不符')
        else:
            matched = collated_match(flat, quote, pairs, boundary)
            if matched is None:
                if boundary is not None and collated_match(flat, quote, pairs, None) is not None:
                    errors.append('引文未跨过所标两个片段的交界')
                else:
                    errors.append('引文与片段正文不符')
            elif not boundaries(body, matched, boundary):
                warnings.append('可能截了半句')
    else:
        if missing_crops:
            warnings.append('印页校记裁图不存在：' + '、'.join(missing_crops))
        if boundary is not None:
            if flat.find(quote, max(0, boundary-len(quote)+1), boundary+len(quote)-1) < 0:
                errors.append('引文未跨过所标两个片段的交界')
        errors.append('引文与片段正文不符')
    return forbidden_unverified


def ref_path(value, base):
    path = Path(value).expanduser()
    return (base / path).resolve() if not path.is_absolute() else path.resolve()


def inspect_page(lib, path, text, conn):
    mentions = []
    entries, guide, errors, header, modern_notes = parse_full(text, mentions)
    titles = [compact(src.get('title') or src['source_id']) for src in lib.sources]
    warnings = [f'L{line} 今人说法所列《{title}》不在本库来源清单'
                for line, title in mentions if not any(compact(title) in registered for registered in titles)]
    lines = [(i, h) for i, h in enumerate(header, 1) if h.strip()]
    title = next((i for i, h in lines if re.fullmatch(r'#[ \t]+\S.*', h)), None)
    if not lines or title != lines[0][0]:
        errors.append('缺页标题')
    meta = None
    for i, h in lines:
        if i == title:
            continue
        m = re.fullmatch(r'>\s*[库庫][：:]\s*' + re.escape(lib.slug) +
                         r'\s*[｜|]\s*建[：:]\s*([^｜|]+)', h)
        if meta is None and m and dated(m[1]):
            meta = i
        else:
            errors.append(f'L{i} 页头含无标记文字')
    if meta is None:
        errors.append('页头库名或建页作者日期错误')
    guide_re = guide_source_re(lib)
    for n, line in guide:
        refs = REF.findall(line)
        if any(r not in entries for r in refs):
            errors.append(f'L{n} 导读指向不存在的编号')
        if guide_re.search(line) and not refs:
            errors.append(f'L{n} 书说缺条目编号')
    forbidden_unverified_count = 0
    for key, entry in entries.items():
        err, warn = [], []
        fields = entry['fields']
        quote = compact(''.join(entry['body']))
        match entry['tag']:
            case '書':
                if check_book(lib, conn, fields, quote, entries, err, warn,
                              entry['gloss'], entry['raw'], entry.get('collation'), path.parent):
                    forbidden_unverified_count += 1
            case '異':
                if len(fields) != 4:
                    err.append('【異】需要两个编号、关系、作者日期、状态')
                else:
                    ids = [s.strip() for s in fields[0].split('×')]
                    if len(set(ids)) != 2 or len(ids) != 2 or any(entries.get(i, {}).get('tag') != '書' for i in ids):
                        err.append('【異】需指向两条不同的【書】')
                    if fields[1] not in ('印证', '印證', '补充', '補充', '相反'):
                        err.append('【異】关系无效')
                    if not dated(fields[2]) or not (fields[3] == '未裁' or
                                                     (fields[3].startswith('已裁 ') and dated(fields[3][3:]))):
                        err.append('【異】作者日期或状态无效')
            case '議':
                if len(fields) != 1 or not dated(fields[0]):
                    err.append('【議】缺作者日期')
            case '驗':
                if len(fields) != 2 or not fields[1] or not ref_path(fields[0], path.parent).is_file():
                    err.append('【驗】缺记录文件或说明')
        errors.extend(f'{key} {msg}' for msg in err)
        warnings.extend(f'{key} {msg}' for msg in warn)
    unverified_count, total = unverified_stats(entries)
    return dict(passed=not errors, error_count=len(errors), warning_count=len(warnings),
                unverified_count=unverified_count, total=total,
                modern_notes_count=len(modern_notes),
                forbidden_unverified_count=forbidden_unverified_count,
                errors=errors, warnings=warnings)


def cache(base):
    path = core.check_path_in_root(base, '_lint.json')
    return json.loads(path.read_text()) if path.exists() else {}


def pages(base, name=None):
    if name is not None:
        return [page_path(base, name)]
    return [page_path(base, p.name) for p in sorted(base.glob('*.md')) if p.is_file()]


def topic_lint(lib, page=None):
    base = folder(lib)
    # Lock the existing directory, so two single-page updates cannot lose each other's results.
    fd = os.open(base, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        # Keep the previous timestamp when nothing about a page's verdict changed.
        stable_time = True
        saved = cache(base) if page is not None or stable_time else {}
        previous = saved.copy() if page is not None else {}
        updated, covered = {}, {}
        fingerprint = sha256(lib.db)
        with lib.connect() as conn:
            conn.execute('BEGIN')
            books = chunked_books(lib, conn)
            for path in pages(base, page):
                raw = path.read_bytes()
                text = raw.decode('utf-8')
                item = inspect_page(lib, path, text, conn)
                item.update(lint_version=lint_version(lib), time=datetime.now().astimezone().isoformat(), sqlite_sha256=fingerprint,
                            page_sha256=hashlib.sha256(raw).hexdigest())
                prior = saved.get(path.name, {})
                if stable_time and prior.get('time') and dict(item, time=prior['time']) == prior:
                    item['time'] = prior['time']
                updated[path.name] = item
                covered[path.name] = coverage(lib, text, books)
        if fingerprint != sha256(lib.db):
            raise RuntimeError('检查期间底库发生变化，请重试')
        previous.update(updated)
        core.write_json_atomic(core.check_path_in_root(base, '_lint.json'), previous)
        # Coverage is informational: returned to the caller, never part of the saved verdict.
        report = {name: dict(item, coverage=covered[name]) for name, item in updated.items()}
        return dict(notice=TOPIC_NOTICE, passed=all(r['passed'] for r in updated.values()), pages=report)
    finally:
        os.close(fd)


def topic_output(lib, action, page=None, entry=None, term=None):
    try:
        base = folder(lib)
    except Unregistered:
        if action in ('list', 'search'):
            return NO_TOPICS
        raise
    queries = forms(term or '', True) if action == 'search' else []
    last = cache(base)
    lines = [TOPIC_NOTICE]
    dbhash = sha256(lib.db) if last else None
    books = None
    if action in ('list', 'read'):
        with lib.connect() as conn:
            books = chunked_books(lib, conn)
    for path in pages(base, page):
        raw = path.read_bytes()
        text = raw.decode('utf-8')
        if action == 'search' and not any(q in text or q in path.stem for q in queries):
            continue
        item = last.get(path.name)
        fresh = (item and item.get('lint_version') == lint_version(lib) and
                 item.get('page_sha256') == hashlib.sha256(raw).hexdigest() and item.get('sqlite_sha256') == dbhash)
        valid = fresh and item['passed']
        label = '未过检查'
        if item:
            label += f"（上次{'通过' if item['passed'] else '不合格'}；{item['error_count']} 错 / {item['warning_count']} 警告，{item['time']}）"
            if valid:
                label = label.replace('未过检查', '已过检查', 1)
            elif not fresh:
                label += ' 需重检'
        if books is not None:
            parsed_entries, _, _, _, modern_notes = parse_full(text)
            unv, tot = unverified_stats(parsed_entries)
            label += f'  未回图 {unv}／{tot} 条  今人说法 {len(modern_notes)} 条  ' + coverage_label(coverage(lib, text, books))
        if action == 'read':
            lines[0] += ' ' + label
            if entry:
                blocks, *_ = parse(text)
                if entry not in blocks:
                    raise ValueError(f'找不到条目 {entry}')
                text = '\n'.join(blocks[entry]['raw'])
            lines.append(text)
        else:
            lines.append(f'{path.name}  {label}')
            if action == 'search':
                lines.extend(f'  L{i} {line}' for i, line in enumerate(text.splitlines(), 1) if any(q in line for q in queries))
    return '\n'.join(lines)

