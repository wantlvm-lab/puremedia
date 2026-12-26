from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from typing import Iterable

PLATFORM_COOKIE_DOMAINS: dict[str, tuple[str, ...]] = {
    "douyin": ("douyin.com", "iesdouyin.com"),
    "xiaohongshu": ("xiaohongshu.com",),
    "youtube": ("youtube.com",),
    "x": ("x.com", "twitter.com"),
    "tiktok": ("tiktok.com",),
}

# Heuristic auth cookie names to report whether the imported cookies appear logged in
PLATFORM_AUTH_COOKIE_HINTS: dict[str, set[str]] = {
    "douyin": {"sessionid", "sessionid_ss", "sid_tt", "passport_auth_status"},
    "xiaohongshu": {"web_session", "customer-sso-sid", "id_token"},
    "youtube": {"SAPISID", "__Secure-3PAPISID", "__Secure-3PSID", "LOGIN_INFO"},
    "x": {"auth_token", "ct0"},
    "tiktok": {"sessionid", "sessionid_ss", "sid_tt"},
}

SUPPORTED_IMPORT_BROWSERS: tuple[str, ...] = (
    "chrome",
    "safari",
    "edge",
    "firefox",
    "brave",
    "chromium",
    "vivaldi",
    "opera",
)

BROWSER_DISPLAY_NAMES: dict[str, str] = {
    "chrome": "Google Chrome",
    "safari": "Safari",
    "edge": "Microsoft Edge",
    "firefox": "Firefox",
    "brave": "Brave",
    "chromium": "Chromium",
    "vivaldi": "Vivaldi",
    "opera": "Opera",
}


class BrowserCookieImportError(RuntimeError):
    """Raised when reading cookies from a local browser fails."""


@dataclass
class PlatformCookieImportResult:
    platform: str
    found: bool
    count: int
    logged_in_hint: bool
    cookie_value: str | None = None


def detect_installed_browsers() -> list[str]:
    """Best-effort, permission-free check for locally installed desktop browsers."""
    home = Path.home()
    local_app_data = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else None
    app_data = Path(os.environ["APPDATA"]) if os.environ.get("APPDATA") else None

    candidates: dict[str, list[Path]] = {
        "chrome": [
            home / "Library/Application Support/Google/Chrome",
            home / ".config/google-chrome",
            *([local_app_data / "Google/Chrome/User Data"] if local_app_data else []),
        ],
        "safari": [
            home / "Library/Safari",
            home / "Library/Containers/com.apple.Safari",
        ],
        "edge": [
            home / "Library/Application Support/Microsoft Edge",
            home / ".config/microsoft-edge",
            *([local_app_data / "Microsoft/Edge/User Data"] if local_app_data else []),
        ],
        "firefox": [
            home / "Library/Application Support/Firefox",
            home / ".mozilla/firefox",
            *([app_data / "Mozilla/Firefox"] if app_data else []),
        ],
        "brave": [
            home / "Library/Application Support/BraveSoftware/Brave-Browser",
            home / ".config/BraveSoftware/Brave-Browser",
            *([local_app_data / "BraveSoftware/Brave-Browser/User Data"] if local_app_data else []),
        ],
        "chromium": [
            home / "Library/Application Support/Chromium",
            home / ".config/chromium",
            *([local_app_data / "Chromium/User Data"] if local_app_data else []),
        ],
        "vivaldi": [
            home / "Library/Application Support/Vivaldi",
            home / ".config/vivaldi",
            *([local_app_data / "Vivaldi/User Data"] if local_app_data else []),
        ],
        "opera": [
            home / "Library/Application Support/com.operasoftware.Opera",
            home / ".config/opera",
            *([app_data / "Opera Software/Opera Stable"] if app_data else []),
        ],
    }
    found: list[str] = []
    for browser in SUPPORTED_IMPORT_BROWSERS:
        if any(p.exists() for p in candidates.get(browser, [])):
            found.append(browser)
    return found


def _domain_matches(cookie_domain: str, allowed_domains: tuple[str, ...]) -> bool:
    host = (cookie_domain or "").strip().lower().lstrip(".")
    if not host:
        return False
    for allowed in allowed_domains:
        if host == allowed or host.endswith(f".{allowed}"):
            return True
    return False


def _domain_priority(cookie_domain: str, allowed_domains: tuple[str, ...]) -> int:
    host = (cookie_domain or "").strip().lower().lstrip(".")
    for idx, allowed in enumerate(allowed_domains):
        if host == allowed or host.endswith(f".{allowed}"):
            return len(allowed_domains) - idx
    return 0


def _format_netscape_cookies(cookies: list[Cookie]) -> str:
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        domain = c.domain or ".youtube.com"
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = c.path or "/"
        secure = "TRUE" if c.secure else "FALSE"
        expires = str(int(c.expires)) if c.expires else "0"
        lines.append(f"{domain}\t{include_sub}\t{path}\t{secure}\t{expires}\t{c.name}\t{c.value}")
    return "\n".join(lines) + "\n"


def extract_platform_cookies_from_jar(
    jar: CookieJar | Iterable[Cookie],
    platforms: Iterable[str],
    *,
    now: float | None = None,
) -> dict[str, PlatformCookieImportResult]:
    """Filter a CookieJar strictly to the requested PureMedia platforms."""
    ts = time.time() if now is None else now
    requested = [p for p in platforms if p in PLATFORM_COOKIE_DOMAINS]
    all_cookies = list(jar)
    results: dict[str, PlatformCookieImportResult] = {}

    for platform in requested:
        allowed_domains = PLATFORM_COOKIE_DOMAINS[platform]
        matched: list[Cookie] = []
        for c in all_cookies:
            if not c.name or c.value is None or c.value == "":
                continue
            if c.expires and c.expires > 0 and c.expires < ts:
                continue
            if _domain_matches(c.domain, allowed_domains):
                matched.append(c)

        if not matched:
            results[platform] = PlatformCookieImportResult(
                platform=platform,
                found=False,
                count=0,
                logged_in_hint=False,
                cookie_value=None,
            )
            continue

        # Sort so primary domain (e.g. x.com over twitter.com, douyin.com over iesdouyin.com) wins on duplicate names
        matched.sort(
            key=lambda c: (
                _domain_priority(c.domain, allowed_domains),
                len((c.domain or "").lstrip(".")),
                int(c.expires or 0),
            ),
            reverse=True,
        )

        deduped_by_name: dict[str, Cookie] = {}
        for c in matched:
            if c.name not in deduped_by_name:
                deduped_by_name[c.name] = c

        auth_hints = PLATFORM_AUTH_COOKIE_HINTS.get(platform, set())
        logged_in = any(name in auth_hints for name in deduped_by_name)

        if platform == "youtube":
            # Netscape format lets yt-dlp compute SAPISIDHASH and authenticate properly
            serialized = _format_netscape_cookies(list(deduped_by_name.values()))
        else:
            serialized = "; ".join(f"{name}={c.value}" for name, c in deduped_by_name.items())

        results[platform] = PlatformCookieImportResult(
            platform=platform,
            found=True,
            count=len(deduped_by_name),
            logged_in_hint=logged_in,
            cookie_value=serialized,
        )

    return results


def _load_browser_cookie_jar_sync(browser: str, profile: str | None = None) -> CookieJar:
    try:
        from yt_dlp.cookies import extract_cookies_from_browser
    except Exception as exc:
        raise BrowserCookieImportError(f"当前环境未安装 yt-dlp Cookie 模块：{exc}") from exc

    class _SilentLogger:
        def debug(self, msg: str) -> None:
            pass

        def info(self, msg: str) -> None:
            pass

        def warning(self, msg: str) -> None:
            pass

        def error(self, msg: str) -> None:
            pass

    try:
        return extract_cookies_from_browser(browser, profile=profile or None, logger=_SilentLogger())
    except FileNotFoundError as exc:
        bname = BROWSER_DISPLAY_NAMES.get(browser, browser)
        raise BrowserCookieImportError(
            f"未在本机找到 {bname} 的 Cookie 数据库，请确认已安装该浏览器并打开过对应网站。"
        ) from exc
    except PermissionError as exc:
        if browser == "safari":
            raise BrowserCookieImportError(
                "macOS 限制读取 Safari Cookie：请在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」中勾选终端，"
                "或切换为 Chrome / Edge / Firefox 后重试。"
            ) from exc
        raise BrowserCookieImportError(f"无权读取浏览器 Cookie 数据库：{exc}") from exc
    except Exception as exc:
        msg = str(exc)
        low = msg.lower()
        if "operation not permitted" in low or "permission denied" in low:
            if browser == "safari":
                raise BrowserCookieImportError(
                    "macOS 限制读取 Safari Cookie：请授予终端「完全磁盘访问权限」，或切换为 Chrome / Edge / Firefox。"
                ) from exc
            raise BrowserCookieImportError(f"读取浏览器 Cookie 权限不足：{msg}") from exc
        if "keychain" in low or "safe storage" in low or "decrypt" in low or "password" in low or "user canceled" in low:
            raise BrowserCookieImportError(
                "读取浏览器加密 Cookie 被系统拒绝：请在 macOS 弹出的「钥匙串」授权框中点击「允许」后重试。"
            ) from exc
        raise BrowserCookieImportError(f"从 {BROWSER_DISPLAY_NAMES.get(browser, browser)} 读取 Cookie 失败：{msg}") from exc


async def import_cookies_from_local_browser(
    browser: str,
    platforms: Iterable[str] | None = None,
    *,
    profile: str | None = None,
) -> dict[str, PlatformCookieImportResult]:
    cleaned_browser = (browser or "").strip().lower()
    if cleaned_browser not in SUPPORTED_IMPORT_BROWSERS:
        raise BrowserCookieImportError(f"不支持的浏览器：{browser}")
    target_platforms = list(platforms) if platforms else list(PLATFORM_COOKIE_DOMAINS.keys())
    valid_platforms = [p for p in target_platforms if p in PLATFORM_COOKIE_DOMAINS]
    if not valid_platforms:
        raise BrowserCookieImportError("未指定有效的目标平台")

    jar = await asyncio.to_thread(_load_browser_cookie_jar_sync, cleaned_browser, profile)
    return extract_platform_cookies_from_jar(jar, valid_platforms)
