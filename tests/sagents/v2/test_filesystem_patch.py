"""Regression tests for apply_patch path parsing and validation."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error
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
    plugin_for,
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
        pytest.param(
            "-1,0 +2 @@", r"hunk 1: .*need an unchanged context", id="position-header"
        ),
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


def patch_call(*sections: str, index: int = 1):
    body = "\n".join(("*** Begin Patch", *sections, "*** End Patch"))
    return call("apply_patch", {"patch": body}, index=index)


def workspace_state(root: Path) -> dict[str, tuple[int, ...]]:
    """Identity, permissions and times of everything in the workspace."""

    paths = [root, *root.rglob("*")]
    return {
        str(path.relative_to(root)): (
            info.st_ino,
            info.st_mode,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )
        for path in paths
        for info in [path.lstat()]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first",
    [
        pytest.param("*** Delete File: run.sh", id="deleted-executable"),
        pytest.param("*** Add File: new/deep/file.txt\n+x", id="new-nested-file"),
        pytest.param(
            "*** Update File: run.sh\n*** Move to: bin/run.sh\n@@\n-echo 1\n+echo 2",
            id="moved-executable",
        ),
        pytest.param("*** Update File: run.sh\n@@\n-echo 1\n+echo 2", id="update"),
    ],
)
@pytest.mark.parametrize(
    ("second", "message"),
    [
        pytest.param(
            "*** Update File: b.txt\n@@\n-same\n+x", r"b\.txt, hunk 1", id="hunk"
        ),
        pytest.param("*** Add File: b.txt\n+x", r"b\.txt", id="existing-file"),
        pytest.param("*** Delete File: gone.txt", r"gone\.txt", id="missing-file"),
    ],
)
async def test_refused_patch_changes_nothing_in_the_local_workspace(
    tmp_path: Path, first: str, second: str, message: str
) -> None:
    (tmp_path / "run.sh").write_text("echo 1\n")
    (tmp_path / "run.sh").chmod(0o755)
    (tmp_path / "b.txt").write_text("same\nsame\n")
    plugin = await plugin_for(tmp_path)
    before = workspace_state(tmp_path)

    with pytest.raises(SageV2Error, match=message) as caught:
        await plugin.executor.execute(patch_call(first, second), CONTEXT)

    assert caught.value.info.metadata["side_effect_state"] == "not_applied"
    assert workspace_state(tmp_path) == before


@pytest.mark.asyncio
async def test_operations_on_the_same_file_build_on_each_other(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\n")
    (tmp_path / "old.txt").write_text("old\n")
    (tmp_path / "config").write_text("one\n")
    plugin = await plugin_for(tmp_path)

    await plugin.executor.execute(
        patch_call(
            "*** Update File: a.txt\n@@\n-one\n+two",
            "*** Update File: a.txt\n*** Move to: b.txt\n@@\n-two\n+three",
            "*** Delete File: old.txt",
            "*** Add File: old.txt\n+new",
            "*** Delete File: config",
            "*** Add File: config/main.txt\n+one",
        ),
        CONTEXT,
    )

    assert not (tmp_path / "a.txt").exists()
    assert (tmp_path / "b.txt").read_text() == "three\n"
    assert (tmp_path / "old.txt").read_text() == "new\n"
    assert (tmp_path / "config" / "main.txt").read_text() == "one\n"


async def workspace_with(kind: str, root: Path, files: dict[str, str]):
    """A plugin on either sandbox, with a reader and a writer for "someone else"."""

    if kind == "local":
        plugin = await plugin_for(root)
        for name, content in files.items():
            (root / name).write_text(content)

        def read(name: str) -> str | None:
            path = root / name
            return path.read_text() if path.exists() else None

        def edit(name: str, content: str) -> None:
            (root / name).write_text(content)

        return plugin, read, edit

    plugin = await ephemeral_plugin_for(
        FileSystemPolicy(allowed_operations=frozenset(FileOperation))
    )
    for index, (name, content) in enumerate(files.items(), start=10):
        await plugin.executor.execute(
            call("file_write", {"file_path": name, "content": content}, index=index),
            CONTEXT,
        )
    filesystem = plugin.runtime.sandbox.filesystem
    row = filesystem._provider._row(filesystem._sandbox_id)

    def read(name: str) -> str | None:
        content = row.files.get(plugin.runtime.virtual_path(name))
        return None if content is None else content.decode()

    def edit(name: str, content: str) -> None:
        row.files[plugin.runtime.virtual_path(name)] = content.encode()

    return plugin, read, edit


def before_first(plugin, method: str, name: str, action) -> None:
    """Run an action just before the sandbox first reads or writes a file."""

    filesystem = plugin.runtime.sandbox.filesystem
    original = getattr(filesystem, method)

    async def wrapped(path, *args, **kwargs):
        if path.endswith(name):
            setattr(filesystem, method, original)
            action()
        return await original(path, *args, **kwargs)

    setattr(filesystem, method, wrapped)


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", ["local", "in-memory"])
@pytest.mark.parametrize(
    "operation",
    [
        pytest.param("*** Update File: a.txt\n@@\n-key=1\n+key=2", id="update"),
        pytest.param("*** Delete File: a.txt", id="delete"),
        pytest.param(
            "*** Update File: a.txt\n*** Move to: c.txt\n@@\n-key=1\n+key=2", id="move"
        ),
    ],
)
async def test_edit_made_while_the_patch_is_checked_is_kept(
    tmp_path: Path, sandbox: str, operation: str
) -> None:
    plugin, read, edit = await workspace_with(
        sandbox, tmp_path, {"a.txt": "key=1\n", "b.txt": "other\n"}
    )
    before_first(
        plugin,
        "read_bytes",
        "b.txt",
        lambda: edit("a.txt", "key=1\nexternal edit\n"),
    )

    with pytest.raises(SageV2Error, match="a.txt changed after the patch") as caught:
        await plugin.executor.execute(
            patch_call(operation, "*** Update File: b.txt\n@@\n-other\n+changed"),
            CONTEXT,
        )

    assert caught.value.info.metadata["side_effect_state"] == "not_applied"
    assert read("a.txt") == "key=1\nexternal edit\n"
    assert read("b.txt") == "other\n"
    assert read("c.txt") is None


def after_read(plugin, name: str, count: int, action) -> None:
    """Run an action right after the sandbox has read a file `count` times."""

    filesystem = plugin.runtime.sandbox.filesystem
    original = filesystem.read_bytes
    reads = 0

    async def wrapped(path, *args, **kwargs):
        nonlocal reads
        content = await original(path, *args, **kwargs)
        if path.endswith(name):
            reads += 1
            if reads == count:
                action()
        return content

    filesystem.read_bytes = wrapped


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", ["local", "in-memory"])
@pytest.mark.parametrize(
    "reads",
    [
        pytest.param(1, id="while-checking"),
        pytest.param(2, id="before-the-source-is-deleted"),
    ],
)
async def test_move_keeps_its_source_when_the_destination_was_edited(
    tmp_path: Path, sandbox: str, reads: int
) -> None:
    # The destination already holds the planned text, so it is never written.
    plugin, read, edit = await workspace_with(
        sandbox, tmp_path, {"a.txt": "one\n", "b.txt": "two\n"}
    )
    after_read(plugin, "b.txt", reads, lambda: edit("b.txt", "external edit\n"))

    with pytest.raises(SageV2Error, match="b.txt changed after the patch") as caught:
        await plugin.executor.execute(
            patch_call("*** Update File: a.txt\n*** Move to: b.txt\n@@\n-one\n+two"),
            CONTEXT,
        )

    assert caught.value.info.metadata["side_effect_state"] == "not_applied"
    assert read("a.txt") == "one\n"
    assert read("b.txt") == "external edit\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", ["local", "in-memory"])
async def test_chained_move_keeps_its_source_when_the_written_file_was_edited(
    tmp_path: Path, sandbox: str
) -> None:
    plugin, read, edit = await workspace_with(sandbox, tmp_path, {"a.txt": "one\n"})
    runtime = plugin.runtime
    write_bytes = runtime.write_bytes

    async def write_then_edit(path, *args, **kwargs):
        result = await write_bytes(path, *args, **kwargs)
        edit("c.txt", "external edit\n")
        return result

    runtime.write_bytes = write_then_edit

    with pytest.raises(SageV2Error, match="c.txt changed after the patch") as caught:
        await plugin.executor.execute(
            patch_call(
                "*** Update File: a.txt\n*** Move to: b.txt\n@@\n-one\n+two",
                "*** Update File: b.txt\n*** Move to: c.txt\n@@\n-two\n+three",
            ),
            CONTEXT,
        )

    assert caught.value.info.metadata["side_effect_state"] == "unknown"
    assert read("a.txt") == "one\n"
    assert read("b.txt") is None
    assert read("c.txt") == "external edit\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", ["local", "in-memory"])
@pytest.mark.parametrize(
    "left",
    [
        pytest.param("external edit\n", id="other-text"),
        # These look like a write of ours that stopped, but can be an edit too.
        pytest.param("", id="empty"),
        pytest.param("tw", id="start-of-the-new-text"),
        pytest.param("two\n", id="the-new-text"),
    ],
)
async def test_failed_write_leaves_its_file_as_it_is(
    tmp_path: Path, sandbox: str, left: str
) -> None:
    plugin, read, edit = await workspace_with(
        sandbox, tmp_path, {"a.txt": "one\n", "b.txt": "one\n"}
    )

    def fail() -> None:
        edit("b.txt", left)
        raise OSError("disk error")

    before_first(plugin, "write_bytes", "b.txt", fail)

    with pytest.raises(OSError, match="disk error"):
        await plugin.executor.execute(
            patch_call(
                "*** Update File: a.txt\n@@\n-one\n+two",
                "*** Update File: b.txt\n@@\n-one\n+two",
            ),
            CONTEXT,
        )

    assert read("a.txt") == "one\n"
    assert read("b.txt") == left


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", ["local", "in-memory"])
@pytest.mark.parametrize(
    ("deleted", "left", "source", "destination"),
    [
        pytest.param(True, None, "one\n", None, id="deleted"),
        pytest.param(False, None, "one\n", None, id="not-deleted"),
        # Someone else took the name, so the destination keeps the moved text.
        pytest.param(True, "external edit\n", "external edit\n", "two\n", id="replaced"),
    ],
)
async def test_failed_delete_never_loses_the_moved_text(
    tmp_path: Path,
    sandbox: str,
    deleted: bool,
    left: str | None,
    source: str,
    destination: str | None,
) -> None:
    plugin, read, edit = await workspace_with(sandbox, tmp_path, {"a.txt": "one\n"})
    filesystem = plugin.runtime.sandbox.filesystem
    delete = filesystem.delete

    async def failing(path, *args, **kwargs):
        filesystem.delete = delete
        if deleted:
            await delete(path, *args, **kwargs)
        if left is not None:
            edit("a.txt", left)
        raise OSError("disk error")

    filesystem.delete = failing

    with pytest.raises(OSError, match="disk error"):
        await plugin.executor.execute(
            patch_call("*** Update File: a.txt\n*** Move to: b.txt\n@@\n-one\n+two"),
            CONTEXT,
        )

    assert read("a.txt") == source
    assert read("b.txt") == destination


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", ["local", "in-memory"])
@pytest.mark.parametrize("edited", [("b.txt",), ("a.txt", "b.txt")])
async def test_edit_made_while_the_patch_is_written_is_kept(
    tmp_path: Path, sandbox: str, edited: tuple[str, ...]
) -> None:
    plugin, read, edit = await workspace_with(
        sandbox, tmp_path, {"a.txt": "one\n", "b.txt": "one\n"}
    )
    runtime = plugin.runtime
    write_bytes = runtime.write_bytes

    async def write_then_edit(path, *args, **kwargs):
        result = await write_bytes(path, *args, **kwargs)
        runtime.write_bytes = write_bytes
        for name in edited:
            edit(name, "someone else\n")
        return result

    runtime.write_bytes = write_then_edit

    with pytest.raises(SageV2Error, match="b.txt changed after the patch") as caught:
        await plugin.executor.execute(
            patch_call(
                "*** Update File: a.txt\n@@\n-one\n+two",
                "*** Update File: b.txt\n@@\n-one\n+two",
            ),
            CONTEXT,
        )

    assert caught.value.info.metadata["side_effect_state"] == "unknown"
    assert caught.value.info.safe_to_resume is False
    assert read("a.txt") == ("someone else\n" if "a.txt" in edited else "one\n")
    assert read("b.txt") == "someone else\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        pytest.param("*** Update File: a.txt\n@@\n-one\n+two", id="update"),
        pytest.param("*** Add File: n.txt\n+x", id="add"),
    ],
)
async def test_edit_made_right_before_a_local_write_is_kept(
    tmp_path: Path, operation: str
) -> None:
    (tmp_path / "a.txt").write_text("one\n")
    name = "n.txt" if "n.txt" in operation else "a.txt"
    plugin = await plugin_for(tmp_path)
    before_first(
        plugin,
        "write_bytes",
        name,
        lambda: (tmp_path / name).write_text("someone else\n"),
    )

    with pytest.raises((SageV2Error, FileExistsError)):
        await plugin.executor.execute(patch_call(operation), CONTEXT)

    assert (tmp_path / name).read_text() == "someone else\n"


@pytest.mark.asyncio
async def test_failed_patch_keeps_moved_text_when_the_source_cannot_come_back(
    tmp_path: Path,
) -> None:
    (tmp_path / "p").write_text("one\n")
    (tmp_path / "b.txt").write_text("one\n")
    plugin = await plugin_for(tmp_path)

    def fail() -> None:
        raise OSError("disk error")

    before_first(plugin, "write_bytes", "b.txt", fail)

    # The new directory p stays, so the file p cannot be written again.
    with pytest.raises(OSError):
        await plugin.executor.execute(
            patch_call(
                "*** Update File: p\n*** Move to: q\n@@\n-one\n+two",
                "*** Add File: p/x.txt\n+x",
                "*** Update File: b.txt\n@@\n-one\n+two",
            ),
            CONTEXT,
        )

    assert (tmp_path / "q").read_text() == "two\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sections",
    [
        pytest.param(
            ("*** Update File: p\n*** Move to: p/x.txt\n@@\n-one\n+two",), id="direct"
        ),
        pytest.param(
            (
                "*** Update File: p\n*** Move to: q\n@@\n-one\n+two",
                "*** Update File: q\n*** Move to: p/x.txt\n@@\n-two\n+three",
            ),
            id="chained",
        ),
    ],
)
async def test_move_into_a_directory_of_its_own_name_is_refused(
    tmp_path: Path, sections: tuple[str, ...]
) -> None:
    (tmp_path / "p").write_text("one\n")
    plugin = await plugin_for(tmp_path)

    with pytest.raises(SageV2Error, match="a directory of its own name") as caught:
        await plugin.executor.execute(patch_call(*sections), CONTEXT)

    assert caught.value.info.metadata["side_effect_state"] == "not_applied"
    assert (tmp_path / "p").read_text() == "one\n"


@pytest.mark.asyncio
async def test_failed_rollback_is_not_reported_as_not_applied(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\n")
    (tmp_path / "b.txt").write_text("one\n")
    plugin = await plugin_for(tmp_path)

    def lose_the_sandbox() -> None:
        async def lost(path, content, **kwargs):
            raise SageV2Error(
                RuntimeErrorInfo(
                    code="sandbox.unavailable",
                    category=ErrorCategory.POLICY_DENIED,
                    message="sandbox is not ready",
                )
            )

        plugin.runtime.sandbox.filesystem.write_bytes = lost
        raise OSError("disk error")

    before_first(plugin, "write_bytes", "b.txt", lose_the_sandbox)

    with pytest.raises(SageV2Error, match="sandbox is not ready") as caught:
        await plugin.executor.execute(
            patch_call(
                "*** Update File: a.txt\n@@\n-one\n+two",
                "*** Update File: b.txt\n@@\n-one\n+two",
            ),
            CONTEXT,
        )

    assert caught.value.info.metadata["side_effect_state"] == "unknown"
    assert caught.value.info.safe_to_resume is False
