"""locatorlib engine: grouped search, variants, glossary, outline, topics, vectors and the `loclib` CLI.

Every lookup reuses exactly one registered library from ``core``. There is no
cross-library command.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from math import prod
import os
import re
import sqlite3
import sys
from contextlib import closing
from functools import lru_cache
from itertools import product
from pathlib import Path

from . import core

NOTICE = 'locator_only: verify against the original page before quoting'
CHUNK_NOTICE = 'Full indexed text of one chunk (search copy / transcription); verify against the original before quoting'
NO_HITS = 'no hits (this does not prove the source is silent)'
TOPIC_NOTICE = 'Derivative page, not a source. Quote only what the 【書】 entries point to in the original.'
GLOSS_COLUMNS = ['concept_id', '词形', 'source_id', '片段号', '标记', '备注']
GLOSS_EMPTY = 'empty table (0 rows)'
EXPAND_EMPTY = 'Glossary is empty; no expansion this time.'


def data_root(registry=None):
    """Directory for derived data (glossary, outlines, vectors, topic registry).

    ``LOCLIB_DATA`` wins; otherwise ``derived/`` next to the registry file.
    It must lie outside every library root (checked in ``Library``).
    """
    env = os.environ.get('LOCLIB_DATA')
    if env:
        return Path(env).expanduser().resolve()
    registry = registry if registry is not None else core.load_registry()
    return (Path(registry['_registry_dir']) / 'derived').resolve()


def sha256(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def dump(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2)


class Library:
    def __init__(self, slug):
        self.registry = core.load_registry()
        self.root = core.resolve_lib_root(slug, self.registry)
        self.slug = slug
        self.manifest = core.check_path_in_root(self.root, core.manifest_path_for(self.root))
        self.db = core.check_path_in_root(self.root, core.db_path_for(self.root, slug))
        self.version = self.current_version()
        self.manifest_data = core.load_manifest(self.root)
        self.sources = self.manifest_data['sources']
        self.books = {s['source_id']: s for s in self.sources}
        self.data = core.check_path_in_root(data_root(self.registry), slug)
        if any(self.data.resolve().is_relative_to(core.lib_root_path(self.registry, name))
               for name in self.registry['libs']):
            raise ValueError('The derived-data directory must lie outside every library root')

    def current_version(self):
        files = [p.stat() if p.exists() else None for p in (self.manifest, self.db)]
        return tuple((s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns) if s else None for s in files)

    def require_current(self):
        if self.version != self.current_version():
            raise RuntimeError('检索期间库已更换，请重试')

    def connect(self):
        conn = sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        return closing(conn)

    def source(self, sid):
        if sid not in self.books:
            raise ValueError(f'未知 source_id：{sid}')
        return self.books[sid]

    @property
    def zh_query_translation(self):
        flag = self.manifest_data.get('zh_query_translation', False)
        if not isinstance(flag, bool):
            raise ValueError('library.json 的 zh_query_translation 必须为布尔值')
        return flag


@lru_cache
def converter(mode):
    from opencc import OpenCC
    return OpenCC(mode)


# Supplement the one spelling OpenCC chooses per conversion. Preserve input order.
VARIANT_GROUPS = ('冲沖衝', '为為爲', '产產産', '众眾衆', '历歷曆',
                  '并並併', '着著', '于於', '里裏裡', '后後', '发發髮',
                  '干幹乾', '复復複', '遥遙',
                  '卽即', '洩泄', '廻迴回', '眞真', '證証证')
VARIANTS = {char: group for group in VARIANT_GROUPS for char in group}
FORM_LIMIT = 64


@lru_cache(maxsize=8192)
def char_forms(char):
    seeds = (char, converter('s2t').convert(char), converter('t2s').convert(char))
    return tuple(dict.fromkeys((*seeds, *(c for seed in seeds for c in VARIANTS.get(seed, '')))))


def _spellings(term, variant):
    term = term.strip()
    if not term:
        raise ValueError('查询词不能为空')
    if not variant:
        return [term], 1
    choices = [char_forms(c) for c in term]
    spellings = dict.fromkeys((term, converter('s2t').convert(term), converter('t2s').convert(term)))
    total = prod(map(len, choices)) + sum(
        len(word) != len(choices) or any(c not in options for c, options in zip(word, choices))
        for word in spellings
    )
    for chars in product(*choices):
        if len(spellings) == FORM_LIMIT:
            break
        spellings[''.join(chars)] = None
    return list(spellings), total


def forms(term, variant):
    return _spellings(term, variant)[0]


def glossary_rows(lib):
    path = lib.data / 'glossary.tsv'
    if not path.is_file():
        return []
    with path.open(encoding='utf-8-sig', newline='') as stream:
        rows = csv.DictReader(stream, delimiter='\t')
        if rows.fieldnames != GLOSS_COLUMNS:
            raise ValueError(f'词表列不符：{path}')
        return list(rows)


def query_forms(lib, term, variant, expand, *, warnings=None):
    def spellings(word):
        expanded, total = _spellings(word, variant)
        if warnings is not None and total > FORM_LIMIT:
            warnings.append(f'「{word}」组合 {total} 种，只查了前 {FORM_LIMIT} 种，可能漏，请拆短再查')
        return expanded

    queries = spellings(term)
    if expand:
        rows = glossary_rows(lib)
        folded = {query.casefold() for query in queries}
        concepts = {row['concept_id'] for row in rows
                    if any(word.casefold() in folded for word in forms(row['词形'], variant))}
        for row in rows:
            if row['concept_id'] in concepts:
                queries.extend(spellings(row['词形']))
    return list(dict.fromkeys(queries))


def ranked_hits(lib, queries, source=None, literal=False, show_sensitive=False):
    if source:
        lib.source(source)
    merged = {}
    for word in queries:
        result = core.search_library(lib.slug, lib.registry, word, source_filter=source, limit=sys.maxsize,
                                       literal=literal, show_sensitive=show_sensitive)
        for hit in result['hits']:
            cid = hit['chunk_id']
            if cid not in merged or hit['rank'] < merged[cid]['rank']:
                merged[cid] = hit
    return sorted(merged.values(), key=lambda h: (h['rank'], h['chunk_id']))


def gsearch(lib, query, per_source=3, source=None, expand=True, no_variant=False, literal=False, show_sensitive=False):
    if per_source < 0:
        raise ValueError('per-source 必须 ≥ 0')
    warnings = []
    queries = query_forms(lib, query, not (no_variant or literal), expand and not literal, warnings=warnings)
    empty = expand and not glossary_rows(lib)
    hits = ranked_hits(lib, queries, source, literal=literal, show_sensitive=show_sensitive)
    lib.require_current()
    groups = {}
    for book in lib.sources:
        sid = book['source_id']
        if source and sid != source:
            continue
        groups[sid] = dict(source_id=sid, title=book.get('title', sid),
                           note=book.get('source_note') or book.get('notes') or '',
                           count=0, hits=[])
    mask_query = not show_sensitive and core.is_sensitive_hit(query, "", core.get_lib_sensitive_patterns(lib.root))
    for hit in hits:
        if mask_query:
            hit["sensitive_redacted"] = True
            hit["snippet"] = core.SENSITIVE_REDACTED_SNIPPET
        group = groups[hit['source_id']]
        group['count'] += 1
        if len(group['hits']) < per_source:
            group['hits'].append(hit)
    for group in groups.values():
        if not group['count']:
            group['message'] = NO_HITS
    result = dict(lib=lib.slug, queries=queries, groups=list(groups.values()), notice=NOTICE)
    if warnings:
        result['warnings'] = list(dict.fromkeys(warnings))
    if any(c.isspace() for c in query.strip()):
        result['hint'] = 'A query with spaces is searched as one phrase; search separate words separately'
    if empty:
        result['expand_notice'] = EXPAND_EMPTY
    return result


def format_groups(result):
    lines = [*result.get('warnings', []), 'queries: ' + ', '.join(result['queries'])]
    if 'hint' in result:
        lines.append(result['hint'])
    for g in result['groups']:
        note = f"（{g['note']}）" if g['note'] else ''
        lines.append(f"{g['title']}{note} [{g['source_id']}]   " +
                     (f"hits {g['count']}" if g['count'] else NO_HITS))
        for h in g['hits']:
            pdf = h['page_pdf'] if h['page_pdf'] is not None else '-'
            printed = h['page_print'] if h['page_print'] is not None else '-'
            prefix = '【非原件】' if h.get('non_original') else ''
            lines.append(f"  {prefix}{h['chunk_id']} | PDF {pdf} | p.{printed} | {h['kind']} | {h['snippet']}")
    lines.append(NOTICE)
    if 'expand_notice' in result:
        lines.append(result['expand_notice'])
    return '\n'.join(lines)


def _glossary_substring_terms(lib, query):
    """Extract cross-lingual / variant terms from glossary.tsv whose form appears in a sentence query."""
    gloss_path = core.check_path_in_root(lib.data, 'glossary.tsv')
    if not gloss_path.is_file():
        return []
    q_low = query.casefold()
    rows = glossary_rows(lib)
    matched_concepts = set()
    for row in rows:
        form = (row.get('词形') or '').strip()
        if len(form) < 2:
            continue
        # Avoid matching tiny 2-letter ASCII tokens inside unrelated words
        if form.isascii() and len(form) < 3:
            continue
        if form.casefold() in q_low:
            matched_concepts.add(row['concept_id'])
    if not matched_concepts:
        return []
    terms = []
    for row in rows:
        if row['concept_id'] in matched_concepts:
            form = (row.get('词形') or '').strip()
            if form and form.casefold() not in q_low:
                terms.append(form)
    return list(dict.fromkeys(terms))


def bilingual_passages(lib, query, allowed_ids, limit):
    """Use independent lexical concepts to rank English passages in a registered library."""
    path = core.check_path_in_root(lib.data, 'query_terms.tsv')
    if not path.is_file():
        return []
    concepts = []
    if re.search(r'[\u3400-\u9fff]', query):
        with path.open(encoding='utf-8') as stream:
            for row in csv.DictReader(stream, delimiter='\t'):
                if any(word in query for word in row['中文词形'].split('|')):
                    concepts.append(tuple(row['英文检索词'].casefold().split('|')))
        # Let a translated book title match the title of its source as well as its text.
        terms = glossary_rows(lib)
        matched = {r['concept_id'] for r in terms if len(r['词形']) >= 2 and r['词形'] in query}
        for key in sorted(matched):
            forms = tuple(dict.fromkeys(r['词形'].casefold() for r in terms
                                        if r['concept_id'] == key and r['词形'].isascii() and len(r['词形']) >= 3))
            if forms and not any(set(forms) & set(c) for c in concepts):
                concepts.append(forms)
        numbers = dict(zip('一二三四五六七八九十', 'one two three four five six seven eight nine ten'.split()))
        numbers.update({'兩': 'two', '两': 'two'})
        for number in re.findall(r'([一二三四五六七八九十兩两])(?=(?:整?[日時日天人英寸尺步夜]))', query):
            concepts.append((numbers[number],))
    else:
        # Bibliographic queries often mix an editor's paraphrase with an exact phrase.
        words = re.findall(r"[a-z0-9]+", query.casefold())
        stop = set('the a an and or of for to in at on by as is are should be from his its with towards'.split())
        useful = lambda word: len(word) >= 3 and word not in stop
        concepts.extend((word,) for word in words if useful(word))
        for width in (2, 3, 4):
            for i in range(len(words) - width + 1):
                phrase = words[i:i + width]
                if useful(phrase[0]) and useful(phrase[-1]):
                    concepts.append((' '.join(phrase),))
    concepts = list(dict.fromkeys(concepts))[:48]
    if not concepts:
        return []
    # Synonyms share one vote per concept, weighted by its frequency in the corpus.
    from collections import defaultdict
    from math import log1p
    scores = defaultdict(float)
    matches = defaultdict(int)
    with lib.connect() as conn:
        english_titles = {sid: book.get('title', '').casefold() for sid, book in lib.books.items()}
        for terms in concepts:
            expressions = ['"' + term.replace('"', '""') + '"' for term in terms if len(term) >= 3]
            if not expressions:
                continue
            expression = 'text : (' + ' OR '.join(expressions) + ')'
            rows = conn.execute('SELECT chunk_id FROM fts_chunks WHERE fts_chunks MATCH ? ORDER BY rank LIMIT 3001',
                                (expression,)).fetchall()
            hits = [r[0] for r in rows if allowed_ids is None or r[0] in allowed_ids]
            weight = log1p(3001 / (1 + len(rows)))
            for rank, cid in enumerate(hits, 1):
                scores[cid] += weight * (0.65 + 0.35 / (1 + rank / 25))
                matches[cid] += 1
        # Title matches only boost passages that already matched a content concept.
        if re.search(r'[\u3400-\u9fff]', query):
            for sid, title in english_titles.items():
                title_matches = sum(any(len(t) >= 4 and t in title for t in forms) for forms in concepts)
                if title_matches:
                    for row in conn.execute('SELECT chunk_id FROM chunks WHERE source_id=?', (sid,)):
                        cid = row[0]
                        if cid in scores:
                            scores[cid] *= 1 + 0.35 * min(2, title_matches)
    return sorted(scores, key=lambda cid: (-(scores[cid] * (1 + matches[cid] / 3)), cid))[:limit]


def vsearch(lib, query, mode='hybrid', model='e5', limit=8, show_sensitive=False, primary_only=False):
    """Single-library offline vector or RRF(K=60) hybrid search."""
    if mode not in ('hybrid', 'vec'):
        raise ValueError('mode 必须为 hybrid 或 vec')
    if limit < 1:
        raise ValueError('limit 必须 ≥ 1')
    q_stripped = query.strip()
    if not q_stripped:
        raise ValueError('查询词不能为空')
    from .vector import rrf_fuse, top_vector
    lib.require_current()
    fingerprint = sha256(lib.db)
    allowed_ids = None
    skip_noise = False
    if primary_only:
        source_filter = (" WHERE tier != 'D' AND role NOT IN "
                         "('commentary','translation','notes','modern_illustration')") if primary_only else ""
        with lib.connect() as conn:
            rows = conn.execute('SELECT chunk_id,text FROM chunks' + source_filter)
            allowed_ids = {cid for cid, body in rows if not skip_noise or re.search(r'[^\W_]', body or '')}
    translate_zh = lib.zh_query_translation
    use_reader = (mode == 'hybrid' and translate_zh and 6 <= len(q_stripped) <= 512
                  and re.search(r'[\u3400-\u9fff]', q_stripped))
    depth = max(80, limit) if use_reader else limit
    cand_k = max(depth * 4, 64)
    vec_fetch_k = max(cand_k, 1500) if primary_only or skip_noise else cand_k
    raw_vec_ids = top_vector(lib, model, q_stripped, digest=fingerprint, k=vec_fetch_k)
    vec_ids = [cid for cid in raw_vec_ids if allowed_ids is None or cid in allowed_ids][:cand_k]
    translation = None
    if mode == 'vec':
        ranked = [(cid, round(1.0 / (60 + idx), 6), None, idx) for idx, cid in enumerate(vec_ids[:limit], 1)]
        queries = [q_stripped]
    else:
        gloss_exists = core.check_path_in_root(lib.data, 'glossary.tsv').is_file()
        queries = query_forms(lib, q_stripped, True, gloss_exists)
        sub_terms = _glossary_substring_terms(lib, q_stripped) if gloss_exists else []
        # Multi-term sentence hybrid: add glossary-bridged terms to FTS and a bridged vector query
        fts_queries = list(dict.fromkeys([*queries, *sub_terms[:12]]))
        fts_hits = ranked_hits(lib, fts_queries, show_sensitive=True)
        fts_ids = [h['chunk_id'] for h in fts_hits if allowed_ids is None or h['chunk_id'] in allowed_ids][:cand_k]
        # Boost chunks matching multiple bridged terms in FTS (intersection signal for cross-lingual sentences)
        if len(sub_terms) >= 2:
            per_term_counts = {}
            for term in sub_terms[:12]:
                thits = core.search_library(lib.slug, lib.registry, term, limit=200, show_sensitive=True)['hits']
                for h in thits:
                    cid = h['chunk_id']
                    if allowed_ids is None or cid in allowed_ids:
                        per_term_counts[cid] = per_term_counts.get(cid, 0) + 1
            multi_ids = [cid for cid, cnt in sorted(per_term_counts.items(), key=lambda kv: (-kv[1], kv[0])) if cnt >= 2][:cand_k]
            if multi_ids:
                fts_ids = list(dict.fromkeys([*multi_ids, *fts_ids]))[:cand_k]
        # If glossary bridged cross-lingual terms (e.g. Chinese sentence -> English terms),
        # query the vector index with the pure target-language bridged terms to bypass same-language bias.
        if sub_terms:
            en_terms = [t for t in sub_terms if t.isascii()]
            bridged_q = ' '.join(en_terms[:8]) if (en_terms and not q_stripped.isascii()) else (q_stripped + ' ' + ' '.join(sub_terms[:8]))
            raw_bvec = top_vector(lib, model, bridged_q, digest=fingerprint, k=vec_fetch_k)
            bvec_ids = [cid for cid in raw_bvec if allowed_ids is None or cid in allowed_ids][:cand_k]
            vec_fused = [cid for cid, *_ in rrf_fuse(bvec_ids, vec_ids, k_rrf=60)][:cand_k]
            ranked = rrf_fuse(fts_ids, vec_fused, k_rrf=60)[:depth]
        else:
            ranked = rrf_fuse(fts_ids, vec_ids, k_rrf=60)[:depth]
        lexical_ids = bilingual_passages(lib, q_stripped, allowed_ids, cand_k)
        vector_order = vec_fused if sub_terms else vec_ids
        if translate_zh and re.search(r'[\u3400-\u9fff]', q_stripped):
            from .query_translation import translate
            translation = {'status': 'skipped', 'purpose': '仅用作检索词'}
            if len(q_stripped) <= 512:
                try:
                    english = translate(q_stripped)
                except (ImportError, OSError, RuntimeError, ValueError) as exc:
                    translation.update(status='fallback', reason=type(exc).__name__)
                else:
                    translation.update(status='offline', terms=english)
                    translated_hits = bilingual_passages(lib, english, allowed_ids, cand_k)
                    lexical_ids = [cid for cid, *_ in rrf_fuse(lexical_ids, translated_hits, k_rrf=12)]
                    english_vec = top_vector(lib, model, english, digest=fingerprint, k=vec_fetch_k)
                    english_vec = [cid for cid in english_vec if allowed_ids is None or cid in allowed_ids][:cand_k]
                    vector_order = [cid for cid, *_ in rrf_fuse(english_vec, vector_order, k_rrf=12)]
        if lexical_ids:
            lexical_set = set(lexical_ids)
            surface = lexical_ids + [cid for cid in fts_ids if cid not in lexical_set]
            ranked = rrf_fuse(surface, vector_order, k_rrf=60, lexical_weight=3)[:depth]
        elif translation and translation['status'] == 'offline':
            ranked = rrf_fuse(fts_ids, vector_order, k_rrf=60)[:depth]
        if use_reader and translation and translation['status'] == 'offline':
            from .query_translation import rank_candidates
            try:
                ranked = rank_candidates(lib, q_stripped, translation['terms'], ranked)
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                translation.update(rerank='fallback', rerank_reason=type(exc).__name__)
            else:
                translation['rerank'] = 'offline'
        ranked = ranked[:limit]
        queries = fts_queries
    norm_table = core.get_lib_search_norm_table(lib.root)
    sensitive_patterns = [] if show_sensitive else core.get_lib_sensitive_patterns(lib.root)
    hits = []
    with lib.connect() as conn:
        for cid, rrf_score, fts_rank, vec_rank in ranked:
            row = conn.execute(
                'SELECT chunk_id,source_id,page_print,page_pdf,page_est,section,kind,text,tier,role,'
                'quote_policy,must_verify_with FROM chunks WHERE chunk_id=?',
                (cid,),
            ).fetchone()
            if row is None:
                continue
            item = dict(row)
            body = item.pop('text') or ''
            book = lib.books.get(item['source_id'], {})
            raw_snippet = core.make_snippet(body, q_stripped, radius=120, norm_table=norm_table)
            redacted = bool(sensitive_patterns and core.is_sensitive_hit(q_stripped, raw_snippet, sensitive_patterns))
            err_notes = [
                str(e['note'])
                for e in (book.get('known_errata') or [])
                if e.get('note') and (e.get('page') is None or e.get('page') == item['page_print'])
            ]
            hit_obj = {
                'chunk_id': item['chunk_id'],
                'source_id': item['source_id'],
                'title': book.get('title', item['source_id']),
                'page_print': item['page_print'],
                'page_pdf': item['page_pdf'],
                'page_est': bool(item['page_est']),
                'section': item['section'],
                'kind': item['kind'],
                'tier': item['tier'],
                'role': item['role'],
                'quote_policy': item['quote_policy'],
                'must_verify_with': item['must_verify_with'],
                'verification_state': 'locator_only',
                'non_original': item['role'] in core.DERIVATIVE_ROLES,
                'rrf_score': rrf_score,
                'fts_rank': fts_rank,
                'vec_rank': vec_rank,
                'snippet': core.SENSITIVE_REDACTED_SNIPPET if redacted else raw_snippet,
                'errata': err_notes,
            }
            if redacted:
                hit_obj['sensitive_redacted'] = True
            snote = str(book.get('source_note') or book.get('notes') or '').strip()
            if snote:
                hit_obj['source_note'] = snote
            hits.append(hit_obj)
    lib.require_current()
    return {
        'lib': lib.slug,
        'query': q_stripped,
        'mode': mode,
        'model': model,
        **({'query_translation': translation} if translation else {}),
        'queries': queries,
        'count': len(hits),
        'hits': hits,
        'notice': NOTICE,
    }


def format_vsearch(result):
    lines = [f"vsearch [{result['lib']}] mode={result['mode']} model={result['model']} count={result['count']}"]
    if not result['hits']:
        lines.append(NO_HITS)
    translation = result.get('query_translation', {})
    if translation.get('status') == 'fallback':
        lines.append('本机英文查询模型未能使用，本次以词表和多语向量检索。')
    if translation.get('rerank') == 'offline':
        lines.append('已在本机按摘录复排，rrf 为复排前分数。')
    elif translation.get('rerank') == 'fallback':
        lines.append('本机摘录复排未生效，本次按混合检索分数排序。')
    for idx, h in enumerate(result['hits'], 1):
        prefix = '【非原件】' if h.get('non_original') else ''
        pdf = h['page_pdf'] if h['page_pdf'] is not None else '无'
        printed = h['page_print'] if h['page_print'] is not None else '无'
        ranks = f"rrf={h['rrf_score']:.4f} fts={h['fts_rank'] or '-'} vec={h['vec_rank'] or '-'}"
        lines.append(
            f"{idx}. {prefix}{h['chunk_id']} [{h['source_id']}] ｜ PDF {pdf} ｜ 印 {printed} ｜ {ranks} ｜ {h['section']}"
        )
        lines.append(f"   {h['snippet']} ｜ {h['must_verify_with']}")
        for note in h.get('errata') or []:
            lines.append(f"   ⚠ errata: {note}")
    lines.append(result['notice'])
    return '\n'.join(lines)


def chunk_text(lib, chunk_id):
    with lib.connect() as conn:
        row = conn.execute('SELECT chunk_id,source_id,page_pdf,page_print,kind,tier,role,'
                           'quote_policy,must_verify_with,text FROM chunks WHERE chunk_id=?',
                           (chunk_id,)).fetchone()
    if row is None:
        raise ValueError(f'片段不存在：{chunk_id}')
    fields = dict(row)
    body = fields.pop('text')
    fields['title'] = lib.source(fields['source_id']).get('title', fields['source_id'])
    lib.require_current()
    return CHUNK_NOTICE + '\n' + json.dumps(fields, ensure_ascii=False) + '\n' + body


def glossary_lint(lib, record=False):
    from .topics import dated
    errors = []
    path = core.check_path_in_root(lib.data, 'glossary.tsv')
    if record:
        db_hash, tsv_hash = sha256(lib.db), sha256(path)
    with lib.connect() as conn:
        for line, row in enumerate(glossary_rows(lib), 2):
            tag, form = row['标记'], row['词形']
            if None in row or None in row.values() or not row['concept_id'].strip() or not form.strip():
                errors.append(f'L{line} 缺字段或多列')
            elif tag == '【書】':
                found = conn.execute('SELECT text FROM chunks WHERE chunk_id=? AND source_id=?',
                                     (row['片段号'], row['source_id'])).fetchone()
                if not found or form not in found[0]:
                    errors.append(f'L{line} 来源片段或词形不符')
            elif tag == '【議】':
                if not any(dated(m[0]) for m in re.finditer(r'[^\s，,；;]+\s+\d{4}-\d{2}-\d{2}(?!\d)', row['备注'])):
                    errors.append(f'L{line} 备注缺作者日期')
            else:
                errors.append(f'L{line} 词条标记无效')
    result = dict(lib=lib.slug, passed=not errors, errors=errors)
    if record and not errors:
        with core.dir_lock(lib.data):
            if db_hash != sha256(lib.db) or tsv_hash != sha256(path):
                raise RuntimeError('检查期间底库或词表发生变化，请重试')
            lib.require_current()
            result.update(sqlite_sha256=db_hash, glossary_sha256=tsv_hash)
            core.write_json_atomic(core.check_path_in_root(lib.data, 'glossary.check.json'), result)
    return result


def read_toc(lib, source=None):
    sources = [lib.source(source)] if source else lib.sources
    result = []
    fingerprint = sha256(lib.db)
    for book in sources:
        sid = book['source_id']
        path = core.check_path_in_root(lib.data, f'toc/{sid}.json')
        item = json.loads(path.read_text()) if path.is_file() else dict(source_id=sid, toc_status='未建', nodes=[])
        if path.is_file() and item.get('sqlite_sha256') != fingerprint:
            item.update(stale=True, warning='底库已更换，需重建目录')
        result.append(item)
    lib.require_current()
    return dict(lib=lib.slug, books=result, notice=NOTICE)


def library_status(lib):
    from .vector import vec_path
    fingerprint = sha256(lib.db)
    current, missing, stale = 'current', 'not built', 'stale, rebuild needed'

    def check_file(path, verify):
        if not path.is_file():
            return missing
        try:
            return current if verify(path) else stale
        except (ValueError, OSError, sqlite3.Error, AttributeError, KeyError):
            return stale

    def toc_state(sid):
        path = core.check_path_in_root(lib.data, f'toc/{sid}.json')
        def matches(path):
            data = json.loads(path.read_text())
            return data['sqlite_sha256'] == fingerprint and data['source_id'] == sid
        return check_file(path, matches)

    books = {sid: toc_state(sid) for sid in lib.books}
    states = set(books.values())
    toc = missing if not states or states == {missing} else current if states == {current} else stale

    def vector_matches(path):
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
            return dict(conn.execute('SELECT key,value FROM metadata')).get('sqlite_sha256') == fingerprint

    vec = check_file(vec_path(lib, 'e5'), vector_matches)
    def glossary_matches(path):
        receipt = core.check_path_in_root(lib.data, 'glossary.check.json')
        stamp = json.loads(receipt.read_text())
        return stamp['sqlite_sha256'] == fingerprint and stamp['glossary_sha256'] == sha256(path)

    gloss_path = core.check_path_in_root(lib.data, 'glossary.tsv')
    glossary = dict(status=check_file(gloss_path, glossary_matches))
    if gloss_path.is_file():
        try:
            glossary['rows'] = len(glossary_rows(lib))
        except (ValueError, OSError, csv.Error):
            pass
    # A receipt for a header-only table proves nothing; never show it as current.
    if glossary['status'] == current and glossary.get('rows') == 0:
        glossary['status'] = GLOSS_EMPTY
    lib.require_current()
    result = dict(lib=lib.slug, sqlite_sha256=fingerprint, toc=dict(status=toc, sources=books),
                  vec_e5=dict(status=vec), glossary=glossary)
    for key, command in [('toc', f'loclib toc build {lib.slug}'),
                         ('vec_e5', f'loclib build-vector {lib.slug} e5'),
                         ('glossary', f'loclib glossary lint {lib.slug}')]:
        if result[key]['status'] not in (current, GLOSS_EMPTY):
            result[key]['command'] = command
    return result


# Commands implemented by the single-library core (index build, search, verify, ...).
CORE_COMMANDS = {'libs', 'manifest', 'index', 'search', 'verify', 'page', 'fidelity', 'grep-personal'}


def main(argv=None):
    tokens = sys.argv[1:] if argv is None else list(argv)
    if tokens and tokens[0] in CORE_COMMANDS:
        return core.main(tokens)
    if tokens and tokens[0] == 'ref':
        from . import reftables
        return reftables.cli(tokens[1:])
    parser = argparse.ArgumentParser(
        prog='loclib',
        description='Locator engine over isolated local libraries. Every hit is locator_only. '
                    'Core commands: ' + ', '.join(sorted(CORE_COMMANDS)) + ' (see `loclib <cmd> --help`); '
                    'reference tables: `loclib ref <lib> --table T`.')
    sub = parser.add_subparsers(dest='cmd', required=True)
    chunk = sub.add_parser('chunk', help='print one chunk with metadata')
    chunk.add_argument('lib')
    chunk.add_argument('chunk_id')
    sub.add_parser('status', help='derived-data status of one library').add_argument('lib')
    doc = sub.add_parser('doctor', help='check library root, manifest, sqlite, pdftotext and FTS5 trigram')
    doc.add_argument('lib')
    doc.add_argument('--json', action='store_true')
    search = sub.add_parser('gsearch', help='search one library, grouped by source, with variant/glossary expansion')
    search.add_argument('lib')
    search.add_argument('query')
    search.add_argument('--per-source', type=int, default=3)
    search.add_argument('--source')
    search.add_argument('--expand', action='store_true', default=True)
    search.add_argument('--no-expand', dest='expand', action='store_false')
    search.add_argument('--no-variant', action='store_true')
    search.add_argument('--show-sensitive', action='store_true')
    search.add_argument('--json', action='store_true')
    vsearch_p = sub.add_parser('vsearch', help='offline vector or RRF hybrid search in one library (optional extra)')
    vsearch_p.add_argument('lib')
    vsearch_p.add_argument('query')
    vsearch_p.add_argument('--model', choices=['e5', 'bgem3'], default='e5')
    vsearch_p.add_argument('--mode', choices=['hybrid', 'vec'], default='hybrid')
    vsearch_p.add_argument('--limit', type=int, default=8)
    vsearch_p.add_argument('--primary-only', action='store_true',
                           help='exclude tier D and derivative roles (commentary, translation, notes)')
    vsearch_p.add_argument('--show-sensitive', action='store_true')
    vsearch_p.add_argument('--json', action='store_true')
    vec = sub.add_parser('build-vector', help='embed every chunk of one library (optional extra)')
    vec.add_argument('lib')
    vec.add_argument('model', choices=['e5', 'bgem3'])
    vec.add_argument('--batch', type=int, default=8)
    evaluation = sub.add_parser('eval-retrieval', help='recall@5/10 of each retrieval method on a TSV question set')
    evaluation.add_argument('lib')
    evaluation.add_argument('dataset')
    toc = sub.add_parser('toc', help='read, build or check the outline: toc [build|check] <lib> [source]')
    toc.add_argument('lib', help='library name, or build / check')
    toc.add_argument('toc_args', nargs='*')
    gloss = sub.add_parser('glossary', help='glossary checks').add_subparsers(dest='action', required=True)
    gloss.add_parser('lint').add_argument('lib')
    topics = sub.add_parser('topic', help='topic pages: lint / list / read / search').add_subparsers(dest='action', required=True)
    for name in ('lint', 'list', 'read', 'search'):
        command = topics.add_parser(name)
        command.add_argument('lib')
        if name == 'lint':
            command.add_argument('page', nargs='?')
        if name == 'read':
            command.add_argument('page')
            command.add_argument('--entry')
        if name == 'search':
            command.add_argument('term')
    args = parser.parse_args(tokens)
    if args.cmd == 'doctor':
        return core.cmd_doctor(argparse.Namespace(lib=args.lib, json=args.json, registry=None))
    if args.cmd == 'toc':
        from .toc import build_toc
        action = args.lib if args.lib in ('build', 'check') else 'read'
        parts = [args.lib, *args.toc_args] if action == 'read' else args.toc_args
        if len(parts) not in (1, 2):
            parser.error('toc [build|check] <lib> [source]')
        lib = Library(parts[0])
        if action == 'read':
            result = read_toc(lib, *parts[1:])
        else:
            result = build_toc(lib, *parts[1:], check=action == 'check')
        print(dump(result))
        return int(action == 'check' and not result['passed'])
    lib = Library(args.lib)
    if args.cmd == 'status':
        print(dump(library_status(lib)))
        return 0
    if args.cmd == 'chunk':
        print(chunk_text(lib, args.chunk_id))
        return 0
    if args.cmd in ('build-vector', 'eval-retrieval'):
        from .vector import build_vec, evaluate
        result = build_vec(lib, args.model, args.batch) if args.cmd == 'build-vector' else evaluate(lib, args.dataset)
        print(dump(result))
        return 0
    if args.cmd == 'glossary':
        result = glossary_lint(lib, record=True)
        print(dump(result))
        return int(not result['passed'])
    if args.cmd == 'topic':
        from .topics import topic_lint, topic_output
        if args.action == 'lint':
            result = topic_lint(lib, args.page)
            print(dump(result))
            return int(not result['passed'])
        print(topic_output(lib, args.action, getattr(args, 'page', None),
                           getattr(args, 'entry', None), getattr(args, 'term', None)))
        return 0
    if args.cmd == 'vsearch':
        result = vsearch(lib, args.query, mode=args.mode, model=args.model, limit=args.limit,
                         show_sensitive=args.show_sensitive, primary_only=args.primary_only)
        print(dump(result) if args.json else format_vsearch(result))
        return 0
    result = gsearch(lib, args.query, args.per_source, args.source, args.expand, args.no_variant,
                     literal=not args.expand, show_sensitive=args.show_sensitive)
    print(dump(result) if args.json else format_groups(result))
    return 0


def run():
    try:
        sys.exit(main())
    except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
        sys.exit(str(exc))


if __name__ == '__main__':
    run()
