from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

from backend.config import DESKTOP_USER_AGENT, MOBILE_IOS_USER_AGENT

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession

    HAS_CURL_CFFI = True
except Exception:
    CurlAsyncSession = None
    HAS_CURL_CFFI = False


class UnsafeURLError(ValueError):
    """Raised when a URL points to a blocked scheme or internal/private host."""


@dataclass
class FetchResponse:
    status_code: int
    url: str
    text: str
    content: bytes
    headers: dict[str, str] = field(default_factory=dict)

    def json(self) -> Any:
        import json

        return json.loads(self.text)


def _is_ip_blocked(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_external_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError(f"不支持的链接协议: {parsed.scheme or '空'}")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise UnsafeURLError("链接缺少有效域名")
    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".local") or hostname.endswith(".internal"):
        raise UnsafeURLError("禁止访问本地或内网地址")
    if _is_ip_blocked(hostname):
        raise UnsafeURLError("禁止访问私有或保留 IP 地址")
    return url


async def verify_dns_not_private(url: str) -> None:
    """Resolve hostname and ensure it does not map to a private/loopback IP."""
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise UnsafeURLError("无效域名")
    try:
        ipaddress.ip_address(hostname)
        if _is_ip_blocked(hostname):
            raise UnsafeURLError("禁止访问私有或保留 IP 地址")
        return
    except ValueError:
        pass

    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        # Let downstream HTTP client report DNS failure normally
        return
    for _, _, _, _, sockaddr in infos:
        ip_str = sockaddr[0]
        if _is_ip_blocked(ip_str):
            raise UnsafeURLError(f"域名解析到受限地址: {hostname}")


COOKIE_ATTR_NAMES = {
    "domain",
    "path",
    "expires",
    "max-age",
    "samesite",
    "priority",
    "secure",
    "httponly",
    "partitioned",
}


def normalize_cookie_header(raw_cookies: str | None) -> str:
    """Convert raw Set-Cookie or yt-dlp cookie strings into a clean HTTP Cookie request header."""
    if not raw_cookies:
        return ""
    pairs: dict[str, str] = {}
    for seg in raw_cookies.split(";"):
        seg = seg.strip()
        if "=" not in seg:
            continue
        k, v = seg.split("=", 1)
        key = k.strip()
        if not key or key.lower() in COOKIE_ATTR_NAMES:
            continue
        val = v.strip().strip('"')
        pairs[key] = val
    return "; ".join(f"{k}={v}" for k, v in pairs.items())


def default_headers(mobile: bool = False, extra: dict[str, str] | None = None) -> dict[str, str]:
    ua = MOBILE_IOS_USER_AGENT if mobile else DESKTOP_USER_AGENT
    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
        "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    if extra:
        for k, v in extra.items():
            if v is not None:
                headers[k] = v
    return headers


async def fetch_url(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    mobile: bool = False,
    impersonate: bool = True,
    timeout: float = 20.0,
    follow_redirects: bool = True,
) -> FetchResponse:
    validate_external_url(url)
    merged_headers = default_headers(mobile=mobile, extra=headers)

    if impersonate and HAS_CURL_CFFI and CurlAsyncSession is not None:
        profile = "safari_ios" if mobile else "chrome"
        try:
            async with CurlAsyncSession(impersonate=profile, timeout=timeout) as session:
                resp = await session.get(
                    url,
                    headers=merged_headers,
                    allow_redirects=follow_redirects,
                )
                content = resp.content or b""
                text = resp.text if hasattr(resp, "text") else content.decode("utf-8", errors="replace")
                final_url = str(resp.url)
                validate_external_url(final_url)
                return FetchResponse(
                    status_code=int(resp.status_code),
                    url=final_url,
                    text=text,
                    content=content,
                    headers={k.lower(): v for k, v in resp.headers.items()},
                )
        except UnsafeURLError:
            raise
        except Exception:
            # Fallback to httpx if curl_cffi profile fails on a particular host
            pass

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=follow_redirects,
    ) as client:
        resp = await client.get(url, headers=merged_headers)
        final_url = str(resp.url)
        validate_external_url(final_url)
        return FetchResponse(
            status_code=resp.status_code,
            url=final_url,
            text=resp.text,
            content=resp.content,
            headers={k.lower(): v for k, v in resp.headers.items()},
        )


async def resolve_short_url(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    mobile: bool = True,
    timeout: float = 15.0,
) -> str:
    """Resolve short-link redirects safely without downloading huge bodies."""
    validate_external_url(url)
    merged_headers = default_headers(mobile=mobile, extra=headers)
    current = url
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        for _ in range(8):
            validate_external_url(current)
            try:
                resp = await client.get(current, headers=merged_headers)
            except Exception:
                return current
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    break
                next_url = str(httpx.URL(current).join(loc))
                validate_external_url(next_url)
                current = next_url
                continue
            break
    return current


async def probe_url_ok(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
) -> tuple[bool, int | None, str | None]:
    """Quickly check whether a media URL is accessible and optionally return content-length and content-type."""
    validate_external_url(url)
    req_headers = default_headers(mobile=False, extra=headers)
    req_headers["Range"] = "bytes=0-0"
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            resp = await client.get(url, headers=req_headers)
            if resp.status_code in (200, 206):
                ctype = resp.headers.get("content-type", "")
                if "text/html" in ctype.lower():
                    return False, None, ctype
                size: int | None = None
                content_range = resp.headers.get("content-range", "")
                if "/" in content_range:
                    total_part = content_range.rsplit("/", 1)[-1].strip()
                    if total_part.isdigit():
                        size = int(total_part)
                elif resp.headers.get("content-length", "").isdigit():
                    size = int(resp.headers["content-length"])
                return True, size, ctype
            return False, None, None
    except Exception:
        return False, None, None
