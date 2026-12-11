"""Construct a locator-only, ordered outline from manifest sections or front-matter OCR."""
from collections import defaultdict
from functools import lru_cache
import hashlib
import json
import re
import unicodedata

from . import core
from .engine import converter, sha256

DOTTED = re.compile(r'^(.{1,120}?)\s*[.．…·]{2,}\s*(\d{1,4})\s*$')
VOLUME = r'[卷巻编編部集篇][上中下首末一二三四五六七八九十百零〇\d]+'
UNIT = re.compile(rf'(?:.{{0,12}}{VOLUME}|第[一二三四五六七八九十百\d]+[部编編章节節法])')
PREFIX = re.compile(r'^(?:[☑☐⊙○♡①-⑳§]+\s*|\d+[.．、]\s*)+')


@lru_cache(maxsize=1024)
def norm(text):
    return converter('t2s').convert(''.join(unicodedata.normalize('NFKC', text).split()))


def node(title, level, printed, origin, cid, pdf=None):
    return dict(title=title, level=level, pdf_start=pdf, pdf_end=None, print_start=printed,
                origin=origin, source_chunk=cid, check='未对上')


def table_entries(text):
    # Only pair two unambiguous equal-length rows, one titles and the next all page numbers.
    rows = [[c.strip() for c in r.split('<fcel>')[1:]] for r in text.split('<nl>')]
    for titles, numbers in zip(rows, rows[1:]):
        if (titles and len(titles) == len(numbers) and all(s.isdecimal() for s in numbers)
                and all(re.search(r'[\u3400-\u9fff]', t) for t in titles)):
            pairs = [(t,int(n)) for t,n in zip(titles,numbers)]
            if pairs[0][1] > pairs[-1][1]:
                pairs.reverse()
            yield from pairs


def outline_level(title):
    if re.search(VOLUME,title):
        return 1
    if re.match(r'^第.+?[章节節法]',title):
        return 2
    return 3


def ocr_nodes(rows, source, root):
    pages, print_map = defaultdict(list), defaultdict(set)
    for row in rows:
        if row['page_pdf'] is not None:
            pages[row['page_pdf']].append(row)
            if row['page_print'] is not None:
                print_map[row['page_print']].add(row['page_pdf'])
    started = False
    toc_pages = set()
    nodes = []
    for page, parts in sorted(pages.items()):
        if not started and page > min(80, max(pages) // 3 + 1):
            break
        text = '\n'.join(r['text'] for r in parts)
        has_label = bool(re.search(r'(?m)^[^\n]{0,10}目\s*[录錄]\s*$', text))
        dotted = [DOTTED.fullmatch(line.strip()) for line in text.splitlines()]
        strong = sum(m is not None for m in dotted) >= 3
        if not started and not (has_label or strong):
            continue
        if not (has_label or strong or (started and any(dotted))):
            break
        started = True
        toc_pages.add(page)
        for row in parts:
            for line in row['text'].splitlines():
                line = line.strip()
                m = DOTTED.fullmatch(line)
                if m:
                    title = PREFIX.sub('',m[1]).strip()
                    if title:
                        nodes.append(node(title,outline_level(title),int(m[2]),'目录页OCR',row['chunk_id']))
                elif len(line) <= 60 and UNIT.match(line) and not re.search(r'[。！？<>]',line):
                    nodes.append(node(line,outline_level(line),None,'目录页OCR',row['chunk_id']))
        for title, printed in table_entries(text):
            nodes.append(node(title,outline_level(title),printed,'目录页OCR',parts[0]['chunk_id']))

    rule = source.get('page_rule') or {}
    csv_map = core.load_csv_page_map(root,rule['path']) if rule.get('type') == 'csv' else None
    index = {p: norm('\n'.join(r['text'] for r in parts)) for p,parts in pages.items() if p not in toc_pages}
    for n in nodes:
        printed = n['print_start']
        if printed is None:
            continue
        declared = core.compute_pdf_page_from_print(printed, rule, csv_map)
        candidates = {declared} if declared is not None else print_map[printed] - toc_pages
        candidates = {p for p in candidates if p in index}
        title = norm(n['title'])
        hits = {p for c in candidates for p in (c-1,c,c+1) if title and title in index.get(p,'')}
        exact = hits & candidates
        if len(exact) == 1 or len(hits) == 1:
            match = next(iter(exact if len(exact)==1 else hits))
            n.update(pdf_start=match, check='对上')
        elif len(candidates) == 1:
            n['pdf_start'] = next(iter(candidates))
    return nodes


def section_nodes(rows):
    nodes = []
    previous = []
    for row in rows:
        raw_sec = re.sub(r'\s*\[L\d+-L\d+\]\s*$', '', row['section'] or '')
        parts = [re.sub(r'^#+\s*','',p).strip() for p in raw_sec.split(' > ')]
        for level,title in enumerate(parts,1):
            if not title or parts[:level] == previous[:level]:
                continue
            # Skip the shared book-title wrapper and synthetic filenames.
            if level==1 and (not re.search(r'[卷巻]|彙考|汇考',title)):
                continue
            if title.endswith(('.md','.txt','.htm','.html','.xhtml')) or re.fullmatch(r'p\d+(?:\s.*)?',title):
                continue
            nodes.append(node(title,level,row['page_print'],'卷名行',row['chunk_id'],row['page_pdf']))
        previous = parts
    return nodes


def build_one(lib, source, conn, fingerprint):
    sid = source['source_id']
    rows = conn.execute('SELECT chunk_id,text,section,page_pdf,page_print FROM chunks WHERE source_id=? ORDER BY chunk_id',
                        (sid,)).fetchall()
    # A reviewed locator table can cover book-specific pagination and bilingual spreads.
    # Bind it to this source's actual chunks, so unrelated library rebuilds remain safe.
    locator = core.check_path_in_root(lib.data, f'toc_sources/{sid}.json')
    if locator.is_file():
        edition = json.loads(locator.read_text(encoding='utf-8'))
        digest = hashlib.sha256()
        for row in rows:
            digest.update(json.dumps(list(row), ensure_ascii=False, separators=(',', ':')).encode() + b'\n')
        if edition['source_id'] != sid or digest.hexdigest() != edition['fingerprint']:
            raise ValueError(f'{sid} 目录依据与本版片段不一致，须重核章页')
        nodes = edition['nodes']
        chunk_ids = {row['chunk_id'] for row in rows}
        if not nodes or any(n['source_chunk'] not in chunk_ids for n in nodes):
            raise ValueError(f'{sid} 目录缺同源片段')
        status = edition['toc_status']
        matched = sum(n['check'] == '对上' for n in nodes)
        if status not in ('full', 'section_only') or (status == 'full' and matched != len(nodes)):
            raise ValueError(f'{sid} 目录状态与节点不一致')
        return dict(source_id=sid, title=source.get('title',sid), toc_status=status,
                    matched=matched, total=len(nodes), ratio=matched/len(nodes) if status=='full' else None,
                    sqlite_sha256=fingerprint, scope_note=edition['scope_note'], nodes=nodes)
    max_page = max((r['page_pdf'] or 0 for r in rows),default=0)
    target = source.get('must_verify_with') or source.get('path', '')
    target = lib.books.get(target, {}).get('path', target)
    if (rows and not max_page and source.get('format') in ('md','txt','html','htm','epub') and
            not str(target).lower().endswith('.pdf') and not str(source.get('path','')).lower().endswith('.pdf')):
        nodes = section_nodes(rows)
        for n in nodes:
            n['check'] = '仅章节定位'
        return dict(source_id=sid, title=source.get('title',sid), toc_status='section_only',
                    matched=None, total=len(nodes), ratio=None, sqlite_sha256=fingerprint, nodes=nodes)
    if source.get('format') == 'md':
        nodes = section_nodes(rows)
        text_pages = defaultdict(str)
        for row in rows:
            if row['page_pdf']:
                text_pages[row['page_pdf']] += '\n'+row['text']
        norm_pages = {p:norm(t) for p,t in text_pages.items()}
        for n in nodes:
            p = n['pdf_start']
            if p and any(norm(n['title']) in norm_pages.get(k,'') for k in (p-1,p,p+1)):
                n['check'] = '对上'
    else:
        nodes = ocr_nodes(rows,source,lib.root)
    for i,n in enumerate(nodes):
        if n['pdf_start'] is None or n['check'] != '对上':
            continue
        following = next((x for x in nodes[i+1:] if x['level'] <= n['level']),None)
        if following is None:
            n['pdf_end'] = max_page or None
        elif following['check'] == '对上' and following['pdf_start'] >= n['pdf_start']:
            n['pdf_end'] = max(n['pdf_start'], following['pdf_start']-1)
    matched = sum(n['check']=='对上' for n in nodes)
    ratio = matched/len(nodes) if nodes else None
    status = 'none' if not nodes else 'full' if ratio >= 0.90 else 'partial'
    return dict(source_id=sid, title=source.get('title',sid), toc_status=status, matched=matched,
                total=len(nodes), ratio=ratio, sqlite_sha256=fingerprint, nodes=nodes)


def build_toc(lib, source=None, *, check=False):
    with core.dir_lock(lib.data):
        books = [lib.source(source)] if source else lib.sources
        fingerprint = sha256(lib.db)
        with lib.connect() as conn:
            conn.execute('BEGIN')
            results = [build_one(lib,b,conn,fingerprint) for b in books]
        if fingerprint != sha256(lib.db):
            raise RuntimeError('建目录期间底库已更换，请重试')
        mismatched = []
        for result in results:
            path = core.check_path_in_root(lib.data,f"toc/{result['source_id']}.json")
            if check:
                if not path.is_file() or json.loads(path.read_text(encoding='utf-8')) != result:
                    mismatched.append(result['source_id'])
            else:
                core.write_json_atomic(path,result)
        if check:
            return dict(passed=not mismatched, sources=len(results), mismatched=mismatched,
                        empty=[r['source_id'] for r in results if not r['nodes']])
        return [{k:v for k,v in book.items() if k!='nodes'} for book in results]

