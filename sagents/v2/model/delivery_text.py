"""Remove DeepSeek tool protocol accidentally returned as delivery text."""

import re

_DSML = r"[|｜]\s*[|｜]\s*DSML\s*[|｜]\s*[|｜]"
_DSML_CALLS = re.compile(
    rf"<\s*{_DSML}\s*(calls|tool_calls)\s*>.*?<\s*/\s*{_DSML}\s*\1\s*>",
    re.DOTALL,
)
_DSML_TAG = re.compile(
    rf"<\s*/?\s*{_DSML}\s*(?:calls|tool_calls|invoke|parameter)\b"
)


def clean_delivery_text(text: str) -> str:
    cleaned = _DSML_CALLS.sub("", text)
    if marker := _DSML_TAG.search(cleaned):
        cleaned = cleaned[:marker.start()]
    return cleaned.strip() if cleaned != text else text
