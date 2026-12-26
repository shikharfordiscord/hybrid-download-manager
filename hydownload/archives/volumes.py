"""Classify split volumes from explicit filename markers."""

import re
from pathlib import Path

from hydownload.guard import filename


def marker(name):
    return bool(re.search(r"(?i)(?:\.part\d+\.(?:rar|zip|7z)|\.(?:r\d{2,3}|z\d{2,3}|\d{3,4}))$", name))


def check_parts(items):
    names = [i["filename"].lower() for i in items]
    if not any(map(marker, names)):
        raise ValueError("No split volumes detected")
    # Legacy RAR starts with .rar then .r00. Split ZIP ends with .zip.
    old_rar = any(re.search(r"\.r\d+$", n) for n in names)
    split_zip = any(re.search(r"\.z\d+$", n) for n in names)
    first = 0 if old_rar else 1
    numbers = [i["part"] for i in items if marker(i["filename"])]
    if len(numbers) != len(set(numbers)) or len(names) != len(set(names)):
        raise ValueError("Duplicate archive volumes. Review the links and try again.")
    if old_rar or split_zip:
        root = ".rar" if old_rar else ".zip"
        if sum(n.endswith(root) for n in names) != 1:
            raise ValueError(f"Missing or duplicate {root} volume")
    elif len(numbers) != len(items):
        raise ValueError("Separate standalone files from split volumes.")
    if max(numbers) > 9999:
        raise ValueError("Check the archive volume numbers (maximum 9999).")
    missing = sorted(set(range(first, max(numbers) + 1)) - set(numbers))
    if missing or min(numbers) < first:
        raise ValueError("Check archive numbering. Missing parts " + ", ".join(map(str, missing[:12])))


def safe_destination(base, title):
    base = Path(base).resolve()
    if (base / title).is_symlink() or filename(title) != title or Path(title).name != title or any(ch in title for ch in "/\\:\0"):
        raise ValueError("Invalid archive name")
    dest = (base / title).resolve()
    if dest.parent != base:
        raise ValueError("Invalid archive location")
    return dest
