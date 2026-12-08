"""Download and stage pinned native command-line tools."""

from __future__ import annotations

import hashlib
import shutil
import sys
import tarfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import BinaryIO

import requests

_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024


class NativeCliArchiveError(Exception):
    pass


def download_verified_archive(url: str, archive: Path, expected: str) -> None:
    sha256 = hashlib.sha256()
    size = 0
    with requests.get(url, stream=True, timeout=(15, 60)) as response, archive.open("wb") as output:
        response.raise_for_status()
        for chunk in response.iter_content(chunk_size=1024 * 1024):
            size += len(chunk)
            if size > _MAX_ARCHIVE_BYTES:
                raise NativeCliArchiveError("命令行工具 安装包大小超过限制。")
            sha256.update(chunk)
            output.write(chunk)
    if sha256.hexdigest() != expected:
        raise NativeCliArchiveError("命令行工具 安装包校验失败。")


def extract_binary(archive: Path, destination: Path, binary_name: str) -> None:
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as bundle:
            members = [
                member for member in bundle.infolist()
                if not member.is_dir() and PurePosixPath(member.filename).name == binary_name
            ]
            if len(members) != 1:
                raise NativeCliArchiveError("官方安装包中没有唯一的 命令行工具 可执行文件。")
            with bundle.open(members[0]) as source, destination.open("wb") as output:
                shutil.copyfileobj(source, output)
        return
    with tarfile.open(archive, "r:gz") as bundle:
        members = [
            member for member in bundle.getmembers()
            if member.isfile() and PurePosixPath(member.name).name == binary_name
        ]
        source = bundle.extractfile(members[0]) if len(members) == 1 else None
        if source is None:
            raise NativeCliArchiveError("官方安装包中没有唯一的 命令行工具 可执行文件。")
        with source, destination.open("wb") as output:
            shutil.copyfileobj(source, output)


@contextmanager
def provision_file_lock(lock_path: Path) -> Iterator[None]:
    handle = lock_path.open("a+b")
    try:
        _lock_file(handle)
        yield
    finally:
        _unlock_file(handle)
        handle.close()


def _lock_file(handle: BinaryIO) -> None:
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0)
        if handle.read(1) == b"":
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def _unlock_file(handle: BinaryIO) -> None:
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
