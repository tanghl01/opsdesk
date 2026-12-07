"""Small local BM25 retriever over runbook passages."""

import json
import math
import re
from collections import Counter
from pathlib import Path

from .knowledge_text import index_text

QUESTION_FILLER = re.compile(
    r"请问|请帮我|麻烦(?:你)?|帮我|看一下|看下|看看|另外一个问题是|还有一个问题是|"
    r"(?:这个|那个|这种)(?:问题|情况|现象)|是什么|为什么|怎么回事|"
    r"(?:怎么|如何)(?:看|查|排查|处理)|(?:想|请)(?:了解|知道)|"
    r"(?:查|看|分析|排查|检查|定位)一下"
)
ENGLISH_FILLER = frozenset(
    "a an the to of for and or is was are be this that it may can could would should what which why how "
    "please help issue problem diagnose check cause causing happening".split()
)


def terms(text: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9_]+", text.lower())
    for segment in re.findall(r"[\u3400-\u9fff]+", text):
        tokens.extend(segment[i:i + 2] for i in range(len(segment) - 1))
    return tokens


CORE_RUNBOOKS = [
    doc
    for name in ("runbooks.json", "ops_runbooks.json")
    for doc in json.loads(Path(__file__).with_name(name).read_text(encoding="utf-8"))
]
RUNBOOKS = CORE_RUNBOOKS + [
    doc for name in ("ops_runbooks_prometheus.json", "ops_runbooks_references.json", "ops_runbooks_public.json")
    for doc in json.loads(Path(__file__).with_name(name).read_text(encoding="utf-8"))
]
DOCS = [Counter(terms(index_text(f"{doc['title']} {doc['tags']} {doc['body']}"))) for doc in RUNBOOKS]
MEAN_LENGTH = sum(words.total() for words in DOCS[:len(CORE_RUNBOOKS)]) / len(CORE_RUNBOOKS)
DOC_FREQUENCY = Counter(word for doc in DOCS[:len(CORE_RUNBOOKS)] for word in doc)


def retrieve(query: str, limit: int = 3, *, operations: bool = False, extra=(), include_builtin=True,
             excluded_urls=frozenset()) -> list[dict]:
    text = index_text(query)
    keywords = (set(terms(QUESTION_FILLER.sub(" ", text))) - ENGLISH_FILLER
                if operations else set(terms(text)))
    if not keywords:
        return []
    corpus = [(doc, words) for doc, words in zip(RUNBOOKS, DOCS)
              if ("domain" in doc) == operations and doc["url"] not in excluded_urls] if include_builtin else []
    if extra:
        corpus.extend((doc, Counter(terms(index_text(f"{doc['title']} {doc['tags']} {doc['tags']} {doc['body']}"))))
                      for doc in extra)
    if not corpus:
        return []
    profile = operations or extra or excluded_urls or not include_builtin
    frequency = Counter(word for _, words in corpus for word in words) if profile else DOC_FREQUENCY
    average = max(1, sum(words.total() for _, words in corpus) / len(corpus)) if profile else MEAN_LENGTH
    size = len(corpus) if profile else len(CORE_RUNBOOKS)
    def bm25(doc: Counter) -> float:
        norm = 1.5 * (0.25 + 0.75 * doc.total() / average)
        return sum(
            math.log1p((size - frequency[word] + 0.5) / (frequency[word] + 0.5))
            * doc[word] * 2.5 / (doc[word] + norm)
            for word in keywords if doc[word]
        )

    def rank(doc, words):
        score = bm25(words)
        if operations:
            aliases = doc.get("aliases", [])
            if doc["id"].startswith("KB:"):
                aliases = [tag for tag in doc["tags"].split() if re.search(r"[a-z][A-Z]", tag)]
            if any((alias_tokens := set(terms(alias))) and alias_tokens <= keywords for alias in aliases):
                score += 12
        return score, doc

    ranked = sorted((rank(doc, words) for doc, words in corpus), key=lambda item: -item[0])
    matches = []
    source_matches = Counter()
    for score, doc in ranked:
        if score <= 0 or len(matches) >= limit:
            break
        if doc.get("adaptation") and source_matches[doc["url"]] >= 2:
            continue
        matches.append({**doc, "score": round(score, 3)})
        if doc.get("adaptation"):
            source_matches[doc["url"]] += 1
    return matches
