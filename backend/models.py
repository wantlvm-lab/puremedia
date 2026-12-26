from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class Platform(str, Enum):
    YOUTUBE = "youtube"
    X = "x"
    TIKTOK = "tiktok"
    DOUYIN = "douyin"
    XIAOHONGSHU = "xiaohongshu"
    UNKNOWN = "unknown"


class MediaType(str, Enum):
    VIDEO = "video"
    GIF = "gif"
    IMAGE = "image"
    AUDIO = "audio"
    LIVE_PHOTO = "live_photo"


class MediaVariant(BaseModel):
    label: str
    quality: str
    ext: str = "mp4"
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    filesize: int | None = None
    filesize_approx: int | None = None
    vcodec: str | None = None
    acodec: str | None = None
    bitrate: int | None = None
    watermark_free: bool = True
    is_default: bool = False
    download_mode: Literal["direct", "ytdlp_merge", "ytdlp_audio", "ffmpeg_gif"] = "direct"
    token: str
    direct_url: str | None = None


class MediaItem(BaseModel):
    id: str
    type: MediaType
    title: str | None = None
    index: int = 0
    width: int | None = None
    height: int | None = None
    duration: float | None = None
    thumbnail_token: str | None = None
    preview_token: str | None = None
    watermark_free: bool = True
    variants: list[MediaVariant] = Field(default_factory=list)


class AuthorInfo(BaseModel):
    name: str | None = None
    handle: str | None = None
    avatar_token: str | None = None
    url: str | None = None


class ExtractResult(BaseModel):
    platform: Platform
    platform_name: str
    original_input: str
    canonical_url: str
    content_id: str | None = None
    title: str
    description: str | None = None
    author: AuthorInfo | None = None
    published_at: str | None = None
    cover_token: str | None = None
    media_items: list[MediaItem] = Field(default_factory=list)
    extractor_used: str = ""
    warnings: list[str] = Field(default_factory=list)
    stats: dict[str, int | None] = Field(default_factory=dict)


class ExtractRequest(BaseModel):
    input: str = Field(..., min_length=1, max_length=4000, description="视频/图片链接或分享文案")
    cookies: dict[str, str] | None = None
    browser_cookies: str | None = None
    allow_third_party_apis: bool | None = None


class BatchExtractRequest(BaseModel):
    inputs: list[str] = Field(..., min_length=1, max_length=20)
    cookies: dict[str, str] | None = None
    browser_cookies: str | None = None
    allow_third_party_apis: bool | None = None


class BatchExtractItemResult(BaseModel):
    input: str
    ok: bool
    result: ExtractResult | None = None
    error: str | None = None


class ZipDownloadRequest(BaseModel):
    tokens: list[str] = Field(..., min_length=1, max_length=50)
    archive_name: str | None = None


class SettingsUpdateRequest(BaseModel):
    cookies: dict[str, str] | None = None
    browser_cookies: str | None = None
    prefer_mp4: bool | None = None
    allow_third_party_apis: bool | None = None


class SettingsResponse(BaseModel):
    deploy_mode: Literal["local", "public"] = "local"
    configured_cookies: dict[str, bool]
    browser_cookies: str | None = None
    prefer_mp4: bool = True
    allow_third_party_apis: bool = False
    detected_browsers: list[str] = Field(default_factory=list)
    ytdlp_available: bool = False
    ffmpeg_available: bool = False
    ytdlp_version: str | None = None


class BrowserCookieImportRequest(BaseModel):
    browser: str = Field(..., min_length=1, max_length=32)
    platforms: list[str] | None = None
    profile: str | None = None


class PlatformImportSummary(BaseModel):
    found: bool
    count: int
    logged_in_hint: bool


class BrowserCookieImportResponse(BaseModel):
    ok: bool = True
    browser: str
    imported: dict[str, PlatformImportSummary]
    settings: SettingsResponse
