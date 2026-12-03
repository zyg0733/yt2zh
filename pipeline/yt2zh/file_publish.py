"""Publish a verified copy without following links or losing an old target."""
from __future__ import annotations
import os
from pathlib import Path
import stat
import uuid


def publish_file(source: Path, destination: Path, *, replace: bool = False) -> dict:
    source, destination = Path(source), Path(destination).absolute()
    if source.is_symlink() or not source.is_file(): raise ValueError("导出源不是普通文件")
    source_stamp = source.lstat()
    if destination == source.absolute(): raise ValueError("导出位置不能覆盖任务文件")
    parent = destination.parent
    if not parent.is_dir(): raise ValueError("导出目录不存在")
    for part in (parent, *parent.parents):
        if part.is_symlink(): raise ValueError("导出目录不能通过符号链接")
    folder_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = ".yt2zh-export-" + uuid.uuid4().hex
    backup = None
    def stamp(name):
        try:
            info = os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode): raise ValueError("导出目标不是普通文件")
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        except FileNotFoundError: return None
    try:
        prior = stamp(destination.name)
        if prior and not replace: raise FileExistsError("目标已存在；替换须显式选择--replace")
        source_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            before = os.fstat(source_fd)
            if (not stat.S_ISREG(before.st_mode) or before.st_size <= 0
                    or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    != (source_stamp.st_dev, source_stamp.st_ino, source_stamp.st_size, source_stamp.st_mtime_ns, source_stamp.st_ctime_ns)):
                raise ValueError("导出源在打开前被替换或不是完整普通文件")
            out_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder_fd)
            with os.fdopen(out_fd, "wb") as out:
                while chunk := os.read(source_fd, 1024 * 1024): out.write(chunk)
                out.flush(); os.fsync(out.fileno())
            after = os.fstat(source_fd)
            if (before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns) != (after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
                raise ValueError("导出源在复制期间变化")
        finally: os.close(source_fd)
        if stamp(destination.name) != prior: raise ValueError("导出目标已被其他操作改变")
        if prior:
            backup = "." + destination.name + ".backup-" + uuid.uuid4().hex
            os.link(destination.name, backup, src_dir_fd=folder_fd, dst_dir_fd=folder_fd, follow_symlinks=False)
            # Creating our own backup changes ctime; inode/bytes/mtime must match.
            now = stamp(destination.name)
            if now[:4] != prior[:4]: raise ValueError("备份期间导出目标变化")
            os.replace(temporary, destination.name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
        else:
            os.link(temporary, destination.name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd, follow_symlinks=False)
            os.unlink(temporary, dir_fd=folder_fd)
        os.fsync(folder_fd)
        return {"destination": str(destination), "backup": str(parent / backup) if backup else None}
    finally:
        try: os.unlink(temporary, dir_fd=folder_fd)
        except FileNotFoundError: pass
        os.close(folder_fd)
