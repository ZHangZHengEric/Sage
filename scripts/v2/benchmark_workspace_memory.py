"""Run from the repository root with python -m scripts.v2.benchmark_workspace_memory."""

import argparse
import asyncio
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from app.v2.server.memory.workspace_indexes import WorkspaceIndexes
from app.v2.server.storage.paths import prepare_server_v2_storage
from sagents.v2.memory.plugins.recall_direct import DirectMemoryRecallQueryGenerator
from sagents.v2.memory.plugins.workspace_memory import WorkspaceMemoryToolPlugin
from sagents.v2.memory.plugins.workspace_memory.documents import EXCLUDED_DIRS
from sagents.v2.memory.plugins.workspace_memory.worker import text_name
from sagents.v2.runtime.execution.sandbox.plugins.local.support import files
from tests.sagents.v2.test_official_tool_provider_matrix import plugin_for
from tests.sagents.v2.test_workspace_memory_scan import invocation


def populate(root, scale):
    # A synthetic mix matching the approximate mean file count, dependency
    # fraction and logical bytes in the December WithYI workspace inventory.
    total = 0
    for i in range(1000 * scale):
        path = root / ("notes", "health", "projects", "memory")[i % 4] / f"group{i % 23}" / f"item{i}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        line = ("睡眠记录 晨跑 步数 心率 饮食", "项目会议 蓝绿发布 进度 待办",
                "日常笔记 旅行计划 咖啡 偏好", "system design review deployment timeline")[i % 4]
        total += path.write_bytes((f"# reference{i}\n" + (line + f" week{i % 52}\n") * (20 + i % 256)).encode())
    for i in range(1072 * scale):
        path = root / "node_modules" / str(i % 64) / f"source{i}.js"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("dependency")
    for i in range(73 * scale):
        with (root / f"attachment{i}.jpg").open("wb") as stream:
            stream.truncate((205_000_000 * scale - total) // (73 * scale))
    return total


def summary(values):
    values = sorted(values)
    return {key: round(1000 * values[math.ceil(q * len(values)) - 1], 4)
            for key, q in (("p50", .5), ("p95", .95), ("max", 1))}


async def benchmark(directory, scale):
    paths = prepare_server_v2_storage(directory)
    root = paths.workspace_dir("test-user", "agent")
    output = {"files": 2145 * scale, "document_bytes": populate(root, scale)}
    for name, options in (("unpruned", {}), ("pruned", {"excluded_dirs": EXCLUDED_DIRS, "filenames": text_name})):
        samples = []
        for _ in range(10):
            start = perf_counter()
            entries = files.scan(root, Path("."), **{"max_entries": 100000, "excluded_dirs": (), **options})
            samples.append(perf_counter() - start)
        output[name] = {"entries": len(entries), "ms": summary(samples)}
    manager = WorkspaceIndexes(paths)
    runtime = (await plugin_for(root)).runtime
    runtime.sandbox.workspace_indexes = manager
    start = perf_counter()
    plugin = WorkspaceMemoryToolPlugin(runtime)
    index = plugin.tools.index
    worker = index.worker
    try:
        await asyncio.wait_for(worker.ready.wait(), 120)
        output["initial_build_ms"] = round((perf_counter() - start) * 1000, 2)
        assert worker.reads == 1000 * scale
        before = worker.scans, worker.reads
        generator = DirectMemoryRecallQueryGenerator()
        queries, direct, writes = [], [], []
        call = invocation()
        for i in range(200):
            term = ("睡眠记录 心率", "旅行计划", f"reference{i}", "deployment timeline", "项目进度 待办")[i % 5]
            start = perf_counter()
            query = await generator.generate(term, run_id="run_1")
            direct.append(perf_counter() - start)
            start = perf_counter()
            hits, info = await index.search(query, 5, call)
            queries.append(perf_counter() - start)
            assert hits and info["indexed_files"] == 1000 * scale
        output["queries"] = len(queries)
        output["warm_index_with_authorization_ms"] = summary(queries)
        output["direct_keyword_ms"] = summary(direct)
        output["extra_scans"] = worker.scans - before[0]
        output["extra_body_reads"] = worker.reads - before[1]
        assert (worker.scans, worker.reads) == before
        for i in range(20):
            word = f"newdecision{i}"
            await runtime.write_text("notes/new.md", word, call)
            start = perf_counter()
            async with asyncio.timeout(5):
                while not (await index.search(word, 5, call))[0]:
                    await asyncio.sleep(.01)
            writes.append(perf_counter() - start)
        output["writes"] = len(writes)
        output["committed_to_visible_ms"] = summary(writes)
        output["update_scans"] = worker.scans - before[0]
        output["update_body_reads"] = worker.reads - before[1]
        print(json.dumps(output, indent=2))
    finally:
        await plugin.close()
        await manager.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale", type=int, choices=range(1, 10), default=1)
    with TemporaryDirectory() as directory:
        asyncio.run(benchmark(Path(directory), parser.parse_args().scale))
