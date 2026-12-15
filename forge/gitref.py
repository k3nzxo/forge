"""Welcher Commit liegt gerade in einem Git-Ordner? Nur Dateien lesen, kein git nötig."""
import os
from typing import Optional


def head_sha(git_dir: str) -> Optional[str]:
    try:
        with open(os.path.join(git_dir, "HEAD"), encoding="utf-8") as f:
            head = f.read().strip()
    except OSError:
        return None
    if not head.startswith("ref:"):
        return head or None
    ref = head[4:].strip()
    try:
        with open(os.path.join(git_dir, *ref.split("/")), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        pass
    try:  # nach "git gc" steht der Stand nur noch in packed-refs
        with open(os.path.join(git_dir, "packed-refs"), encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0]
    except OSError:
        pass
    return None
