"""只读、防符号链接的 JSON/目录访问辅助。

所有函数都通过目录文件描述符相对打开目标文件，并使用 O_NOFOLLOW，
随后用 fstat 验证常规文件与大小上限，避免检查与使用之间的竞态。
"""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import stat
from typing import Any

MAX_JSON_BYTES = 16 * 1024 * 1024

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


def open_dir_nofollow(path: str | Path) -> int:
    """打开目录且拒绝末级符号链接。"""
    return os.open(
        os.fspath(path),
        os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
    )


def _read_json_from_dirfd(parent_fd: int, name: str, max_bytes: int) -> tuple[Any, str | None, str | None]:
    if not name or "/" in name or name in (".", ".."):
        return None, "invalid", "invalid filename"
    try:
        fd = os.open(
            name,
            os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | getattr(os, "O_NONBLOCK", 0),
            dir_fd=parent_fd,
        )
    except FileNotFoundError:
        return None, "missing", None
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None, "missing", None
        return None, "invalid", type(exc).__name__
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "invalid", "not-regular-file"
        if st.st_size > max_bytes:
            return None, "invalid", "file-too-large"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, "invalid", "file-too-large"
            chunks.append(chunk)
        try:
            text = b"".join(chunks).decode("utf-8")

            def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                out: dict[str, Any] = {}
                for key, value in pairs:
                    if key in out:
                        raise ValueError("duplicate JSON key")
                    out[key] = value
                return out

            def _constant(value: str) -> Any:
                raise ValueError("invalid JSON constant")

            return json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant), None, None
        except Exception as exc:  # noqa: BLE001
            return None, "invalid", type(exc).__name__
    finally:
        os.close(fd)


def read_json_path(path: str | Path, *, max_bytes: int = MAX_JSON_BYTES) -> tuple[Any, str | None, str | None]:
    """安全读取 JSON 文件 -> (data, missing_or_invalid, error_detail)。

    missing_or_invalid 为 None 表示成功；"missing" 表示目录/文件不存在；
    "invalid" 表示符号链接、非常规文件、超限、不可读或 JSON 损坏。
    """
    p = Path(os.fspath(path)).expanduser()
    if not p.name:
        return None, "invalid", "invalid filename"
    try:
        parent_fd = open_dir_nofollow(p.parent)
    except FileNotFoundError:
        return None, "missing", None
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None, "missing", None
        return None, "invalid", type(exc).__name__
    try:
        return _read_json_from_dirfd(parent_fd, p.name, max_bytes)
    finally:
        os.close(parent_fd)


def open_subdir_nofollow(parent_fd: int, name: str) -> int | None:
    """相对目录 fd 打开子目录，拒绝符号链接；失败返回 None。"""
    if not name or "/" in name or name in (".", ".."):
        return None
    try:
        return os.open(
            name,
            os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC,
            dir_fd=parent_fd,
        )
    except OSError:
        return None


def list_regular_files_nofollow(dir_fd: int, *, suffix: str = "") -> list[tuple[str, os.stat_result]]:
    """列出目录内符合后缀的常规文件（不跟随符号链接）。"""
    try:
        names = os.listdir(dir_fd)
    except OSError:
        return []
    out: list[tuple[str, os.stat_result]] = []
    for name in names:
        if suffix and not name.endswith(suffix):
            continue
        try:
            fd = os.open(
                name,
                os.O_RDONLY | _O_NOFOLLOW | _O_CLOEXEC | getattr(os, "O_NONBLOCK", 0),
                dir_fd=dir_fd,
            )
        except OSError:
            continue
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode):
                out.append((name, st))
        finally:
            os.close(fd)
    return out


def sqlite_ro_uri(path: str | Path) -> str:
    """把真实路径编码为只读 SQLite URI（安全处理 #、?、% 等字符）。"""
    p = Path(os.fspath(path)).expanduser()
    absolute = os.path.abspath(os.fspath(p))
    return Path(absolute).as_uri() + "?mode=ro"
