"""Bounded per-index candidates and rank fusion; cosine scores remain unchanged."""

import heapq
import re
import unicodedata


def lexical_score(question, content):
    normalize = lambda text: unicodedata.normalize('NFKC', text).casefold()
    terms = set(re.findall(r'[\w]+(?:[-./][\w]+)*', normalize(question)))
    if not terms:
        return 0.0
    text = normalize(content)
    # Substring matching also handles Korean terms inside compound words.
    return sum(term in text for term in terms) / len(terms)


def rank_candidates(scored, policies, question, top_k):
    if all(policy.search_mode == 'vector' for policy in policies.values()):
        return heapq.nlargest(top_k, scored, key=lambda item: (item[0], item[1], -item[2]))
    # Keep only a bounded candidate pool per index rather than all chunk bodies.
    vector_pools, keyword_pools = {}, {}
    limit = max(20, top_k * 4)

    def retain(pools, index_id, key, item):
        pool = pools.setdefault(index_id, [])
        entry = (*key, item)
        if len(pool) < limit:
            heapq.heappush(pool, entry)
        elif entry[:3] > pool[0][:3]:
            heapq.heapreplace(pool, entry)

    for item in scored:
        score, document_id, chunk_index, row = item
        index_id = row['index_id']
        retain(vector_pools, index_id, (score, document_id, -chunk_index), item)
        if policies[index_id].search_mode == 'hybrid':
            lexical = lexical_score(question, row['content'])
            if lexical:
                retain(keyword_pools, index_id, (lexical, document_id, -chunk_index), item)
    candidates = {
        (entry[-1][1], entry[-1][2]): entry[-1]
        for pools in (vector_pools, keyword_pools)
        for pool in pools.values()
        for entry in pool
    }
    vector_order = sorted(candidates, key=lambda key: (-candidates[key][0], key))
    vector_ranks = {key: rank for rank, key in enumerate(vector_order, 1)}
    lexical = {
        key: lexical_score(question, item[3]['content'])
        for key, item in candidates.items()
        if policies[item[3]['index_id']].search_mode == 'hybrid'
    }
    keyword_order = sorted(
        (key for key in lexical if lexical[key] > 0), key=lambda key: (-lexical[key], key)
    )
    # Equal lexical scores get the same rank, independent of random document IDs.
    keyword_ranks = {}
    previous, rank = None, 0
    for position, key in enumerate(keyword_order, 1):
        if lexical[key] != previous:
            rank, previous = position, lexical[key]
        keyword_ranks[key] = rank

    def fusion(key):
        vector = 1 / (60 + vector_ranks[key])
        if key not in lexical:
            return vector
        keyword = 1 / (60 + keyword_ranks[key]) if key in keyword_ranks else 0
        return vector + keyword

    result, seen = [], set()
    for key in sorted(candidates, key=lambda key: (-fusion(key), -candidates[key][0], key)):
        item = candidates[key]
        normalized = ' '.join(item[3]['content'].split()).casefold()
        if normalized in seen:
            continue
        seen.add(normalized)
        result.append(item)
        if len(result) == top_k:
            break
    return result
