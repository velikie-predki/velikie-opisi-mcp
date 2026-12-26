"""Retention for isolated OCR copies and Antigravity CLI diagnostic logs."""
import gzip
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
import uuid

HOUR = 3600
LOG = re.compile(r"(?:cli-\d{8}_\d{6}|acp-server-\d{8}_\d{6}-\d+)\.log(\.gz)?", re.ASCII)


def root():
    return Path.home().resolve() / ".gemini" / "antigravity-cli"


def regular(path):
    info = path.lstat()
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and (not hasattr(os, "getuid") or info.st_uid == os.getuid()))


def acknowledged(pending, receipt):
    if (not pending or not pending.get("batch_id") or pending["batch_id"] != receipt.get("batch_id")
            or receipt.get("retry") or receipt.get("can_retry")):
        return False
    if pending.get("review"):
        return receipt.get("complete") is True
    targets = pending.get("targets")
    accepted = receipt.get("accepted_image_ids")
    return bool(targets and isinstance(accepted, list) and sorted(targets) == sorted(accepted))


def release(pending, receipt):
    """Only runner-created checkpoints can authorize removal. Never use paths from a receipt."""
    try:
        if not acknowledged(pending, receipt):
            return
        for worker in pending["workers"]:
            if not isinstance(worker, str) or str(uuid.UUID(worker)) != worker:
                continue
            brain = root() / "brain" / worker
            for directory, pattern in (
                (brain / ".user_uploaded", r"uploaded_media_(?:[0-9]+_)?[0-9]+\.jpg"),
                (brain / ".system_generated" / "logs" / "media", r"step_[0-9]+_media_[0-9]+\.jpg"),
                (brain / ".system_generated" / "media", r"step_[0-9]+_media_[0-9]+\.jpg"),
            ):
                if directory.resolve() != directory or not directory.is_dir():
                    continue
                for path in directory.iterdir():
                    try:
                        if re.fullmatch(pattern, path.name) and regular(path):
                            path.unlink()
                    except OSError:
                        continue
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        return  # Cleanup cannot invalidate a successful submission.


def open_logs(directory):
    if sys.platform == "darwin":
        result = subprocess.run(["/usr/sbin/lsof", "-Fn", "+d", str(directory)],
                                capture_output=True, timeout=10)
        if result.returncode not in (0, 1) or result.stderr:
            raise OSError("Cannot determine active logs")
        return {os.fsdecode(line[1:]) for line in result.stdout.splitlines() if line.startswith(b"n")}
    if os.name == "nt":
        return set()  # Windows denies unlink of files held without delete sharing.
    opened = set()
    for proc in Path("/proc").iterdir():
        try:
            if proc.name.isdecimal() and proc.stat().st_uid == os.getuid():
                for fd in (proc / "fd").iterdir():
                    try:
                        opened.add(os.readlink(fd))
                    except OSError:
                        continue
        except OSError:
            continue
    return opened


def compress(path, info):
    dest = path.with_suffix(".log.gz")
    if dest.exists() or dest.is_symlink() or info.st_size > 20_000_000:
        return
    with path.open("rb") as stream:
        data = stream.read(info.st_size + 1)
    if len(data) != info.st_size:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        name = Path(tmp.name)
    try:
        name.write_bytes(gzip.compress(data, compresslevel=3))
        with gzip.open(name, "rb") as check:
            if check.read(len(data) + 1) != data:
                return
        now = path.lstat()
        if (os.path.samestat(info, now) and now.st_mtime_ns == info.st_mtime_ns
                and now.st_size == info.st_size and regular(path)):
            os.link(name, dest)  # Atomic publication, never overwrite an existing archive.
            path.unlink()
    finally:
        name.unlink(missing_ok=True)


def rotate():
    try:
        directory = root() / "log"
        if directory.resolve() != directory or not directory.is_dir():
            return
        opened = open_logs(directory)
        now = time.time()
        count = 0
        for path in directory.iterdir():
            match = LOG.fullmatch(path.name)
            if not match or str(path) in opened:
                continue
            try:
                info = path.lstat()
                age = now - info.st_mtime
                if age < 10 * HOUR or not regular(path):
                    continue
                if match[1]:
                    if age >= 7 * 24 * HOUR:
                        path.unlink()
                elif count < 1000:
                    compress(path, info)
                    count += 1
            except OSError:
                continue
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return
