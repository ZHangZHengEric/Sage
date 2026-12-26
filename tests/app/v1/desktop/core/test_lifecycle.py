import ctypes
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.v1.desktop.core import lifecycle


def _set_os_name(monkeypatch, name):
    # Swap the module reference only: patching os.name would affect the whole process.
    monkeypatch.setattr(lifecycle, "os", SimpleNamespace(name=name, getpid=os.getpid))


class _FakeWinFunc:
    def __init__(self, impl):
        self.argtypes = None
        self.restype = None
        self.calls = []
        self._impl = impl

    def __call__(self, *args):
        self.calls.append(args)
        return self._impl(*args)


def _install_fake_windows_memory_apis(
    monkeypatch,
    *,
    pseudo_handle: int = (1 << 64) - 1,
    working_set_bytes: int = 64 * 1024 * 1024 + 512 * 1024,
    memory_info_result: int = 1,
):
    fake_wintypes = SimpleNamespace(
        HANDLE=ctypes.c_void_p,
        DWORD=ctypes.c_uint32,
        BOOL=ctypes.c_int32,
    )
    get_current_process = _FakeWinFunc(lambda: pseudo_handle)

    def _get_process_memory_info(handle, counters_ptr, cb):
        if memory_info_result:
            counters_ptr._obj.WorkingSetSize = working_set_bytes
        return memory_info_result

    get_process_memory_info = _FakeWinFunc(_get_process_memory_info)
    dlls = {
        "kernel32": SimpleNamespace(GetCurrentProcess=get_current_process),
        "psapi": SimpleNamespace(GetProcessMemoryInfo=get_process_memory_info),
    }

    _set_os_name(monkeypatch, "nt")
    monkeypatch.setattr(lifecycle, "_windows_memory_api", None)
    monkeypatch.setitem(sys.modules, "ctypes.wintypes", fake_wintypes)
    monkeypatch.setattr(ctypes, "wintypes", fake_wintypes, raising=False)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: dlls[name], raising=False)
    return fake_wintypes, get_current_process, get_process_memory_info


def test_get_process_rss_mb_windows_declares_typed_signatures_and_reads_working_set(
    monkeypatch,
):
    pseudo_handle = (1 << 64) - 1
    fake_wintypes, get_current_process, get_process_memory_info = (
        _install_fake_windows_memory_apis(
            monkeypatch,
            pseudo_handle=pseudo_handle,
            working_set_bytes=64 * 1024 * 1024 + 512 * 1024,
            memory_info_result=1,
        )
    )

    rss_mb = lifecycle._get_process_rss_mb()

    assert rss_mb == 64.5
    assert list(get_current_process.argtypes) == []
    assert get_current_process.restype is fake_wintypes.HANDLE
    assert ctypes.sizeof(get_current_process.restype) == ctypes.sizeof(ctypes.c_void_p)

    assert get_process_memory_info.argtypes is not None
    assert len(get_process_memory_info.argtypes) == 3
    counters_ptr_type = get_process_memory_info.argtypes[1]
    counters_cls = counters_ptr_type._type_
    assert issubclass(counters_cls, ctypes.Structure)
    assert list(get_process_memory_info.argtypes) == [
        fake_wintypes.HANDLE,
        ctypes.POINTER(counters_cls),
        fake_wintypes.DWORD,
    ]
    assert get_process_memory_info.restype is fake_wintypes.BOOL

    assert len(get_current_process.calls) == 1
    assert len(get_process_memory_info.calls) == 1
    handle_arg, counters_ptr_arg, cb_arg = get_process_memory_info.calls[0]
    assert handle_arg == pseudo_handle
    assert isinstance(counters_ptr_arg._obj, counters_cls)
    assert cb_arg == ctypes.sizeof(counters_cls)
    assert counters_ptr_arg._obj.cb == cb_arg


def test_get_process_rss_mb_windows_reuses_cached_api(monkeypatch):
    _fake_wintypes, _get_current_process, get_process_memory_info = (
        _install_fake_windows_memory_apis(monkeypatch)
    )

    assert lifecycle._get_process_rss_mb() == 64.5
    cached_api = lifecycle._windows_memory_api

    def _fail_on_reload(name):
        raise AssertionError(f"{name} loaded again")

    monkeypatch.setattr(ctypes, "WinDLL", _fail_on_reload, raising=False)

    assert lifecycle._get_process_rss_mb() == 64.5
    assert lifecycle._windows_memory_api is cached_api
    assert len(get_process_memory_info.calls) == 2


def test_get_process_rss_mb_windows_returns_none_on_api_failure(monkeypatch):
    _fake_wintypes, _get_current_process, get_process_memory_info = (
        _install_fake_windows_memory_apis(monkeypatch, memory_info_result=0)
    )

    assert lifecycle._get_process_rss_mb() is None
    assert len(get_process_memory_info.calls) == 1


def test_get_process_rss_mb_windows_returns_none_on_ctypes_exception(monkeypatch):
    fake_wintypes = SimpleNamespace(
        HANDLE=ctypes.c_void_p,
        DWORD=ctypes.c_uint32,
        BOOL=ctypes.c_int32,
    )
    _set_os_name(monkeypatch, "nt")
    monkeypatch.setattr(lifecycle, "_windows_memory_api", None)
    monkeypatch.setitem(sys.modules, "ctypes.wintypes", fake_wintypes)
    monkeypatch.setattr(ctypes, "wintypes", fake_wintypes, raising=False)

    def _raise_dll_error(name):
        raise OSError(f"cannot load {name}")

    monkeypatch.setattr(ctypes, "WinDLL", _raise_dll_error, raising=False)

    assert lifecycle._get_process_rss_mb() is None
    assert lifecycle._windows_memory_api is None


def test_get_process_rss_mb_posix_behavior_unchanged(monkeypatch):
    _set_os_name(monkeypatch, "posix")
    recorded_cmds = []

    def _fake_run(cmd, **kwargs):
        recorded_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="  25600\n", stderr="")

    monkeypatch.setattr(lifecycle.subprocess, "run", _fake_run)
    assert lifecycle._get_process_rss_mb() == 25.0
    assert recorded_cmds == [["ps", "-o", "rss=", "-p", str(os.getpid())]]

    def _fake_run_fail(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="error")

    monkeypatch.setattr(lifecycle.subprocess, "run", _fake_run_fail)
    assert lifecycle._get_process_rss_mb() is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native Win32 PSAPI check")
def test_get_process_rss_mb_real_windows_process(monkeypatch):
    from ctypes import wintypes

    monkeypatch.setattr(lifecycle, "_windows_memory_api", None)

    rss_mb = lifecycle._get_process_rss_mb()

    assert isinstance(rss_mb, float)
    assert rss_mb > 0.0

    counters_cls, get_current_process, get_process_memory_info = (
        lifecycle._get_windows_memory_api()
    )
    assert list(get_current_process.argtypes) == []
    assert get_current_process.restype is wintypes.HANDLE
    assert ctypes.sizeof(get_current_process.restype) == ctypes.sizeof(ctypes.c_void_p)
    assert list(get_process_memory_info.argtypes) == [
        wintypes.HANDLE,
        ctypes.POINTER(counters_cls),
        wintypes.DWORD,
    ]
    assert get_process_memory_info.restype is wintypes.BOOL
