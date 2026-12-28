"""Regression tests for apply_patch path parsing and validation."""

from __future__ import annotations

from typing import cast

import pytest

from sagents.v2.contracts.errors import SageV2Error
from sagents.v2.contracts.items import JsonBlock
from sagents.v2.runtime.execution.sandbox import FileOperation, FileSystemPolicy
from sagents.v2.tool import ToolInvocation
from sagents.v2.tool.official.filesystem import (
    PatchHunkError,
    _apply_hunks,
    _parse_patch,
)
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
@pytest.mark.parametrize(
    "move_to",
    ["", "/etc/passwd", "../escape.txt", "sub/../../escape.txt"],
)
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
        listing = await plugin.executor.execute(
            call("list_dir", {"depth": 5}, index=4),
            CONTEXT,
        )
        entries = cast(JsonBlock, listing.content[0]).value["entries"]
        assert [entry["path"] for entry in entries] == [
            plugin.runtime.virtual_path("source.txt")
        ]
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
        with pytest.raises(FileNotFoundError):
            await plugin.executor.execute(
                call("file_read", {"file_path": "source.txt"}, index=4),
                CONTEXT,
            )
    finally:
        await plugin.runtime.release_run("run_1")


@pytest.mark.asyncio
async def test_apply_patch_move_to_same_logical_path_preserves_updated_file() -> None:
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
                        "*** Move to: ./source.txt\n"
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
            {"action": "update", "path": "source.txt", "move_to": "./source.txt"}
        ]
        updated = await plugin.executor.execute(
            call("file_read", {"file_path": "source.txt"}, index=3),
            CONTEXT,
        )
        assert cast(JsonBlock, updated.content[0]).value["content"].endswith("\tnew")
    finally:
        await plugin.runtime.release_run("run_1")


SETTINGS = """class Dev:
    host = "localhost"
    timeout = 30


class Prod:
    host = "example.com"
    timeout = 30
"""


def apply_update(original: str, body: str) -> str:
    patch = f"*** Begin Patch\n*** Update File: app.py\n{body}\n*** End Patch"
    return _apply_hunks(original, _parse_patch(patch)[0]["hunks"], "app.py")


@pytest.mark.parametrize(
    ("original", "body", "expected"),
    [
        pytest.param(
            SETTINGS,
            "@@ class Prod:\n-    timeout = 30\n+    timeout = 60",
            SETTINGS[:-3] + "60\n",
            id="anchor-selects-the-section",
        ),
        pytest.param(
            SETTINGS,
            "@@ class Prod:\n class Prod:\n-    host = \"example.com\"\n+    host = \"\"",
            SETTINGS.replace("example.com", ""),
            id="anchor-repeated-as-context",
        ),
        pytest.param(
            "class A:\n    def run():\n        go()\n"
            "class B:\n    def run():\n        go()\n",
            "@@ class B:\n@@ def run():\n-        go()\n+        stop()",
            "class A:\n    def run():\n        go()\n"
            "class B:\n    def run():\n        stop()\n",
            id="nested-anchors-without-indentation",
        ),
        pytest.param(
            "a\nx\nb\nx\n",
            "@@\n a\n-x\n+x\n+y\n@@\n-x\n+z",
            "a\nx\ny\nb\nz\n",
            id="next-hunk-starts-after-the-previous-one",
        ),
        pytest.param(
            "head\na\nb\n",
            "@@ head\n-a\n+A\n@@ head\n-b\n+B",
            "head\nA\nB\n",
            id="two-hunks-share-an-anchor",
        ),
        pytest.param(
            "x\ny\nx\n",
            "@@\n-x\n+z\n*** End of File",
            "x\ny\nz\n",
            id="end-of-file-marker",
        ),
        pytest.param(
            "a\nb\n",
            "@@ -1,2 +1,2 @@ section\n a\n-b\n+c",
            "a\nc\n",
            id="unified-diff-header-is-not-an-anchor",
        ),
    ],
)
def test_apply_hunks_edits_the_place_the_patch_names(
    original: str, body: str, expected: str
) -> None:
    assert apply_update(original, body) == expected


@pytest.mark.parametrize(
    ("original", "body", "message"),
    [
        pytest.param(
            SETTINGS,
            "@@\n-    timeout = 30\n+    timeout = 60",
            r"app\.py, hunk 1: .*matches 2 places \(lines 3, 8\)\. Add unchanged lines",
            id="ambiguous",
        ),
        pytest.param(
            SETTINGS,
            "@@ class Staging:\n-    timeout = 30\n+    timeout = 60",
            r"app\.py, hunk 1: the line '@@ class Staging:' was not found",
            id="missing-anchor",
        ),
        pytest.param(
            SETTINGS,
            "@@ class Prod:\n-    host = \"localhost\"\n+    host = \"\"",
            r"app\.py, hunk 1: .*context was not found from line 6 on",
            id="only-before-the-anchor",
        ),
        pytest.param(
            "a\nb\n",
            "@@\n-b\n+c\n@@\n-c\n+d",
            r"app\.py, hunk 2: .*context was not found from line 3 on",
            id="text-written-by-the-previous-hunk",
        ),
    ],
)
def test_apply_hunks_refuses_an_unclear_place(
    original: str, body: str, message: str
) -> None:
    with pytest.raises(PatchHunkError, match=message):
        apply_update(original, body)


@pytest.mark.parametrize(
    ("original", "body", "expected"),
    [
        pytest.param("a\r\nb\r\n", "@@\n-b\n+c\n+d", "a\r\nc\r\nd\r\n", id="crlf"),
        pytest.param("a\nb\r\nc\r\n", "@@\n-b\n+x", "a\nx\r\nc\r\n", id="mixed"),
        pytest.param("a\n\x0cb\nc\n", "@@\n-c\n+d", "a\n\x0cb\nd\n", id="form-feed"),
        pytest.param("a\nb", "@@\n-b\n+c", "a\nc", id="no-final-newline"),
        pytest.param("a\r\nb", "@@\n+c", "a\r\nb\r\nc", id="append-to-no-final-newline"),
        pytest.param("a\n", "@@\n-a", "", id="delete-every-line"),
    ],
)
def test_apply_hunks_keeps_line_endings(
    original: str, body: str, expected: str
) -> None:
    assert apply_update(original, body) == expected


@pytest.mark.asyncio
async def test_apply_patch_refusal_rolls_back_and_reports_not_applied() -> None:
    plugin = await ephemeral_plugin_for(
        FileSystemPolicy(allowed_operations=frozenset(FileOperation))
    )
    originals = {"first.txt": "one\r\n", "second.txt": "same\nsame\n"}
    try:
        for index, (path, content) in enumerate(originals.items(), start=1):
            await plugin.executor.execute(
                call("file_write", {"file_path": path, "content": content}, index=index),
                CONTEXT,
            )
        patch_call = call(
            "apply_patch",
            {
                "patch": (
                    "*** Begin Patch\n"
                    "*** Update File: first.txt\n"
                    "@@\n"
                    "-one\n"
                    "+two\n"
                    "*** Update File: second.txt\n"
                    "@@\n"
                    "-same\n"
                    "+changed\n"
                    "*** End Patch"
                )
            },
            index=3,
        )
        with pytest.raises(SageV2Error, match=r"second\.txt, hunk 1") as caught:
            await plugin.executor.execute(patch_call, CONTEXT)
        assert caught.value.info.safe_to_resume is True
        assert caught.value.info.metadata["side_effect_state"] == "not_applied"
        invocation = ToolInvocation(patch_call, CONTEXT)
        for path, content in originals.items():
            assert await plugin.runtime.read_text(path, invocation) == content
    finally:
        await plugin.runtime.release_run("run_1")


TWO_CLASSES = "class A:\n    pass\nclass B:\n    pass\n"


@pytest.mark.parametrize(
    ("anchor", "message"),
    [
        pytest.param("class A:", r"hunk 1: .*need an unchanged context line", id="existing-anchor"),
        pytest.param("class C:", r"'@@ class C:' was not found", id="missing-anchor"),
    ],
)
def test_apply_hunks_refuses_additions_under_a_named_anchor(
    anchor: str, message: str
) -> None:
    # An addition-only hunk has no context to place it; the old code ignored
    # the anchor and appended, which put "@@ class A:" additions inside B.
    with pytest.raises(PatchHunkError, match=message):
        apply_update(TWO_CLASSES, f"@@ {anchor}\n+    method = 1")


def test_apply_hunks_still_appends_additions_under_a_bare_hunk_marker() -> None:
    assert apply_update(TWO_CLASSES, "@@\n+x = 1") == TWO_CLASSES + "x = 1\n"


@pytest.mark.asyncio
async def test_apply_patch_validates_every_hunk_before_touching_the_workspace() -> None:
    plugin = await ephemeral_plugin_for(
        FileSystemPolicy(allowed_operations=frozenset(FileOperation))
    )
    try:
        for index, (path, content) in enumerate(
            {"tool.sh": "#!/bin/sh\n", "second.txt": "same\nsame\n"}.items(), start=1
        ):
            await plugin.executor.execute(
                call("file_write", {"file_path": path, "content": content}, index=index),
                CONTEXT,
            )
        mutations: list[str] = []
        for name in ("write_bytes", "write_text", "delete_file"):
            real = getattr(plugin.runtime, name)

            async def spy(*args, _real=real, _name=name, **kwargs):
                mutations.append(_name)
                return await _real(*args, **kwargs)

            setattr(plugin.runtime, name, spy)
        patch_call = call(
            "apply_patch",
            {
                "patch": (
                    "*** Begin Patch\n"
                    "*** Delete File: tool.sh\n"
                    "*** Add File: nested/dir/new.txt\n"
                    "+new\n"
                    "*** Update File: second.txt\n"
                    "@@\n"
                    "-same\n"
                    "+changed\n"
                    "*** End Patch"
                )
            },
            index=3,
        )
        with pytest.raises(SageV2Error, match=r"second\.txt, hunk 1") as caught:
            await plugin.executor.execute(patch_call, CONTEXT)
        assert caught.value.info.metadata["side_effect_state"] == "not_applied"
        assert mutations == []
        invocation = ToolInvocation(patch_call, CONTEXT)
        assert await plugin.runtime.exists("tool.sh", invocation)
        assert not await plugin.runtime.exists("nested", invocation)
    finally:
        await plugin.runtime.release_run("run_1")
