"""Content identity and guarded transfer for files watched by the local uploader."""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any, BinaryIO


LOCAL_SOURCE_CHANGED = "本地源文件缺少入队校验信息或内容已变更。请重新入队当前文件。"


class LocalSourceChanged(RuntimeError):
    def __init__(self) -> None:
        super().__init__(LOCAL_SOURCE_CHANGED)


@dataclass(frozen=True)
class LocalSourceIdentity:
    sha256: str
    size: int
    mtime_ns: int
    device: str
    inode: str
    ctime_ns: int

    @property
    def key(self) -> str:
        return f"local:sha256:{self.sha256}"

    @classmethod
    def from_task(cls, task: dict[str, Any]) -> LocalSourceIdentity:
        fields = tuple(task.get(f"local_source_{name}") for name in cls.__dataclass_fields__)
        if not fields[0] or any(value is None for value in fields):
            raise LocalSourceChanged()
        return cls(*fields)


def _stat_key(info: os.stat_result) -> tuple[int, int, str, str, int]:
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise LocalSourceChanged()
    # Path and fd stat expose different ctime semantics on current Windows Python.
    stamp = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    return (info.st_size, info.st_mtime_ns, str(info.st_dev), str(info.st_ino), stamp)


def _read_open_file(
    source: BinaryIO, copy_to: BinaryIO | None = None, cancel_event: Event | None = None
) -> LocalSourceIdentity:
    initial = _stat_key(os.fstat(source.fileno()))
    digest = hashlib.sha256()
    size = 0
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("已取消校验本地源文件")
        chunk = source.read(1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
        size += len(chunk)
        if copy_to is not None:
            copy_to.write(chunk)
    if not size or size != initial[0] or initial != _stat_key(os.fstat(source.fileno())):
        raise LocalSourceChanged()
    return LocalSourceIdentity(digest.hexdigest(), *initial)


def read_local_source(
    path: Path, *, copy_to: BinaryIO | None = None, cancel_event: Event | None = None
) -> LocalSourceIdentity:
    try:
        initial = _stat_key(path.lstat())
        with path.open("rb") as source:
            if _stat_key(os.fstat(source.fileno())) != initial:
                raise LocalSourceChanged()
            identity = _read_open_file(source, copy_to, cancel_event)
            if _stat_key(path.lstat()) != initial:
                raise LocalSourceChanged()
            return identity
    except FileNotFoundError as exc:
        raise LocalSourceChanged() from exc


def verified_snapshot(
    source: Path, target: Path, identity: LocalSourceIdentity, cancel_event: Event
) -> None:
    with target.open("xb") as output:
        if read_local_source(source, copy_to=output, cancel_event=cancel_event) != identity:
            raise LocalSourceChanged()


def _delete_windows(path: Path, identity: LocalSourceIdentity) -> bool:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                          wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    set_info = kernel.SetFileInformationByHandle
    set_info.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    set_info.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # Read and delete the exact file on this handle. Deny competing writers and renames.
    handle = open_file(str(path), 0x80010000, 1, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        return False
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        kernel.CloseHandle(handle)
        return False
    with os.fdopen(fd, "rb") as source:
        if _read_open_file(source) != identity:
            return False
        deletion = ctypes.c_ubyte(1)
        return bool(set_info(handle, 4, ctypes.byref(deletion), ctypes.sizeof(deletion)))


def delete_verified_source(path: Path, identity: LocalSourceIdentity) -> bool:
    """Delete only the verified object. Preserve a replacement if it wins a path race."""
    try:
        if os.name == "nt":
            return _delete_windows(path, identity)
        if read_local_source(path) != identity:
            return False
        # POSIX unlink is path-based. Move the entry into a private directory, then
        # verify the captured inode before unlinking. A rename changes ctime.
        directory = Path(tempfile.mkdtemp(prefix=".zidongbanyun-delete-", dir=path.parent))
        captured = directory / path.name
        try:
            path.rename(captured)
            actual = read_local_source(captured)
            if (actual.sha256, actual.size, actual.mtime_ns, actual.device, actual.inode) == (
                identity.sha256, identity.size, identity.mtime_ns, identity.device, identity.inode
            ):
                captured.unlink()
                return True
        finally:
            if captured.is_symlink() or captured.exists():
                try:
                    os.link(captured, path, follow_symlinks=False)
                except OSError as exc:
                    raise RuntimeError(f"源文件已保留在 {captured}，原路径有变更，请检查后恢复。") from exc
                captured.unlink()
            directory.rmdir()
    except (OSError, LocalSourceChanged):
        return False
    return False
