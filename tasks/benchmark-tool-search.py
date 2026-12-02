import asyncio
import gc
import json
import statistics
import sys
import time
import tracemalloc

sys.path.insert(0, sys.argv[1])
from sagents.v2.tool.contracts import ToolDefinition
from sagents.v2.tool.plugins.discovery import ToolDiscoveryProvider
from sagents.v2.tool.plugins.selection_search import SearchToolSelectionPolicy
from sagents.v2.tool.selection import ToolSearchRequest


def serialized(tools):
    return json.dumps([{"name": tool.name, "description": tool.description,
                        "parameters": tool.input_schema} for tool in tools],
                      ensure_ascii=False, separators=(",", ":")).encode()


async def main():
    rows = []
    for count in (100, 1000, 5000):
        tools = tuple(ToolDefinition(
            name=f"report_tool_{index:05d}",
            description="create scheduled automation" if index == count-1 else "query dataset records",
            input_schema={"type": "object", "properties": {
                f"field_{field}": {"type": "string", "description": "record selection filter " * 12}
                for field in range(5)
            }},
        ) for index in range(count))
        policy = SearchToolSelectionPolicy()
        async def catalog(run_id):
            return tools
        provider = ToolDiscoveryProvider(policy, catalog)
        request = ToolSearchRequest(run_id="benchmark", tools=tools, query="scheduled automation")
        start = time.perf_counter()
        result = await policy.search(request)
        cold = (time.perf_counter()-start)*1000
        assert result.tools[0].name == tools[-1].name
        durations = []
        for _ in range(30):
            start = time.perf_counter()
            await policy.search(request)
            durations.append((time.perf_counter()-start)*1000)
        await provider.release_run("benchmark")
        gc.collect()
        tracemalloc.start()
        await policy.search(request)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        rows.append({
            "tools": count, "cold_ms": round(cold, 3),
            "warm_p50_ms": round(statistics.median(durations), 3),
            "warm_p95_ms": round(sorted(durations)[28], 3),
            "index_peak_mib": round(peak/1024/1024, 3),
            "all_tool_definitions_bytes": len(serialized(tools)),
            "initial_definitions_bytes": len(serialized(provider.definitions)),
            "initial_deferred_definitions": 0,
        })
        await provider.release_run("benchmark")
    print(json.dumps({"scenario": "synthetic local catalog; warm timings include signature validation",
                      "rows": rows}, indent=2))


asyncio.run(main())
