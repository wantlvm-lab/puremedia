from __future__ import annotations

import json
import os
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from backend.models import Platform

PROJECT_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIR = PROJECT_ROOT / "frontend"
SETTINGS_FILE = PROJECT_ROOT / ".puremedia_settings.json"
TEMP_WORK_DIR = Path(tempfile.gettempdir()) / "puremedia_work"
TEMP_WORK_DIR.mkdir(parents=True, exist_ok=True)


def get_deploy_mode() -> Literal["local", "public"]:
    raw = os.getenv("PUREMEDIA_MODE", "local").strip().lower()
    return "public" if raw == "public" else "local"


def is_public_mode() -> bool:
    return get_deploy_mode() == "public"


def get_cors_origins() -> list[str]:
    raw = os.getenv("PUREMEDIA_CORS_ORIGINS", "*").strip()
    if not raw or raw == "*":
        return ["*"]
    origins = [item.strip() for item in raw.split(",") if item.strip()]
    return origins or ["*"]


def get_max_concurrent_jobs() -> int:
    default = 4 if is_public_mode() else 8
    raw = os.getenv("PUREMEDIA_MAX_CONCURRENT_JOBS", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    return default


def get_rate_limit_per_minute() -> int:
    default = 30 if is_public_mode() else 0
    raw = os.getenv("PUREMEDIA_RATE_LIMIT_PER_MIN", "").strip()
    if raw.isdigit():
        return int(raw)
    return default

DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/134.0.0.0 Safari/537.36"
)

MOBILE_IOS_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_3 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/18.3 Mobile/15E148 Safari/604.1"
)

PLATFORM_NAMES: dict[Platform, str] = {
    Platform.YOUTUBE: "YouTube",
    Platform.X: "X (Twitter)",
    Platform.TIKTOK: "TikTok",
    Platform.DOUYIN: "抖音",
    Platform.XIAOHONGSHU: "小红书",
    Platform.UNKNOWN: "未知平台",
}

PLATFORM_REFERERS: dict[Platform, str] = {
    Platform.YOUTUBE: "https://www.youtube.com/",
    Platform.X: "https://x.com/",
    Platform.TIKTOK: "https://www.tiktok.com/",
    Platform.DOUYIN: "https://www.douyin.com/",
    Platform.XIAOHONGSHU: "https://www.xiaohongshu.com/",
    Platform.UNKNOWN: "",
}


def find_executable(name: str) -> str | None:
    """Locate a binary cross-platform, preferring project venv or PATH/Homebrew."""
    candidates = [
        PROJECT_ROOT / ".venv" / "bin" / name,
        PROJECT_ROOT / ".venv" / "Scripts" / f"{name}.exe",
        PROJECT_ROOT / ".venv" / "Scripts" / name,
    ]
    for venv_bin in candidates:
        if venv_bin.exists() and os.access(venv_bin, os.X_OK):
            return str(venv_bin)
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        candidate = Path(prefix) / name
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


@dataclass
class TokenRecord:
    token: str
    url: str
    platform: Platform
    filename: str
    ext: str
    mime_type: str
    headers: dict[str, str] = field(default_factory=dict)
    backup_urls: list[str] = field(default_factory=list)
    download_mode: Literal["direct", "ytdlp_merge", "ytdlp_audio", "ffmpeg_gif"] = "direct"
    source_url: str | None = None
    ytdlp_format: str | None = None
    audio_format: str | None = None
    gif_max_width: int | None = None
    gif_fps: int = 20
    cookie: str | None = None
    browser_cookies: str | None = None
    created_at: float = field(default_factory=time.time)


class MediaTokenStore:
    """In-memory TTL registry for extracted media URLs (prevents arbitrary SSRF proxying)."""

    def __init__(self, ttl_seconds: int = 7200, max_entries: int = 5000) -> None:
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._store: dict[str, TokenRecord] = {}
        self._lock = threading.Lock()

    def register(
        self,
        *,
        url: str,
        platform: Platform,
        filename: str,
        ext: str,
        mime_type: str,
        headers: dict[str, str] | None = None,
        backup_urls: list[str] | None = None,
        download_mode: Literal["direct", "ytdlp_merge", "ytdlp_audio", "ffmpeg_gif"] = "direct",
        source_url: str | None = None,
        ytdlp_format: str | None = None,
        audio_format: str | None = None,
        gif_max_width: int | None = None,
        gif_fps: int = 20,
        cookie: str | None = None,
        browser_cookies: str | None = None,
    ) -> str:
        token = secrets.token_urlsafe(18)
        record = TokenRecord(
            token=token,
            url=url,
            platform=platform,
            filename=filename,
            ext=ext,
            mime_type=mime_type,
            headers=dict(headers or {}),
            backup_urls=list(backup_urls or []),
            download_mode=download_mode,
            source_url=source_url,
            ytdlp_format=ytdlp_format,
            audio_format=audio_format,
            gif_max_width=gif_max_width,
            gif_fps=gif_fps,
            cookie=cookie,
            browser_cookies=browser_cookies,
        )
        with self._lock:
            self._prune_locked()
            self._store[token] = record
        return token

    def get(self, token: str) -> TokenRecord | None:
        with self._lock:
            rec = self._store.get(token)
            if rec is None:
                return None
            if time.time() - rec.created_at > self._ttl:
                self._store.pop(token, None)
                return None
            return rec

    def _prune_locked(self) -> None:
        now = time.time()
        expired = [k for k, v in self._store.items() if now - v.created_at > self._ttl]
        for k in expired:
            self._store.pop(k, None)
        if len(self._store) >= self._max_entries:
            oldest = sorted(self._store.items(), key=lambda item: item[1].created_at)
            for k, _ in oldest[: len(self._store) - self._max_entries + 200]:
                self._store.pop(k, None)


class SettingsManager:
    """Persists optional per-platform cookies and user preferences locally with 0600 permissions."""

    VALID_COOKIE_PLATFORMS = {"youtube", "x", "tiktok", "douyin", "xiaohongshu"}
    VALID_BROWSERS = {"chrome", "safari", "firefox", "edge", "brave", "chromium", "opera", "vivaldi"}

    def __init__(self, path: Path = SETTINGS_FILE) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._cookies: dict[str, str] = {}
        self._browser_cookies: str | None = None
        self._prefer_mp4: bool = True
        self._allow_third_party_apis: bool = False
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cookies = raw.get("cookies", {})
                if isinstance(cookies, dict):
                    self._cookies = {
                        k: str(v).strip()
                        for k, v in cookies.items()
                        if k in self.VALID_COOKIE_PLATFORMS and str(v).strip()
                    }
                browser = raw.get("browser_cookies")
                if isinstance(browser, str) and browser.lower() in self.VALID_BROWSERS:
                    self._browser_cookies = browser.lower()
                if isinstance(raw.get("prefer_mp4"), bool):
                    self._prefer_mp4 = raw["prefer_mp4"]
                if isinstance(raw.get("allow_third_party_apis"), bool):
                    self._allow_third_party_apis = raw["allow_third_party_apis"]
        except Exception:
            pass

    def _save_locked(self) -> None:
        payload = {
            "cookies": self._cookies,
            "browser_cookies": self._browser_cookies,
            "prefer_mp4": self._prefer_mp4,
            "allow_third_party_apis": self._allow_third_party_apis,
        }
        self._path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass

    def get_cookie(self, platform: Platform, override: dict[str, str] | None = None) -> str | None:
        key = platform.value
        if override and key in override and override[key].strip():
            return override[key].strip()
        with self._lock:
            return self._cookies.get(key) or None

    def get_browser_cookies(self, override: str | None = None) -> str | None:
        if override is not None:
            cleaned = override.strip().lower()
            return cleaned if cleaned in self.VALID_BROWSERS else None
        with self._lock:
            return self._browser_cookies

    @property
    def prefer_mp4(self) -> bool:
        with self._lock:
            return self._prefer_mp4

    @property
    def allow_third_party_apis(self) -> bool:
        with self._lock:
            return self._allow_third_party_apis

    def get_allow_third_party_apis(self, override: bool | None = None) -> bool:
        if override is not None:
            return bool(override)
        with self._lock:
            return self._allow_third_party_apis

    def update(
        self,
        *,
        cookies: dict[str, str] | None = None,
        browser_cookies: str | None = None,
        browser_cookies_set: bool = False,
        prefer_mp4: bool | None = None,
        allow_third_party_apis: bool | None = None,
    ) -> None:
        with self._lock:
            if cookies is not None:
                for key, value in cookies.items():
                    if key not in self.VALID_COOKIE_PLATFORMS:
                        continue
                    cleaned = value.strip()
                    if cleaned:
                        self._cookies[key] = cleaned
                    else:
                        self._cookies.pop(key, None)
            if browser_cookies_set:
                if browser_cookies and browser_cookies.strip().lower() in self.VALID_BROWSERS:
                    self._browser_cookies = browser_cookies.strip().lower()
                else:
                    self._browser_cookies = None
            if prefer_mp4 is not None:
                self._prefer_mp4 = prefer_mp4
            if allow_third_party_apis is not None:
                self._allow_third_party_apis = bool(allow_third_party_apis)
            self._save_locked()

    def configured_summary(self) -> dict[str, bool]:
        with self._lock:
            return {p: bool(self._cookies.get(p)) for p in sorted(self.VALID_COOKIE_PLATFORMS)}


token_store = MediaTokenStore()
settings_manager = SettingsManager()
