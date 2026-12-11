"""Optional offline vector layer: embeddings (MLX, Apple silicon), sqlite-vec index, RRF fusion and recall evaluation.

Everything here is written to derived files outside the library roots. Models are
loaded from the local Hugging Face cache only (HF_HUB_OFFLINE=1); nothing is downloaded
implicitly. `rrf_fuse` has no third-party dependency.
"""
from __future__ import annotations

import csv
import math
import os
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from . import core
from .engine import query_forms, ranked_hits, sha256

MODELS = {'e5': 'intfloat/multilingual-e5-large', 'bgem3': 'BAAI/bge-m3'}
EVAL_COLUMNS = ['qid','题型','查询','标准答案片段号']


def snapshot_for(key):
    os.environ['HF_HUB_OFFLINE'] = '1'
    os.environ['TRANSFORMERS_OFFLINE'] = '1'
    from huggingface_hub import snapshot_download
    return Path(snapshot_download(repo_id=MODELS[key], local_files_only=True))


@lru_cache(maxsize=2)
def model(key):
    snapshot = snapshot_for(key)
    from mlx_embeddings.utils import load
    return load(str(snapshot))


def embeddings(key, texts, role):
    from mlx_embeddings import generate
    encoder, tokenizer = model(key)
    prefix = role + ': ' if key=='e5' else ''
    result = generate(encoder,tokenizer,texts=[prefix + t for t in texts],max_length=512)
    values = result.text_embeds
    if key == 'bgem3':
        # Its cached 1_Pooling/config.json selects CLS, while MLX's XLM-R
        # text_embeds uses a normalized mean (the E5 convention).
        from mlx_embeddings.models.base import normalize_embeddings
        values = normalize_embeddings(result.last_hidden_state[:, 0, :])
    vecs = values.tolist()
    for vector in vecs:
        if len(vector)!=1024 or not all(math.isfinite(x) for x in vector):
            raise ValueError('向量维度或有限值检查失败')
    return vecs


def vec_connect(path, read=False):
    import sqlite_vec
    conn = sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) if read else sqlite3.connect(path)
    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
    except BaseException:
        conn.close()
        raise
    return closing(conn)


def vec_path(lib,key):
    if key not in MODELS:
        raise ValueError('未知模型')
    return core.check_path_in_root(lib.data, f'vec_{key}.sqlite')


def build_vec(lib, key, batch=8):
    import sqlite_vec
    if batch < 1:
        raise ValueError('batch 必须为正整数')
    dst = vec_path(lib,key)
    dst.parent.mkdir(parents=True,exist_ok=True)
    with core.dir_lock(dst.parent):
        return _build_vec_locked(lib, key, batch, dst)


def _build_vec_locked(lib, key, batch, dst):
    import sqlite_vec
    fingerprint = sha256(lib.db)
    with lib.connect() as conn:
        rows = conn.execute('SELECT chunk_id,text FROM chunks ORDER BY length(text),chunk_id').fetchall()
    snapshot = snapshot_for(key)
    print(f'{key} offline snapshot={snapshot} chunks={len(rows)} sqlite={fingerprint}',flush=True)
    # Load before allocating the staging file, missing cache leaves no empty "index".
    model(key)
    fd,temp_name = tempfile.mkstemp(prefix=f'.{dst.name}.', dir=dst.parent)
    os.close(fd)
    tmp = Path(temp_name)
    try:
        with vec_connect(tmp) as conn:
            conn.execute('CREATE VIRTUAL TABLE vec_chunks USING vec0(chunk_id TEXT PRIMARY KEY, embedding float[1024])')
            conn.execute('CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            conn.executemany('INSERT INTO metadata VALUES(?,?)',
                             dict(sqlite_sha256=fingerprint,model=MODELS[key],revision=snapshot.name,
                                  chunks=str(len(rows)),document_prefix='passage: ' if key=='e5' else '',
                                  query_prefix='query: ' if key=='e5' else '').items())
            for i in range(0,len(rows),batch):
                part = rows[i:i+batch]
                vectors = embeddings(key,[r['text'] for r in part],'passage')
                conn.executemany('INSERT INTO vec_chunks(chunk_id,embedding) VALUES(?,?)',
                                 [(r['chunk_id'],sqlite_vec.serialize_float32(v)) for r,v in zip(part,vectors,strict=True)])
                if i % (batch*8)==0 or i+batch>=len(rows):
                    print(f'embedded {min(i+batch,len(rows))}/{len(rows)}',flush=True)
            count = conn.execute('SELECT count(*) FROM vec_chunks').fetchone()[0]
            if count!=len(rows) or not count:
                raise RuntimeError('向量数与非空底库不符')
            conn.commit()
        if fingerprint!=sha256(lib.db):
            raise RuntimeError('建向量时底库已变动，未替换索引')
        tmp.replace(dst)
        return dict(path=str(dst),chunks=count,sqlite_sha256=fingerprint)
    finally:
        tmp.unlink(missing_ok=True)


def top_vector(lib,key,query,digest=None,k=10):
    lib.require_current()
    fingerprint = sha256(lib.db)
    stale = f'vector index is stale, rebuild with: loclib build-vector {lib.slug} {key}'
    if digest is not None and digest != fingerprint:
        raise ValueError(stale)
    with vec_connect(vec_path(lib,key),read=True) as conn:
        conn.execute('BEGIN')
        try:
            metadata = dict(conn.execute('SELECT key,value FROM metadata'))
            total = conn.execute('SELECT count(*) FROM vec_chunks').fetchone()[0]
        except sqlite3.DatabaseError as exc:
            raise ValueError(stale) from exc
        if metadata.get('sqlite_sha256') != fingerprint:
            raise ValueError(stale)
        if metadata['revision']!=snapshot_for(key).name:
            raise ValueError(f'{key} 查询模型版本已改变')
        if total <= 0:
            return []
        eff_k = min(max(1, int(k)), total)
        import sqlite_vec
        vector = sqlite_vec.serialize_float32(embeddings(key,[query],'query')[0])
        hits = [r[0] for r in conn.execute('SELECT chunk_id FROM vec_chunks WHERE embedding MATCH ? AND k=? ORDER BY distance',
                                           (vector, eff_k))]
    lib.require_current()
    return hits


def rrf_fuse(fts_ids, vec_ids, k_rrf=60, lexical_weight=1):
    """Reciprocal Rank Fusion (K=60) over FTS and vector ranked chunk_id lists."""
    scores = defaultdict(float)
    fts_ranks = {}
    vec_ranks = {}
    for rank, cid in enumerate(fts_ids, 1):
        fts_ranks[cid] = rank
        scores[cid] += lexical_weight / (k_rrf + rank)
    for rank, cid in enumerate(vec_ids, 1):
        vec_ranks[cid] = rank
        scores[cid] += 1.0 / (k_rrf + rank)
    ordered = sorted(scores.keys(), key=lambda cid: (-scores[cid], cid))
    return [(cid, round(scores[cid], 6), fts_ranks.get(cid), vec_ranks.get(cid)) for cid in ordered]


def parse_eval(path,lib):
    with Path(path).open(encoding='utf-8-sig',newline='') as f:
        rows = csv.DictReader(f,delimiter='\t')
        if rows.fieldnames != EVAL_COLUMNS:
            raise ValueError('评测集列必须为：'+'、'.join(EVAL_COLUMNS))
        items = list(rows)
    if not items:
        raise ValueError('评测集为空')
    seen = set()
    with lib.connect() as conn:
        for row in items:
            if None in row or any(not s or not s.strip() for s in row.values()) or row['qid'] in seen:
                raise ValueError('评测字段为空或 qid 重复')
            seen.add(row['qid'])
            ids = {v.strip() for v in row['标准答案片段号'].replace('；',';').split(';')}
            if any(not conn.execute('SELECT 1 FROM chunks WHERE chunk_id=?',(cid,)).fetchone() for cid in ids):
                raise ValueError(f"{row['qid']} 的标准片段不在当前库")
            row['gold'] = ids
    return items


def evaluate(lib,path):
    dataset_hash = sha256(Path(path))
    items = parse_eval(path,lib)
    fingerprint = sha256(lib.db)
    keys = [k for k in MODELS if vec_path(lib,k).is_file()]
    details = []
    totals = defaultdict(list)
    for row in items:
        q = row['查询']
        rankings = {}
        for k in (5,10):
            raw = core.search_library(lib.slug,lib.registry,q,limit=k)['hits']
            rankings['literal',k] = [h['chunk_id'] for h in raw]
        fts_expand_ids = []
        for name,expand in [('variant',False),('variant+glossary',True)]:
            ids = [h['chunk_id'] for h in ranked_hits(lib,query_forms(lib,q,True,expand))]
            if name == 'variant+glossary':
                fts_expand_ids = ids[:30]
            for k in (5,10):
                rankings[name,k] = ids[:k]
        for key in keys:
            vec_ids = top_vector(lib,key,q,fingerprint,k=30)
            for k in (5,10):
                rankings[key,k] = vec_ids[:k]
            from . import engine
            hyb_ids = [h['chunk_id'] for h in engine.vsearch(lib, q, mode='hybrid', model=key, limit=10, show_sensitive=True)['hits']]
            for k in (5,10):
                rankings[f'hybrid_{key}',k] = hyb_ids[:k]
            hyb_p_ids = [h['chunk_id'] for h in engine.vsearch(lib, q, mode='hybrid', model=key, limit=10, show_sensitive=True, primary_only=True)['hits']]
            for k in (5,10):
                rankings[f'hybrid_{key}_primary',k] = hyb_p_ids[:k]
        for (method,k),ids in rankings.items():
            gold = row['gold']
            found = sorted(gold.intersection(ids))
            recall = len(found)/len(gold)
            details.append([row['qid'],row['题型'],q,method,k,';'.join(sorted(gold)),';'.join(ids),';'.join(found),recall])
            totals[row['题型'],method,k].append(recall)
    if sha256(lib.db)!=fingerprint:
        raise RuntimeError('评测期间底库有变动，请重跑')
    if dataset_hash != sha256(Path(path)):
        raise RuntimeError('评测期间题集有变动，请重跑')
    summary = [dict(type=t,method=m,k=k,questions=len(vals),mean_recall=sum(vals)/len(vals))
               for (t,m,k),vals in sorted(totals.items())]
    # A unique directory avoids overwriting a prior evaluation, including concurrent runs.
    parent = core.check_path_in_root(lib.data,'eval')
    parent.mkdir(exist_ok=True,parents=True)
    import shutil
    staging = Path(tempfile.mkdtemp(prefix='.running-',dir=parent))
    final = parent / ('run-'+staging.name.removeprefix('.running-'))
    try:
        with (staging/'per_question.tsv').open('w',encoding='utf-8',newline='') as f:
            writer = csv.writer(f,delimiter='\t')
            writer.writerow(['qid','题型','查询','method','k','gold','ranked','found','recall'])
            writer.writerows(details)
        result = dict(sqlite_sha256=fingerprint, dataset_sha256=dataset_hash,questions=len(items),
                      output=str(final/'per_question.tsv'),summary=summary)
        core.write_json_atomic(staging/'summary.json',result)
        staging.rename(final)
        return result
    finally:
        if staging.exists():
            shutil.rmtree(staging)

