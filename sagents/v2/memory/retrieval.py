"""Tokens shared by long-term SQLite memory indexing and lookup."""

import re
from unicodedata import normalize

_PARTS = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+(?:[._-][^\W_\u3400-\u9fff]+)*")


def terms(text: str, *, index: bool = False):
    """Keep adjacent Chinese characters together and identifiers indivisible."""
    for part in _PARTS.findall(normalize("NFKC", text).casefold()):
        if "\u3400" <= part[0] <= "\u9fff":
            if index or len(part) == 1:
                yield from part
            for i in range(len(part) - 1):
                yield part[i:i + 2]
        elif any(char.isdigit() for char in part):
            # Encode punctuation so FTS5 cannot split a ticket or version number.
            yield "0x" + part.encode().hex()
        else:
            yield from re.split(r"[._-]", part)
