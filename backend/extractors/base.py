from __future__ import annotations

from abc import ABC, abstractmethod
import inspect
from typing import Any, Literal

from backend.config import (
    DESKTOP_USER_AGENT,
    MOBILE_IOS_USER_AGENT,
    PLATFORM_NAMES,
    PLATFORM_REFERERS,
    token_store,
)
from backend.models import ExtractResult, Platform
from backend.utils.http_client import normalize_cookie_header
from backend.utils.media_probe import generate_random_filename, guess_mime_type, normalize_ext
from backend.utils.url_parser import ParsedTarget
from backend.utils.ytdlp_runner import ProgressCallback


class ExtractionError(RuntimeError):
    def __init__(self, message: str, *, needs_cookie: bool = False) -> None:
        super().__init__(message)
        self.needs_cookie = needs_cookie


class BaseExtractor(ABC):
    platform: Platform = Platform.UNKNOWN

    @property
    def platform_name(self) -> str:
        return PLATFORM_NAMES.get(self.platform, "未知平台")

    def build_download_headers(
        self,
        *,
        mobile: bool = False,
        referer: str | None = None,
        cookie: str | None = None,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        headers = {
            "User-Agent": MOBILE_IOS_USER_AGENT if mobile else DESKTOP_USER_AGENT,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        ref = referer if referer is not None else PLATFORM_REFERERS.get(self.platform, "")
        if ref:
            headers["Referer"] = ref
        if cookie:
            headers["Cookie"] = cookie
        if extra:
            headers.update(extra)
        return headers

    def merge_ytdlp_format_headers(
        self,
        base_headers: dict[str, str],
        fmt: dict[str, object],
    ) -> dict[str, str]:
        merged = dict(base_headers)
        raw_hdrs = fmt.get("http_headers")
        if isinstance(raw_hdrs, dict):
            merged.update({str(k): str(v) for k, v in raw_hdrs.items()})
        raw_cookies = fmt.get("cookies")
        if raw_cookies:
            cleaned = normalize_cookie_header(str(raw_cookies))
            if cleaned:
                existing = merged.get("Cookie", "")
                merged["Cookie"] = f"{existing}; {cleaned}" if existing else cleaned
        return merged

    def register_token(
        self,
        *,
        url: str,
        title: str,
        ext: str = "mp4",
        suffix: str = "",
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
        norm_ext = normalize_ext(ext)
        filename = generate_random_filename(norm_ext)
        mime_type = guess_mime_type(norm_ext)
        return token_store.register(
            url=url,
            platform=self.platform,
            filename=filename,
            ext=norm_ext,
            mime_type=mime_type,
            headers=headers if headers is not None else self.build_download_headers(cookie=cookie),
            backup_urls=backup_urls,
            download_mode=download_mode,
            source_url=source_url,
            ytdlp_format=ytdlp_format,
            audio_format=audio_format,
            gif_max_width=gif_max_width,
            gif_fps=gif_fps,
            cookie=cookie,
            browser_cookies=browser_cookies,
        )

    def register_preview_asset(
        self,
        url: str | None,
        *,
        title: str = "preview",
        ext: str = "jpg",
        headers: dict[str, str] | None = None,
        backup_urls: list[str] | None = None,
        cookie: str | None = None,
    ) -> str | None:
        if not url:
            return None
        return self.register_token(
            url=url,
            title=title,
            ext=ext,
            headers=headers,
            backup_urls=backup_urls,
            cookie=cookie,
        )

    async def emit_progress(
        self,
        on_progress: ProgressCallback | None,
        *,
        stage: str,
        percent: float,
        message: str,
        detail: str = "",
    ) -> None:
        if on_progress is None:
            return
        payload: dict[str, Any] = {
            "stage": stage,
            "percent": round(min(max(percent, 0.0), 100.0), 1),
            "message": message,
            "detail": detail,
        }
        try:
            res = on_progress(payload)
            if inspect.isawaitable(res):
                await res
        except Exception:
            pass

    @abstractmethod
    async def extract(
        self,
        target: ParsedTarget,
        *,
        cookie: str | None = None,
        browser_cookies: str | None = None,
        allow_third_party_apis: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> ExtractResult:
        raise NotImplementedError
