"""Text preprocessing for BM25 memory indexes."""

import re


_SEPARATORS = re.compile(r"[^\w\s\u4e00-\u9fff]")
_HAN = re.compile(r"[\u4e00-\u9fff]")
_LATIN = re.compile(r"[a-z]+")


def tokenize_bm25(text: str) -> list[str]:
    normalized = _SEPARATORS.sub(" ", text.lower())
    words = normalized.split()
    if normalized.isascii() or _HAN.search(normalized) is None:
        return [word for word in words if len(word) > 1]
    tokens: list[str] = []
    for word in words:
        han = _HAN.findall(word)
        if han:
            tokens.extend(han)
            tokens.extend(_LATIN.findall(word))
        elif len(word) > 1:
            tokens.append(word)
    return tokens
