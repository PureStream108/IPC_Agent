from __future__ import annotations

from collections.abc import Iterable

_INVALID_FILENAME_CHARS = set('<>:"/\\|?*')


def safe_stem(name: str, fallback: str = "file", max_length: int = 120) -> str:
    cleaned = "".join(
        "_" if c in _INVALID_FILENAME_CHARS or ord(c) < 32 else c
        for c in name
    )
    cleaned = cleaned.strip().rstrip(".")
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].strip().rstrip(".")
    # Leave room for a unique suffix, extension and atomic-write staging name.
    stem = (cleaned or fallback).encode("utf-8")[:180].decode("utf-8", "ignore").rstrip(" .") or "file"
    head = stem.split(".", 1)[0].rstrip().upper()
    if head in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} or (
        len(head) == 4 and head[:3] in {"COM", "LPT"} and head[-1] in "123456789¹²³"
    ):
        return "_" + stem
    return stem


def numbered_filename(
    name: str,
    extension: str,
    used: Iterable[str],
    fallback: str = "file",
) -> str:
    ext = extension if extension.startswith(".") else f".{extension}"
    base = safe_stem(name, fallback=fallback)
    used_names = {value.casefold() for value in used}
    candidate = f"{base}{ext}"
    if candidate.casefold() not in used_names:
        return candidate
    counter = 1
    while True:
        candidate = f"{base}{counter:02d}{ext}"
        if candidate.casefold() not in used_names:
            return candidate
        counter += 1
