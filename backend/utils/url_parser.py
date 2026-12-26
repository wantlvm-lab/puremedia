from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

from backend.models import Platform
from backend.utils.http_client import resolve_short_url, validate_external_url

URL_SCHEME_RE = re.compile(r"https?://[^\s<>\"'`\u3000]+", re.IGNORECASE)
BARE_DOMAIN_RE = re.compile(
    r"(?<![A-Za-z0-9@/_-])"
    r"((?:www\.|m\.|vm\.|vt\.|v\.|music\.)?"
    r"(?:youtube\.com|youtu\.be|x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com|t\.co|"
    r"tiktok\.com|douyin\.com|iesdouyin\.com|xiaohongshu\.com|xhslink\.com|rednote\.com)"
    r"/[^\s<>\"'`\u3000]+)",
    re.IGNORECASE,
)

TRAILING_PUNCT = ".,!?;:)'\"]}>，。！？；：）】》」』、~…"

SHORT_DOMAINS = {
    "v.douyin.com",
    "xhslink.com",
    "vm.tiktok.com",
    "vt.tiktok.com",
    "t.co",
    "youtu.be",
}


@dataclass
class ParsedTarget:
    original_input: str
    extracted_url: str
    resolved_url: str
    platform: Platform
    content_id: str | None = None


def clean_url_candidate(raw: str) -> str:
    cleaned = raw.strip()
    # Stop at common Chinese punctuation or CJK characters accidentally glued onto a share link
    cleaned = re.split(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]", cleaned, maxsplit=1)[0]
    cleaned = cleaned.rstrip(TRAILING_PUNCT)
    return cleaned


def extract_urls_from_text(text: str) -> list[str]:
    """Extract clean URLs from raw links or multi-platform share copy-paste text."""
    results: list[str] = []
    seen: set[str] = set()

    for match in URL_SCHEME_RE.finditer(text or ""):
        url = clean_url_candidate(match.group(0))
        if url and url not in seen:
            seen.add(url)
            results.append(url)

    if not results:
        for match in BARE_DOMAIN_RE.finditer(text or ""):
            url = clean_url_candidate("https://" + match.group(1))
            if url and url not in seen:
                seen.add(url)
                results.append(url)

    return results


def detect_platform(url: str) -> Platform:
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]

    if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com") or host == "youtube-nocookie.com":
        return Platform.YOUTUBE
    if host in {"x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com", "fxtwitter.com", "vxtwitter.com", "fixupx.com", "fixvx.com", "t.co"} or host.endswith(".twitter.com") or host.endswith(".x.com"):
        return Platform.X
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return Platform.TIKTOK
    if host == "douyin.com" or host.endswith(".douyin.com") or host == "iesdouyin.com" or host.endswith(".iesdouyin.com"):
        return Platform.DOUYIN
    if host == "xiaohongshu.com" or host.endswith(".xiaohongshu.com") or host == "xhslink.com" or host.endswith(".xhslink.com") or host == "rednote.com" or host.endswith(".rednote.com"):
        return Platform.XIAOHONGSHU
    return Platform.UNKNOWN


def is_short_link(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host in SHORT_DOMAINS or "/t/" in urlparse(url).path and host.endswith("tiktok.com")


def extract_content_id(platform: Platform, url: str) -> str | None:
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    qs = parse_qs(parsed.query)

    if platform == Platform.YOUTUBE:
        if "v" in qs and qs["v"]:
            return qs["v"][0]
        m = re.search(r"/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{11})", path)
        if m:
            return m.group(1)
        if (parsed.hostname or "").lower().endswith("youtu.be"):
            seg = path.strip("/").split("/")[0]
            if seg:
                return seg
        return None

    if platform == Platform.X:
        m = re.search(r"/status(?:es)?/(\d+)", path)
        return m.group(1) if m else None

    if platform == Platform.TIKTOK:
        m = re.search(r"/(?:video|photo)/(\d+)", path)
        return m.group(1) if m else None

    if platform == Platform.DOUYIN:
        if "modal_id" in qs and qs["modal_id"]:
            return qs["modal_id"][0]
        m = re.search(r"/(?:video|note|slides|share/video|share/note)/(\d+)", path)
        if m:
            return m.group(1)
        m2 = re.search(r"/(\d{15,22})(?:/|$)", path)
        return m2.group(1) if m2 else None

    if platform == Platform.XIAOHONGSHU:
        m = re.search(r"/(?:explore|discovery/item|note|item)/([A-Za-z0-9]{20,32})", path)
        if m:
            return m.group(1)
        m2 = re.search(r"/user/profile/[^/]+/([A-Za-z0-9]{20,32})", path)
        return m2.group(1) if m2 else None

    return None


async def parse_and_resolve(raw_input: str) -> ParsedTarget:
    urls = extract_urls_from_text(raw_input)
    if not urls:
        raise ValueError("未在输入中识别到有效链接，请粘贴 YouTube、X、TikTok、抖音或小红书的链接或分享文案")

    extracted_url = validate_external_url(urls[0])
    platform = detect_platform(extracted_url)
    resolved_url = extracted_url

    if is_short_link(extracted_url):
        # Use mobile UA for Douyin / TikTok / XHS short links so redirects preserve mobile canonical paths
        use_mobile = platform in (Platform.DOUYIN, Platform.TIKTOK, Platform.XIAOHONGSHU)
        resolved_url = await resolve_short_url(extracted_url, mobile=use_mobile)
        resolved_platform = detect_platform(resolved_url)
        if resolved_platform != Platform.UNKNOWN:
            platform = resolved_platform

    # Normalize proxy domains like fxtwitter/vxtwitter back to x.com canonical URL
    parsed_res = urlparse(resolved_url)
    res_host = (parsed_res.hostname or "").lower()
    if res_host in {"fxtwitter.com", "vxtwitter.com", "fixupx.com", "fixvx.com", "twitter.com", "mobile.twitter.com"}:
        resolved_url = resolved_url.replace(parsed_res.netloc, "x.com", 1)

    content_id = extract_content_id(platform, resolved_url) or extract_content_id(platform, extracted_url)

    return ParsedTarget(
        original_input=raw_input.strip(),
        extracted_url=extracted_url,
        resolved_url=resolved_url,
        platform=platform,
        content_id=content_id,
    )
