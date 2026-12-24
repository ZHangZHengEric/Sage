"""Regression tests for apply_patch path parsing and validation."""

from __future__ import annotations

from typing import cast

import pytest

from sagents.v2.contracts.items import JsonBlock
from sagents.v2.runtime.execution.sandbox import FileOperation, FileSystemPolicy
from sagents.v2.tool.official.filesystem import _parse_patch
from tests.sagents.v2.test_official_tool_provider_matrix import (
    CONTEXT,
    call,
    ephemeral_plugin_for,
)


@pytest.mark.parametrize(
    "move_to",
    [
        "",
        "/etc/passwd",
        "../outside.txt",
        "sub/../../escape.txt",
    ],
)
def test_parse_patch_rejects_non_relative_or_empty_move_to(move_to: str) -> None:
    patch = (
        "*** Begin Patch\n"
        "*** Update File: source.txt\n"
        f"*** Move to: {move_to}\n"
        "@@\n"
        "-old\n"
        "+new\n"
        "*** End Patch"
    )
    with pytest.raises(ValueError, match="workspace-relative"):
        _parse_patch(patch)


@pytest.mark.asyncio
@pytest.mark.parametrize("move_to", ["", "../escape.txt"])
async def test_apply_patch_rejects_invalid_move_to_without_modifying_workspace(
    move_to: str,
) -> None:
    plugin = await ephemeral_plugin_for(
        FileSystemPolicy(allowed_operations=frozenset(FileOperation))
    )
    try:
        await plugin.executor.execute(
            call("file_write", {"file_path": "source.txt", "content": "old\n"}, index=1),
            CONTEXT,
        )
        with pytest.raises(ValueError, match="workspace-relative"):
            await plugin.executor.execute(
                call(
                    "apply_patch",
                    {
                        "patch": (
                            "*** Begin Patch\n"
                            "*** Update File: source.txt\n"
                            f"*** Move to: {move_to}\n"
                            "@@\n"
                            "-old\n"
                            "+new\n"
                            "*** End Patch"
                        )
                    },
                    index=2,
                ),
                CONTEXT,
            )
        read_back = await plugin.executor.execute(
            call("file_read", {"file_path": "source.txt"}, index=3),
            CONTEXT,
        )
        assert cast(JsonBlock, read_back.content[0]).value["content"].endswith("\told")
    finally:
        await plugin.runtime.release_run("run_1")


@pytest.mark.asyncio
async def test_apply_patch_allows_workspace_relative_move_to() -> None:
    plugin = await ephemeral_plugin_for(
        FileSystemPolicy(allowed_operations=frozenset(FileOperation))
    )
    try:
        await plugin.executor.execute(
            call("file_write", {"file_path": "source.txt", "content": "old\n"}, index=1),
            CONTEXT,
        )
        result = await plugin.executor.execute(
            call(
                "apply_patch",
                {
                    "patch": (
                        "*** Begin Patch\n"
                        "*** Update File: source.txt\n"
                        "*** Move to: renamed/dest.txt\n"
                        "@@\n"
                        "-old\n"
                        "+new\n"
                        "*** End Patch"
                    )
                },
                index=2,
            ),
            CONTEXT,
        )
        assert cast(JsonBlock, result.content[0]).value["changes"] == [
            {"action": "update", "path": "source.txt", "move_to": "renamed/dest.txt"}
        ]
        moved = await plugin.executor.execute(
            call("file_read", {"file_path": "renamed/dest.txt"}, index=3),
            CONTEXT,
        )
        assert cast(JsonBlock, moved.content[0]).value["content"].endswith("\tnew")
    finally:
        await plugin.runtime.release_run("run_1")
