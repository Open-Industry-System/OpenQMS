def _bigrams(value: str) -> set[str]:
    return {value[i:i + 2] for i in range(len(value) - 1)}


class SimilarityQuery:
    """Normalize and tokenize the query only once per candidate set."""

    def __init__(self, query: str):
        self.value = query.lower().strip()
        self.pairs = _bigrams(self.value)

    def score(self, candidate: str) -> tuple[float, str]:
        c = candidate.lower().strip()
        if not self.value or not c:
            return 0.0, "text_similarity"
        if self.value in c or c in self.value:
            return 0.75, "substring_match"
        pairs = _bigrams(c)
        if not self.pairs or not pairs:
            return 0.0, "text_similarity"
        overlap = len(self.pairs & pairs)
        return overlap / (len(self.pairs) + len(pairs) - overlap), "text_similarity"


def compute_similarity(query: str, candidate: str) -> tuple[float, str]:
    return SimilarityQuery(query).score(candidate)
