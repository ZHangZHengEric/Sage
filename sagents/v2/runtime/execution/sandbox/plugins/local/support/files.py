"""Descriptor-relative local I/O; never follow a mutable workspace symlink."""

import fnmatch
import os
import posixpath
import re
import stat
from contextlib import contextmanager
from time import monotonic


_GLOB_MAX_ENTRIES = 50_000
_GLOB_TIMEOUT_SECONDS = 5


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


def read(root, relative, limit):
    with parent_fd(root, relative) as (parent, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if _regular(stream.fileno()).st_size > limit:
                raise ValueError("file exceeds max_file_bytes")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError("file exceeds max_file_bytes")
            return data


def write(root, relative, content, *, create, uid=None, gid=None):
    with parent_fd(root, relative, create=True, uid=uid, gid=gid) as (parent, name):
        flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if create:
            flags |= os.O_CREAT | os.O_EXCL
        fd = os.open(name, flags, mode=0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as stream:
            _regular(stream.fileno())
            os.ftruncate(stream.fileno(), 0)
            stream.write(content)
            if uid is not None and os.geteuid() == 0:
                os.fchown(stream.fileno(), uid, gid if gid is not None else -1)


def delete(root, relative):
    with parent_fd(root, relative) as (parent, name):
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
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


def glob_paths(root, relative, pattern, *, limit, wire_path, cancelled):
    """Match workspace paths in lexical order without opening regular files."""
    search_path = wire_path(root / relative)
    literal_prefix = re.split(r"[*?\[]", pattern, maxsplit=1)[0].rpartition("/")[0]
    if literal_prefix:
        literal_prefix += "/"
    matches_pattern = re.compile(fnmatch.translate(pattern)).match
    deadline = monotonic() + _GLOB_TIMEOUT_SECONDS
    paths = []
    visited = 0
    pending = [(search_path, relative)]
    while pending:
        if cancelled.is_set() or monotonic() >= deadline:
            return paths, True
        name, directory = pending.pop()
        if directory is None:
            if len(paths) == limit:
                return paths, True
            paths.append(name)
            continue

        children = []
        try:
            with parent_fd(root, directory / ".entry") as (fd, _), os.scandir(fd) as entries:
                for entry in entries:
                    if visited >= _GLOB_MAX_ENTRIES or cancelled.is_set() or monotonic() >= deadline:
                        return paths, True
                    visited += 1
                    child = directory / entry.name
                    wire = wire_path(root / child)
                    name = posixpath.relpath(wire, search_path)
                    if entry.is_dir(follow_symlinks=False):
                        prefix = name + "/"
                        if prefix.startswith(literal_prefix) or literal_prefix.startswith(prefix):
                            children.append((entry.name, wire, child))
                    elif matches_pattern(name) and entry.is_file(follow_symlinks=False):
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                            children.append((entry.name, wire, None))
        except (FileNotFoundError, NotADirectoryError):
            if directory == relative:
                raise
        # Sage's local listing sorts Path objects, which compare by path component.
        children.sort(key=lambda entry: entry[0], reverse=True)
        pending.extend((wire, child) for _, wire, child in children)
    return paths, False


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
