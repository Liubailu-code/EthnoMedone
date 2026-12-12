"""Bounded BM25 over normalized evidence; Chinese characters + bigrams, no model download."""
import math
import re
from collections import Counter, defaultdict
from functools import lru_cache

from app import repository
from app.config import database_path


def tokenize(text: str) -> list[str]:
    terms = re.findall(r"[a-z0-9_]+", text.lower())
    for span in re.findall(r"[\u3400-\u9fff]+", text):
        terms.extend(span)
        terms.extend(span[i:i + 2] for i in range(len(span) - 1))
    return terms


class EvidenceIndex:
    def __init__(self):
        self.documents = repository.records("SELECT * FROM documents ORDER BY id")
        self.postings = defaultdict(list)
        self.lengths = []
        for index, doc in enumerate(self.documents):
            tokens = tokenize(doc["title"] + " " + doc["text"])
            self.lengths.append(len(tokens))
            for token, frequency in Counter(tokens).items():
                self.postings[token].append((index, frequency))
        self.average = sum(self.lengths) / max(len(self.lengths), 1)

    def search(self, query: str, limit: int = 6) -> list[dict]:
        scores = defaultdict(float)
        n = len(self.documents)
        for term in set(tokenize(query)):
            matches = self.postings.get(term, ())
            idf = math.log(1 + (n - len(matches) + 0.5) / (len(matches) + 0.5))
            for index, frequency in matches:
                length = self.lengths[index]
                scores[index] += idf * frequency * 2.2 / (frequency + 1.2 * (0.25 + 0.75 * length / max(self.average, 1)))
        ranked = sorted(scores, key=lambda i: (-scores[i], self.documents[i]["id"]))[:limit]
        return [{**self.documents[i], "score": round(scores[i], 5)} for i in ranked]


@lru_cache(maxsize=2)
def _index(path: str, modified_ns: int) -> EvidenceIndex:
    return EvidenceIndex()


def search(query: str, limit: int = 6) -> list[dict]:
    path = database_path()
    return _index(str(path), path.stat().st_mtime_ns).search(query, limit)
