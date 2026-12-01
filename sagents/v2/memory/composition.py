"""Validate opt-in memory ownership without changing legacy compositions."""
def validate_memory_composition(runtime, agents):
    engines = runtime.selections("memory.engine")
    profiles = [s for s in runtime.selections("context.segment-provider") if s.plugin == "sage.context.memory-profile"]
    tools = [s for s in runtime.selections("tool.provider") if s.plugin == "sage.memory.tools.semantic"]
    if (profiles or tools) and not engines:
        raise ValueError("structured memory context/tools require memory.engine")
    if tools and any(s.plugin == "sage.tool.official" for s in runtime.selections("tool.provider")):
        raise ValueError("select the semantic tool bundle instead of sage.tool.official")
    if len(profiles) > 1:
        raise ValueError("duplicate memory context ownership")
    if engines:
        if len(engines) != 1:
            raise ValueError("select exactly one memory engine")
        if any(a.memory.auto_write for a in agents.values()) and not runtime.selections("memory.source-feed"):
            raise ValueError("semantic auto-write requires an authorized memory.source-feed for recovery")
        if any(a.memory.recall and "search_memory" in a.tools for a in agents.values()) and not tools:
            raise ValueError("structured memory search requires the semantic tool bundle")
