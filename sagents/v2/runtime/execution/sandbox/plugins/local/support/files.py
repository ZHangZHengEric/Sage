"""Descriptor-relative local I/O; never follow a mutable workspace symlink."""

import fnmatch
import hashlib
import os
import posixpath
import re
import stat
from contextlib import contextmanager
from pathlib import PurePosixPath
from time import monotonic


_SCAN_MAX_ENTRIES = 50_000
_SCAN_TIMEOUT_SECONDS = 5


@contextmanager
def parent_fd(root, relative, *, create=False, uid=None, gid=None):
    parts = relative.parts
    if not parts or any(part in {"..", ""} for part in parts):
        raise PermissionError("invalid file path")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                    if uid is not None and os.geteuid() == 0:
                        os.chown(part, uid, gid if gid is not None else -1, dir_fd=fd, follow_symlinks=False)
                except FileExistsError:
                    pass
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
            )
            os.close(fd)
            fd = child
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _regular(fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise PermissionError("only regular files without hard links are allowed")
    return info


@contextmanager
def open_media(root, relative, limit):
    """Expose a seekable read handle only for the duration of a media operation."""
    with parent_fd(root, relative) as (parent, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = _regular(stream.fileno())
            if info.st_size <= 0 or (limit is not None and info.st_size > limit):
                raise ValueError("invalid media size or file exceeds max_file_bytes")
            yield stream


def conflict():
    from sagents.v2.contracts.errors import ErrorCategory, RuntimeErrorInfo, SageV2Error

    return SageV2Error(RuntimeErrorInfo(
        code="sandbox.file_conflict", category=ErrorCategory.CONFLICT,
        message="File changed since it was read. Read it again and reapply the edit.",
        safe_to_resume=True, metadata={"side_effect_state": "not_applied"},
    ))


def read(root, relative, limit):
    return read_versioned(root, relative, limit)[0]


def read_versioned(root, relative, limit):
    with parent_fd(root, relative) as (parent, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            info = _regular(stream.fileno())
            if info.st_size > limit:
                raise ValueError("file exceeds max_file_bytes")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError("file exceeds max_file_bytes")
            stamp = version(info)
            if stamp != version(os.fstat(stream.fileno())):
                raise conflict()
            return data, stamp


def write(root, relative, content, *, create, uid=None, gid=None, expected=None):
    with parent_fd(root, relative, create=True, uid=uid, gid=gid) as (parent, name):
        flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        fd = os.open(name, flags, mode=0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as stream:
            info = _regular(stream.fileno())
            if expected is not None and version(info) != expected:
                raise conflict()
            os.ftruncate(stream.fileno(), 0)
            stream.write(content)
            if uid is not None and os.geteuid() == 0:
                os.fchown(stream.fileno(), uid, gid if gid is not None else -1)
    return f"sha256:{hashlib.sha256(content).hexdigest()}"


def delete(root, relative, *, expected=None):
    with parent_fd(root, relative) as (parent, name):
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if expected is not None and version(info) != expected:
            raise conflict()
        if stat.S_ISDIR(info.st_mode):
            # Only an empty directory may be removed. This is descriptor-
            # relative and never follows symlinks or recursively deletes data.
            os.rmdir(name, dir_fd=parent)
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PermissionError(
                "only regular files without hard links can be deleted"
            )
        os.unlink(name, dir_fd=parent)


def workspace_entries(
    root, relative, *, wire_path, cancelled,
    pattern=None, depth=None, include_hidden=True, limit=None, max_items_per_dir=None,
    reject_hardlinks=False,
):
    """Enumerate paths and sizes in path-component order without opening regular files."""
    search_path = wire_path(root / relative)
    literal_prefix = ""
    matches_pattern = None
    if pattern is not None:
        literal_prefix = re.split(r"[*?\[]", pattern, maxsplit=1)[0].rpartition("/")[0]
        if literal_prefix:
            literal_prefix += "/"
        matches_pattern = re.compile(fnmatch.translate(pattern)).match
    deadline = monotonic() + _SCAN_TIMEOUT_SECONDS
    results = []
    per_parent = {}
    visited = 0
    pending = [(search_path, relative, None)]
    while pending:
        if cancelled.is_set() or monotonic() >= deadline:
            return results, True
        name, directory, size = pending.pop()
        if directory is None:
            if max_items_per_dir is not None:
                parent = posixpath.dirname(name)
                count = per_parent.get(parent, 0)
                if count >= max_items_per_dir:
                    continue
                per_parent[parent] = count + 1
            if len(results) == limit:
                return results, True
            results.append((name, size))
            continue

        children = []
        try:
            with parent_fd(root, directory / ".entry") as (fd, _):
                if depth == 0 or max_items_per_dir == 0:
                    return results, False
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if visited >= _SCAN_MAX_ENTRIES or cancelled.is_set() or monotonic() >= deadline:
                            return results, True
                        visited += 1
                        child = directory / entry.name
                        wire = wire_path(root / child)
                        name = posixpath.relpath(wire, search_path)
                        parts = PurePosixPath(name).parts if depth is not None or not include_hidden else ()
                        if depth is not None and len(parts) > depth:
                            continue
                        if not include_hidden and any(part.startswith(".") for part in parts):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if matches_pattern is None:
                                children.append(((entry.name, 0), wire, None, None))
                            if depth is None or len(parts) < depth:
                                prefix = name + "/"
                                if prefix.startswith(literal_prefix) or literal_prefix.startswith(prefix):
                                    children.append(((entry.name, 1), wire, child, None))
                        elif (matches_pattern is None or matches_pattern(name)) and entry.is_file(follow_symlinks=False):
                            try:
                                info = entry.stat(follow_symlinks=False)
                            except FileNotFoundError:
                                continue
                            if stat.S_ISREG(info.st_mode):
                                if info.st_nlink == 1:
                                    children.append(((entry.name, 0), wire, None, info.st_size))
                                elif reject_hardlinks:
                                    raise PermissionError("only regular files without hard links are allowed")
        except (FileNotFoundError, NotADirectoryError):
            if directory == relative:
                raise
        # Emit each directory before its descendants, then move to its next sibling.
        children.sort(key=lambda entry: entry[0], reverse=True)
        pending.extend((wire, child, size) for _, wire, child, size in children)
    return results, False


def _usage_scan_error(error):
    # A concurrently removed directory is fine. Never grant space based on
    # an unreadable subtree or a partially completed walk.
    if not isinstance(error, FileNotFoundError):
        raise error


def workspace_usage(root, *, exclude=None, reject_hardlinks=False):
    """Return regular file count and logical bytes without following file links."""
    count = size = 0
    # Walk with directory descriptors. Relative stat avoids re-resolving a
    # long absolute path for every file in a large workspace.
    # Match the parent and file by identity so case and Unicode aliases on
    # macOS do not charge the old contents twice. Never follow symlinks.
    excluded_parent = None
    if exclude is not None:
        with parent_fd(root, exclude.relative_to(root)) as (fd, _):
            excluded_parent = os.fstat(fd)
    for _, _, names, directory in os.fwalk(root, follow_symlinks=False, onerror=_usage_scan_error):
        target = None
        if excluded_parent is not None and os.path.samestat(excluded_parent, os.fstat(directory)):
            target = os.stat(exclude.name, dir_fd=directory, follow_symlinks=False)
            excluded_parent = None
        for name in names:
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                if reject_hardlinks and info.st_nlink > 1:
                    raise PermissionError(
                        "workspace contains a hard link; its other names may be outside the sandbox"
                    )
                if target is not None and info.st_nlink == 1 and os.path.samestat(info, target):
                    continue
                count += 1
                size += info.st_size
    return count, size


def version(info):
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"


def metadata(root, relative):
    with parent_fd(root, relative) as (parent, name):
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            raise IsADirectoryError(name)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PermissionError("only regular files without hard links are allowed")
        return info.st_size, version(info)


def scan(root, relative, *, max_entries, excluded_dirs, filenames=None):
    """Enumerate regular file metadata without reading contents or following links."""
    result, scanned = [], 0
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def walk(parent, prefix, depth):
        nonlocal scanned
        if depth > 64:
            raise OverflowError("workspace scan exceeds maximum depth")
        with os.scandir(parent) as entries:
            for entry in entries:
                scanned += 1
                if scanned > max_entries:
                    raise OverflowError("workspace scan exceeds max_entries")
                name = entry.name
                if name.startswith(".") or "\\" in name:
                    continue
                # Use dirent type before stat: skip entire trees and non-text
                # leaves without constructing a Path or fetching inode metadata.
                if entry.is_dir(follow_symlinks=False):
                    if name in excluded_dirs:
                        continue
                    try:
                        child = os.open(name, flags, dir_fd=parent)
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    try:
                        walk(child, prefix / name, depth + 1)
                    finally:
                        os.close(child)
                elif entry.is_file(follow_symlinks=False) and (filenames is None or filenames(name)):
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        result.append((prefix / name, info.st_size, version(info)))

    fd = os.open(root, flags)
    try:
        for part in relative.parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        walk(fd, relative, 0)
    finally:
        os.close(fd)
    return sorted(result)
