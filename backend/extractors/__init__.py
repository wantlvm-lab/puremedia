from __future__ import annotations

import inspect
from typing import Any

from backend.config import PLATFORM_NAMES, is_public_mode, settings_manager
from backend.extractors.base import BaseExtractor, ExtractionError
from backend.extractors.douyin import DouyinExtractor
from backend.extractors.tiktok import TikTokExtractor
from backend.extractors.twitter import XTwitterExtractor
from backend.extractors.xiaohongshu import XiaohongshuExtractor
from backend.extractors.youtube import YouTubeExtractor
from backend.models import ExtractResult, Platform
from backend.utils.url_parser import parse_and_resolve
from backend.utils.ytdlp_runner import ProgressCallback

EXTRACTORS: dict[Platform, BaseExtractor] = {
    Platform.YOUTUBE: YouTubeExtractor(),
    Platform.X: XTwitterExtractor(),
    Platform.TIKTOK: TikTokExtractor(),
    Platform.DOUYIN: DouyinExtractor(),
    Platform.XIAOHONGSHU: XiaohongshuExtractor(),
}


async def _notify(cb: ProgressCallback | None, payload: dict[str, Any]) -> None:
    if cb is None:
        return
    try:
        res = cb(payload)
        if inspect.isawaitable(res):
            await res
    except Exception:
        pass


async def extract_media(
    raw_input: str,
    *,
    cookies_override: dict[str, str] | None = None,
    browser_cookies_override: str | None = None,
    allow_third_party_apis_override: bool | None = None,
    on_progress: ProgressCallback | None = None,
) -> ExtractResult:
    await _notify(
        on_progress,
        {
            "stage": "detect",
            "percent": 8,
            "message": "正在识别平台并解析短链重定向…",
            "detail": "提取规范链接与作品 ID",
        },
    )
    target = await parse_and_resolve(raw_input)
    extractor = EXTRACTORS.get(target.platform)
    if extractor is None:
        raise ExtractionError(
            "暂不支持该链接所属平台。目前支持：YouTube、X (Twitter)、TikTok、抖音、小红书。"
        )
    platform_name = PLATFORM_NAMES.get(target.platform, target.platform.value)
    await _notify(
        on_progress,
        {
            "stage": "prepare",
            "percent": 16,
            "message": f"已识别平台：{platform_name}，开始提取原始媒体…",
            "detail": target.resolved_url[:80],
        },
    )
    if is_public_mode():
        # Public multi-user mode: NEVER read server-side .puremedia_settings.json or server browser cookies!
        raw_override = (cookies_override or {}).get(target.platform.value, "")
        cookie = raw_override.strip() or None
        browser_cookies = None
        allow_third_party = bool(allow_third_party_apis_override) if allow_third_party_apis_override is not None else False
    else:
        cookie = settings_manager.get_cookie(target.platform, override=cookies_override)
        browser_cookies = settings_manager.get_browser_cookies(override=browser_cookies_override)
        allow_third_party = settings_manager.get_allow_third_party_apis(override=allow_third_party_apis_override)
    result = await extractor.extract(
        target,
        cookie=cookie,
        browser_cookies=browser_cookies,
        allow_third_party_apis=allow_third_party,
        on_progress=on_progress,
    )
    await _notify(
        on_progress,
        {
            "stage": "done",
            "percent": 100,
            "message": f"提取完成：共识别 {len(result.media_items)} 个无水印媒体资源",
            "detail": result.title[:60],
        },
    )
    return result
