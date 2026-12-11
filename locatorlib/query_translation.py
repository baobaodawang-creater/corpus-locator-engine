"""Offline query translation and ranking of bounded excerpts by index only."""
from functools import lru_cache
import re

MODEL = 'mlx-community/Qwen3-VL-8B-Instruct-4bit'
REVISION = 'defcdea7cc7a4b0858fea563cbbce171d328e457'
PROMPT = ('Translate a Chinese library search query into one concise English search query. '
          'Keep distinctive nouns, actions, quantities and proper names. Translate the question only. '
          'Do not guess its answer, quote a book or write instructions. Output only English search words.')


@lru_cache(maxsize=1)
def load_local():
    from huggingface_hub import snapshot_download
    from mlx_vlm import load
    snapshot = snapshot_download(MODEL, revision=REVISION, local_files_only=True)
    return load(snapshot, trust_remote_code=False)


@lru_cache(maxsize=32)
def translate(query):
    from mlx_vlm import generate
    model, processor = load_local()
    messages = [{'role': 'system', 'content': PROMPT}, {'role': 'user', 'content': query}]
    prompt = processor.tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    result = generate(model, processor, prompt, max_tokens=64, temperature=0, verbose=False)
    terms = re.findall(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*", result.text)
    if not terms:
        raise ValueError('no English query words returned')
    return ' '.join(terms[:40])


STOP_WORDS = frozenset('the and with from into which where what when before after them have does then this that '
                       'find book text upon about their while study search historical sources source purpose '
                       'during should are you can given there his according must would these'.split())


def excerpt(text, keywords):
    """Return a contiguous word window containing the most distinctive query words."""
    words = text.split()
    best_score, best = -1, ''
    for start in range(0, len(words), 22):
        window = ' '.join(words[start:start + 52])
        lower = window.casefold()
        score = sum(term in lower for term in keywords)
        if score > best_score:
            best_score, best = score, window
    return best[:430]


def choose(query, candidates, keep):
    import json
    from mlx_vlm import generate
    if len(candidates) <= keep:
        return list(range(len(candidates)))
    model, processor = load_local()
    instruction = ('Rank the numbered excerpts by how directly their actual words support the specific library '
                   'query. Prefer an excerpt that states the distinctive facts jointly, over a passing mention '
                   'of the same subject. Some excerpts are OCR. Return up to ' + str(keep) +
                   ' excerpt numbers in descending order, comma-separated, without prose. Only use the numbers '
                   'at the beginning of excerpts. Do not reconstruct or complete text.')
    data = json.dumps({'query': query, 'excerpts': list(enumerate(candidates, 1))},
                      ensure_ascii=False, separators=(',', ':'))
    prompt = processor.tokenizer.apply_chat_template([{'role': 'system', 'content': instruction},
                                                     {'role': 'user', 'content': data}],
                                                    tokenize=False, add_generation_prompt=True)
    output = generate(model, processor, prompt, max_tokens=48, temperature=0, verbose=False).text
    # Only numbers naming a supplied candidate can affect the search result.
    indexes = [int(n) - 1 for n in re.findall(r'\b\d{1,3}\b', output) if 1 <= int(n) <= len(candidates)]
    return list(dict.fromkeys(indexes))[:keep]


def rank_candidates(lib, query, english, ranked):
    keywords = {word[:6] for word in re.findall(r'[a-z]{3,}', english.lower()) if word not in STOP_WORDS}
    candidates = []
    head = ranked[:80]
    with lib.connect() as conn:
        for cid, *_ in head:
            sid, section, text = conn.execute('SELECT source_id,section,text FROM chunks WHERE chunk_id=?',
                                               (cid,)).fetchone()
            candidates.append(lib.books[sid].get('title', sid)[:82] + ' | ' + (section or '')[:55] +
                              ' | ' + excerpt(text, keywords))
    question = query + ' / ' + english
    pool = []
    for offset in range(4):
        group = list(range(offset, len(candidates), 4))
        shortlist = choose(question, [candidates[i] for i in group], 4)
        pool.extend(group[j] for j in shortlist)
    selected = choose(question, [candidates[i] for i in pool], 8)
    chosen = [pool[j] for j in selected]
    if not chosen and ranked:
        raise ValueError('local ranking produced no valid choices')
    positions = list(dict.fromkeys([*chosen, *range(len(ranked))]))
    return [ranked[i] for i in positions]
