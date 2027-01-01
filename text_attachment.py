"""Bounded, inert UTF-8 attachment snapshots for verified follow-ups."""
import hashlib
import ntpath
import os
from pathlib import Path
import stat
import subprocess
import unicodedata

from dispatch_attempt import Halt

LIMIT = 3072
NOTE_LIMIT = 768
INVALID = "Use one safe project-relative UTF-8 .md, .txt or .ps1 file (1-3072 bytes)"


def check(ok):
    if not ok:
        raise Halt(INVALID)


def components(raw, *, binary=False):
    parts = raw.replace("\\", "/").split("/")
    for part in parts:
        check(part and not part.startswith(".") and part == part.strip()
              and not part.endswith(".") and not ntpath.isreserved(part)
              and not any(unicodedata.category(ch) == "Cc" or ch in '<>:"|?*' for ch in part))
    check((binary or Path(parts[-1]).suffix.lower() in {".md", ".txt", ".ps1"})
          and len(parts[-1].encode("utf8")) <= 180)
    return parts


def inspect_path(root, parts, limit, empty):
    path = root
    for i, part in enumerate(parts):
        # Path equality folds case on Windows. Only accept the exact directory
        # entry (not a short alias), both before and after reading the file.
        with os.scandir(path) as entries:
            check(any(entry.name == part for entry in entries))
        path = path / part
        info = path.lstat()
        check(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        if i + 1 < len(parts):
            check(stat.S_ISDIR(info.st_mode))
        else:
            check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and int(not empty) <= info.st_size <= limit)
    check(path.resolve(strict=True) == path)
    return path, info


def read_file(root, parts, limit, *, empty=False):
    path, before = inspect_path(root, parts, limit, empty)
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        check(os.path.samestat(before, opened) and opened.st_nlink == 1)
        data = stream.read(limit + 1)
        _, after = inspect_path(root, parts, limit, empty)
        check(os.path.samestat(opened, after) and before.st_size == len(data) == after.st_size
              and before.st_mtime_ns == after.st_mtime_ns)
    return data, (parts, opened.st_dev, opened.st_ino)


def snapshot(raw):
    try:
        root = Path.cwd().resolve(strict=True)
        check(root != Path(root.anchor))
        parts = components(raw)
        data, identity = read_file(root, parts, LIMIT)
        content = data.decode("utf8")
        check(all(unicodedata.category(ch) != "Cc" or ch in "\t\r\n" for ch in content))
        return dict(name=parts[-1], size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                    encoding="utf-8", content=content), identity
    except (OSError, ValueError, UnicodeError):
        raise Halt(INVALID) from None


def budget(command):
    # Windows CreateProcessW counts quoting, escaping, UTF-16 pairs and the final NUL.
    if len(subprocess.list2cmdline(command).encode("utf-16-le")) // 2 >= 32767:
        raise Halt("Attachment command exceeds Windows limit")
