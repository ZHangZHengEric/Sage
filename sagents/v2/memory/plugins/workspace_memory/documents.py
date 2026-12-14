TEXT_SUFFIXES = frozenset({
    ".md", ".txt", ".rst", ".log", ".py", ".js", ".jsx", ".ts", ".tsx", ".json",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".sql", ".html", ".css", ".scss",
    ".go", ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".sh", ".bash",
    ".zsh", ".xml", ".csv", ".tsv", ".vue", ".svelte", ".rb", ".php", ".swift",
})
TEXT_NAMES = frozenset({"readme", "dockerfile", "makefile", "license"})
EXCLUDED_DIRS = ("node_modules", "__pycache__", "venv", "dist", "build", "vendor", "coverage",
                 "bower_components", "Pods", "site-packages", "DerivedData", "target")


def chunks(text):
    """Keep line provenance, including files with a single very long line."""
    if not text:
        yield 1, 1, ""
        return
    parts, size, start = [], 0, 1
    end = 1
    for line_number, line in enumerate(text.splitlines(), 1):
        for offset in range(0, max(1, len(line)), 2000):
            part = line[offset:offset + 2000]
            if parts and (size + len(part) + 1 > 2000 or line_number - start >= 40):
                yield start, end, "\n".join(parts)
                parts, size = [], 0
            if not parts:
                start = line_number
            parts.append(part)
            size += len(part) + 1
            end = line_number
    if parts:
        yield start, end, "\n".join(parts)


def eligible(relative):
    return (
        "\\" not in relative.as_posix()
        and len(relative.parts) <= 65
        and not any(part.startswith(".") for part in relative.parts)
        and not any(part in EXCLUDED_DIRS for part in relative.parts[:-1])
        and (relative.suffix.lower() in TEXT_SUFFIXES or relative.name.lower() in TEXT_NAMES)
    )
