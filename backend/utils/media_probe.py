from __future__ import annotations

from datetime import datetime
import re
import secrets
import string
from urllib.parse import quote, urlparse

MIME_MAP: dict[str, str] = {
    "mp4": "video/mp4",
    "m4v": "video/mp4",
    "webm": "video/webm",
    "mov": "video/quicktime",
    "mkv": "video/x-matroska",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
    "heic": "image/heic",
    "avif": "image/avif",
    "m4a": "audio/mp4",
    "mp3": "audio/mpeg",
    "aac": "audio/aac",
    "opus": "audio/opus",
    "ogg": "audio/ogg",
    "wav": "audio/wav",
    "flac": "audio/flac",
    "zip": "application/zip",
}

UNSAFE_FILENAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\r\n\t]+')
WHITESPACE_RE = re.compile(r"\s+")
RANDOM_NAME_ALPHABET = string.ascii_lowercase + string.digits
RANDOM_SUFFIX_LENGTH = 8


def generate_random_filename(ext: str | None = None, random_len: int = RANDOM_SUFFIX_LENGTH) -> str:
    """Generate a fixed-length date + random filename, e.g. 20261226_a7k2m9p4.mp4."""
    date_part = datetime.now().strftime("%Y%m%d")
    rand_part = "".join(secrets.choice(RANDOM_NAME_ALPHABET) for _ in range(random_len))
    stem = f"{date_part}_{rand_part}"
    if ext:
        norm = normalize_ext(ext)
        return f"{stem}.{norm}"
    return stem


def normalize_ext(ext: str | None, default: str = "mp4") -> str:
    if not ext:
        return default
    cleaned = ext.strip().lower().lstrip(".")
    if cleaned == "jpeg":
        return "jpg"
    return cleaned or default


def guess_mime_type(ext: str | None) -> str:
    cleaned = (ext or "").strip().lower().lstrip(".")
    return MIME_MAP.get(cleaned, "application/octet-stream")


def guess_ext_from_url(url: str, default: str = "jpg") -> str:
    parsed = urlparse(url)
    path = parsed.path.lower()
    for candidate in ("mp4", "webm", "mov", "mkv", "png", "jpg", "jpeg", "webp", "gif", "m4a", "mp3", "aac", "opus"):
        if path.endswith(f".{candidate}"):
            return "jpg" if candidate == "jpeg" else candidate
    query = parsed.query.lower()
    m = re.search(r"(?:format|fmt|ext)=([a-z0-9]+)", query)
    if m:
        fmt = m.group(1)
        if fmt in MIME_MAP:
            return "jpg" if fmt == "jpeg" else fmt
    return default


def sanitize_filename(base: str, ext: str | None = None, max_len: int = 85) -> str:
    cleaned = UNSAFE_FILENAME_RE.sub(" ", (base or "").strip())
    cleaned = WHITESPACE_RE.sub(" ", cleaned).strip(" ._")
    if not cleaned:
        cleaned = "puremedia_download"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" ._")
    if ext:
        norm = normalize_ext(ext)
        if not cleaned.lower().endswith(f".{norm}"):
            return f"{cleaned}.{norm}"
    return cleaned


def build_content_disposition(filename: str, inline: bool = False) -> str:
    disposition = "inline" if inline else "attachment"
    ascii_fallback = re.sub(r"[^\x20-\x7e]", "_", filename).replace('"', "'")
    if not ascii_fallback.strip("._ "):
        ascii_fallback = "download"
    utf8_encoded = quote(filename, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_encoded}'


def format_resolution_tag(width: int | None, height: int | None) -> str:
    if not height and not width:
        return "原画"
    short_side = min(width, height) if (width and height) else (height or width or 0)
    long_side = max(width, height) if (width and height) else (height or width or 0)
    # Handle both landscape (1920x1080) and vertical (1080x1920) videos naturally
    effective = short_side if (width and height and height > width) else (height or short_side)
    if effective >= 4320 or long_side >= 7680:
        return "8K"
    if effective >= 2160 or long_side >= 3840:
        return "4K (2160p)"
    if effective >= 1440 or long_side >= 2560:
        return "2K (1440p)"
    if effective >= 1080:
        return "1080p HD"
    if effective >= 720:
        return "720p HD"
    if effective >= 540:
        return "540p"
    if effective >= 480:
        return "480p"
    if effective >= 360:
        return "360p"
    if height:
        return f"{height}p"
    return "原画"
