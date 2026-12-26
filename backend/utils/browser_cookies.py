from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from typing import Any, Iterable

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

CHROMIUM_BASED_BROWSERS: set[str] = {
    "chrome",
    "edge",
    "brave",
    "chromium",
    "vivaldi",
    "opera",
}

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

_SKIPPED_PROFILE_NAMES = {"guest profile", "system profile", "snapshots"}


class BrowserCookieImportError(RuntimeError):
    """Raised when reading cookies from a local browser fails."""


@dataclass
class PlatformCookieImportResult:
    platform: str
    found: bool
    count: int
    logged_in_hint: bool
    cookie_value: str | None = None


class _CaptureLogger:
    """Logger compatible with yt-dlp's YDLLogger (accepts arbitrary kwargs like only_once)."""

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def debug(self, msg: str, *args: Any, **kwargs: Any) -> None:
        pass

    def info(self, msg: str, *args: Any, **kwargs: Any) -> None:
        pass

    def warning(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.warnings.append(str(msg))

    def error(self, msg: str, *args: Any, **kwargs: Any) -> None:
        self.errors.append(str(msg))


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


def _normalize_cookie_expires(raw_expires: int | float | None) -> int | None:
    """Convert Chromium FILETIME microseconds (since 1601) to Unix epoch seconds when needed."""
    if not raw_expires or raw_expires <= 0:
        return None
    val = int(raw_expires)
    if val > 10_000_000_000_000:
        unix_sec = (val // 1_000_000) - 11_644_473_600
        return unix_sec if unix_sec > 0 else None
    return val


def _format_netscape_cookies(cookies: list[Cookie]) -> str:
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        domain = c.domain or ".youtube.com"
        include_sub = "TRUE" if domain.startswith(".") else "FALSE"
        path = c.path or "/"
        secure = "TRUE" if c.secure else "FALSE"
        norm_exp = _normalize_cookie_expires(c.expires)
        expires = str(norm_exp) if norm_exp else "0"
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
            exp = _normalize_cookie_expires(c.expires)
            if exp is not None and exp < ts:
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
                _normalize_cookie_expires(c.expires) or 0,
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


def _copy_sqlite_with_sidecars(db_path: Path, tmpdir: Path) -> Path:
    """Copy a SQLite DB along with WAL/SHM/journal sidecar files so freshly written cookies are included."""
    dst = tmpdir / "cookies.sqlite"
    shutil.copy2(db_path, dst)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists() and sidecar.is_file():
            try:
                shutil.copy2(sidecar, Path(f"{dst}{suffix}"))
            except OSError:
                pass
    return dst


def _effective_db_mtime(db_path: Path) -> float:
    mtimes = [db_path.stat().st_mtime]
    for suffix in ("-wal", "-journal"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            try:
                mtimes.append(sidecar.stat().st_mtime)
            except OSError:
                pass
    return max(mtimes)


def _find_chromium_cookie_dbs(browser_dir: Path, profile: str | None = None) -> list[tuple[str, Path, float]]:
    """Find real user-profile Chromium Cookies SQLite files (excluding extensions/system profiles), newest first."""
    found: list[tuple[str, Path, float]] = []
    if not browser_dir.exists():
        return found

    def _check_profile_dir(pdir: Path, label: str) -> None:
        for rel in (Path("Cookies"), Path("Network") / "Cookies"):
            cand = pdir / rel
            try:
                is_f = cand.is_file()
            except PermissionError:
                raise
            except OSError:
                continue
            if is_f:
                try:
                    found.append((label, cand, _effective_db_mtime(cand)))
                except PermissionError:
                    raise
                except OSError:
                    pass
                return

    if profile:
        p_path = Path(profile)
        target_dir = p_path if p_path.is_absolute() else (browser_dir / profile)
        _check_profile_dir(target_dir, target_dir.name)
        return found

    # Direct Cookies file (Opera / single-profile layouts)
    _check_profile_dir(browser_dir, browser_dir.name)

    # Multi-profile layouts: Default, Profile 1, Profile 2, ...
    try:
        children = list(browser_dir.iterdir())
    except PermissionError:
        raise
    except OSError:
        children = []

    for child in children:
        try:
            is_d = child.is_dir()
        except PermissionError:
            raise
        except OSError:
            continue
        if not is_d:
            continue
        if child.name.lower() in _SKIPPED_PROFILE_NAMES:
            continue
        _check_profile_dir(child, child.name)

    found.sort(key=lambda item: item[2], reverse=True)
    return found


def _extract_chromium_multi_profile_sync(
    browser: str,
    platforms: list[str],
    profile: str | None = None,
) -> dict[str, PlatformCookieImportResult]:
    """Scan all Chromium profiles (with WAL sidecars), decrypt only target domains, and pick best profile per platform."""
    from yt_dlp.cookies import (
        _get_chromium_based_browser_settings,
        _get_column_names,
        _process_chrome_cookie,
        get_cookie_decryptor,
    )

    logger = _CaptureLogger()
    config = _get_chromium_based_browser_settings(browser)
    browser_dir = Path(config["browser_dir"])
    dbs = _find_chromium_cookie_dbs(browser_dir, profile=profile)
    if not dbs:
        bname = BROWSER_DISPLAY_NAMES.get(browser, browser)
        raise BrowserCookieImportError(
            f"未在本机找到 {bname} 的 Cookie 数据库，请确认已安装该浏览器并打开过对应网站。"
        )

    # Build SQL WHERE clause limited strictly to the requested platform domains
    all_domains: list[str] = []
    for p in platforms:
        all_domains.extend(PLATFORM_COOKIE_DOMAINS.get(p, ()))
    where_clauses = " OR ".join(["host_key LIKE ?" for _ in all_domains])
    where_params = [f"%{dom}%" for dom in all_domains]

    decryptors_by_ver: dict[int, Any] = {}
    best_per_platform: dict[str, tuple[tuple[int, int, float], PlatformCookieImportResult]] = {}
    total_rows_seen = 0
    total_decrypted = 0
    total_failed = 0

    for _prof_name, db_path, db_mtime in dbs:
        with tempfile.TemporaryDirectory(prefix="pm_cookies_") as tmpdir:
            conn: sqlite3.Connection | None = None
            try:
                copied = _copy_sqlite_with_sidecars(db_path, Path(tmpdir))
                conn = sqlite3.connect(str(copied))
                cur = conn.cursor()
                meta_row = cur.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
                meta_version = int(meta_row[0]) if meta_row else 0

                if meta_version not in decryptors_by_ver:
                    decryptors_by_ver[meta_version] = get_cookie_decryptor(
                        config["browser_dir"],
                        config["keyring_name"],
                        logger,
                        keyring=None,
                        meta_version=meta_version,
                    )
                decryptor = decryptors_by_ver[meta_version]

                conn.text_factory = bytes
                col_names = _get_column_names(cur, "cookies")
                secure_col = "is_secure" if "is_secure" in col_names else "secure"
                rows = cur.execute(
                    f"SELECT host_key, name, value, encrypted_value, path, expires_utc, {secure_col} "
                    f"FROM cookies WHERE {where_clauses}",
                    where_params,
                ).fetchall()

                jar = CookieJar()
                for row in rows:
                    total_rows_seen += 1
                    _, cookie = _process_chrome_cookie(decryptor, *row)
                    if cookie is None:
                        total_failed += 1
                        continue
                    total_decrypted += 1
                    jar.set_cookie(cookie)

                prof_results = extract_platform_cookies_from_jar(jar, platforms)
                for plat, res in prof_results.items():
                    if not res.found:
                        continue
                    rank = (1 if res.logged_in_hint else 0, res.count, db_mtime)
                    prev = best_per_platform.get(plat)
                    if prev is None or rank > prev[0]:
                        best_per_platform[plat] = (rank, res)
            except PermissionError:
                raise
            except Exception as exc:
                logger.warning(f"Failed reading profile {_prof_name}: {exc}")
            finally:
                if conn is not None:
                    conn.close()

    # If target domain rows existed in Chrome's DB, but EVERY single one failed decryption,
    # surface a clear macOS Keychain / decryption error instead of misleading "not found"!
    if total_rows_seen > 0 and total_decrypted == 0 and total_failed > 0:
        warn_blob = " ".join(logger.warnings + logger.errors).lower()
        if "no key" in warn_blob or "find-generic-password" in warn_blob or "key is wrong" in warn_blob:
            raise BrowserCookieImportError(
                "读取浏览器加密 Cookie 失败（系统钥匙串未授权）：请在 macOS 弹出的「钥匙串」提示中点击「允许」后重试。"
            )
        raise BrowserCookieImportError(
            f"在 {BROWSER_DISPLAY_NAMES.get(browser, browser)} 中检测到 {total_rows_seen} 条目标 Cookie，但全部解密失败，请检查系统钥匙串授权。"
        )

    final_results: dict[str, PlatformCookieImportResult] = {}
    for plat in platforms:
        if plat in best_per_platform:
            final_results[plat] = best_per_platform[plat][1]
        else:
            final_results[plat] = PlatformCookieImportResult(
                platform=plat,
                found=False,
                count=0,
                logged_in_hint=False,
                cookie_value=None,
            )
    return final_results


def _load_browser_cookie_jar_sync(browser: str, profile: str | None = None) -> CookieJar:
    try:
        from yt_dlp.cookies import extract_cookies_from_browser
    except Exception as exc:
        raise BrowserCookieImportError(f"当前环境未安装 yt-dlp Cookie 模块：{exc}") from exc

    logger = _CaptureLogger()
    return extract_cookies_from_browser(browser, profile=profile or None, logger=logger)


def _import_sync(
    browser: str,
    valid_platforms: list[str],
    profile: str | None = None,
) -> dict[str, PlatformCookieImportResult]:
    try:
        if browser in CHROMIUM_BASED_BROWSERS:
            return _extract_chromium_multi_profile_sync(browser, valid_platforms, profile=profile)
        jar = _load_browser_cookie_jar_sync(browser, profile=profile)
        return extract_platform_cookies_from_jar(jar, valid_platforms)
    except BrowserCookieImportError:
        raise
    except FileNotFoundError as exc:
        bname = BROWSER_DISPLAY_NAMES.get(browser, browser)
        raise BrowserCookieImportError(
            f"未在本机找到 {bname} 的 Cookie 数据库，请确认已安装该浏览器并打开过对应网站。"
        ) from exc
    except PermissionError as exc:
        bname = BROWSER_DISPLAY_NAMES.get(browser, browser)
        if browser == "safari":
            raise BrowserCookieImportError(
                "macOS 限制读取 Safari Cookie：请在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」中勾选当前运行 PureMedia 的终端，"
                "重启终端后再试，或切换为 Chrome / Edge / Firefox。"
            ) from exc
        raise BrowserCookieImportError(
            f"macOS 拒绝当前终端访问 {bname} 的数据目录：请在「系统设置 → 隐私与安全性 → 完全磁盘访问权限」"
            "（或「App 数据访问」权限）中允许你启动 ./start.sh 的终端应用（如 Ghostty / Terminal / iTerm），重启终端后再试。"
        ) from exc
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

    return await asyncio.to_thread(_import_sync, cleaned_browser, valid_platforms, profile)
