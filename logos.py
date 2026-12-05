"""Numbered channel-logo overrides for the HDHomeRun lineup.

A file named 15.jpg replaces ImageURL for channel 15. No file leaves the
playlist logo alone. The stream URL is never changed.
"""
import os
import re

EXTS = (".jpg", ".jpeg", ".png", ".webp")
NUMBER_RE = re.compile(r"\d{1,4}")
FILE_RE = re.compile(r"(\d{1,4})\.(jpg|jpeg|png|webp)", re.IGNORECASE)
MAX_BYTES = 2_000_000


def logo_dir() -> str:
    return os.environ.get("LOGO_DIR", "/app/logos")


def valid_number(number: str) -> bool:
    return bool(NUMBER_RE.fullmatch(str(number or "")))


def find_override(number: str, directory: str | None = None) -> str | None:
    if not valid_number(number):
        return None
    root = directory or logo_dir()
    for ext in EXTS:
        path = os.path.join(root, f"{number}{ext}")
        if os.path.isfile(path):
            return path
    return None



def override_url(number: str, base_url: str, directory: str | None = None) -> str | None:
    path = find_override(number, directory)
    if not path:
        return None
    stamp = int(os.path.getmtime(path))
    return f"{base_url.rstrip('/')}/logos/{os.path.basename(path)}?v={stamp}"

def apply_overrides(channels: list, base_url: str, directory: str | None = None) -> int:
    """Point ImageURL at a numbered file when one exists. Leave URL alone."""
    base = (base_url or "").rstrip("/")
    changed = 0
    for channel in channels:
        number = str(channel.get("GuideNumber") or "")
        path = find_override(number, directory)
        if not path:
            continue
        stamp = int(os.path.getmtime(path))
        name = os.path.basename(path)
        channel["ImageURL"] = f"{base}/logos/{name}?v={stamp}"
        changed += 1
    return changed


def safe_file(filename: str, directory: str | None = None) -> str | None:
    match = FILE_RE.fullmatch(filename or "")
    if not match:
        return None
    root = os.path.realpath(directory or logo_dir())
    path = os.path.realpath(os.path.join(root, f"{match.group(1)}.{match.group(2).lower()}"))
    if os.path.dirname(path) != root or not os.path.isfile(path):
        return None
    return path


def sniff(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    return None


def save_override(number: str, data: bytes, directory: str | None = None) -> str:
    if not valid_number(number):
        raise ValueError("bad number")
    if not data or len(data) > MAX_BYTES:
        raise ValueError("bad size")
    ext = sniff(data)
    if ext is None:
        raise ValueError("not an image")
    root = directory or logo_dir()
    os.makedirs(root, mode=0o755, exist_ok=True)
    for old in EXTS:
        old_path = os.path.join(root, f"{number}{old}")
        if os.path.exists(old_path):
            os.remove(old_path)
    path = os.path.join(root, f"{number}{ext}")
    with open(path, "wb") as handle:
        handle.write(data)
    os.chmod(path, 0o644)
    return path


def delete_override(number: str, directory: str | None = None) -> bool:
    if not valid_number(number):
        return False
    root = directory or logo_dir()
    removed = False
    for ext in EXTS:
        path = os.path.join(root, f"{number}{ext}")
        if os.path.isfile(path):
            os.remove(path)
            removed = True
    return removed
