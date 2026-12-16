"""Run-local BM25 index for deferred tool discovery."""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter

from sagents.v2.tool.contracts import ToolDefinition
from sagents.v2.tool.plugins._shared.selection import _terms


def catalog_signature(tools: tuple[ToolDefinition, ...]) -> str:
    data = [(tool.name, tool.description, tool.input_schema) for tool in tools]
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode()).hexdigest()


def schema_text(schema: dict) -> str:
    if not isinstance(schema, dict):
        return ""
    parts = [schema.get("description", "")]
    for name, child in (schema.get("properties") or {}).items():
        parts.extend((name, schema_text(child)))
    items = schema.get("items")
    if isinstance(items, dict):
        parts.append(schema_text(items))
    for key in ("anyOf", "oneOf", "allOf"):
        parts.extend(schema_text(child) for child in schema.get(key, ()) if isinstance(child, dict))
    return " ".join(parts)


class ToolSearchIndex:
    def __init__(self, tools: tuple[ToolDefinition, ...], signature: str) -> None:
        self.signature = signature
        self.tools = tools
        self.by_name = {tool.name: tool for tool in tools}
        self.names = tuple(_terms(tool.name.replace("_", " ")) for tool in tools)
        self.documents = tuple(
            names + _terms(tool.description) + _terms(schema_text(tool.input_schema))
            for tool, names in zip(tools, self.names, strict=True)
        )
        frequency = Counter(term for document in self.documents for term in document)
        self.idf = {term: math.log(1 + (len(tools) - count + 0.5) / (count + 0.5))
                    for term, count in frequency.items()}
        average = sum(sum(document.values()) for document in self.documents) / max(1, len(tools))
        self.length_factors = tuple(
            1.2 * (0.25 + 0.75 * max(1, sum(document.values())) / max(1, average))
            for document in self.documents
        )

    def search(
        self, query: str, limit: int, visible: frozenset[str],
    ) -> tuple[tuple[ToolDefinition, ...], bool]:
        exact = self.by_name.get(query)
        if exact is not None:
            return (exact,), False
        query_terms = _terms(query)
        scores = []
        for tool, document, names, length in zip(
            self.tools, self.documents, self.names, self.length_factors, strict=True,
        ):
            score = 0.0
            for term, count in query_terms.items():
                frequency = document.get(term, 0)
                if frequency:
                    score += count * self.idf[term] * frequency * 2.2 / (frequency + length)
                    if term in names:
                        score += 2.5 * count
            if score > 0:
                scores.append((score, tool))
        scores.sort(key=lambda hit: (hit[1].name in visible, -hit[0], hit[1].name))
        return tuple(tool for _, tool in scores[:limit]), len(scores) > limit


def search_catalog(tools, cached, query, limit, visible):
    signature = catalog_signature(tools)
    index = cached if cached is not None and cached.signature == signature else ToolSearchIndex(tools, signature)
    matches, truncated = index.search(query, limit, visible)
    return index, matches, truncated
