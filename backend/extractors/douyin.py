from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import unquote

from backend.extractors.base import BaseExtractor, ExtractionError
from backend.models import AuthorInfo, ExtractResult, MediaItem, MediaType, MediaVariant, Platform
from backend.utils.http_client import fetch_url
from backend.utils.media_probe import format_resolution_tag, guess_ext_from_url, normalize_ext
from backend.utils.url_parser import ParsedTarget
from backend.utils.ytdlp_runner import ProgressCallback, YtDlpError, extract_info

ROUTER_DATA_RE = re.compile(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*(?:;</script>|</script>)", re.DOTALL)
RENDER_DATA_RE = re.compile(r'<script[^>]+id=["\']RENDER_DATA["\'][^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE)


def strip_douyin_watermark(url: str) -> str:
    """Convert watermarked Douyin playwm URLs to watermark-free play URLs."""
    cleaned = url.replace("/playwm/", "/play/").replace("playwm?", "play?")
    # Upgrade ratio query parameter to 1080p if downgraded to 720p
    cleaned = re.sub(r"([?&])ratio=720p(&|$)", r"\1ratio=1080p\2", cleaned)
    return cleaned


def _find_aweme_item(obj: Any) -> dict[str, Any] | None:
    """Recursively locate the Douyin aweme detail dict inside _ROUTER_DATA or RENDER_DATA."""
    if isinstance(obj, dict):
        if "item_list" in obj and isinstance(obj["item_list"], list) and obj["item_list"]:
            first = obj["item_list"][0]
            if isinstance(first, dict) and ("video" in first or "images" in first or "aweme_id" in first):
                return first
        if "aweme_detail" in obj and isinstance(obj["aweme_detail"], dict):
            return obj["aweme_detail"]
        if "aweme" in obj and isinstance(obj["aweme"], dict):
            detail = obj["aweme"].get("detail")
            if isinstance(detail, dict) and ("video" in detail or "images" in detail or "awemeId" in detail):
                return detail
        for val in obj.values():
            found = _find_aweme_item(val)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for el in obj:
            found = _find_aweme_item(el)
            if found is not None:
                return found
    return None


def _pick_best_image_url(url_list: list[str]) -> tuple[str, list[str]]:
    """Prefer watermark-free jpeg/png/webp over watermarked or heic URLs and keep fallbacks."""
    cleaned = [str(u) for u in url_list if u]
    if not cleaned:
        return "", []

    def _score(u: str) -> tuple[int, int]:
        low = u.lower()
        clean_bonus = 0 if ("-water" in low or "watermark" in low) else 1
        if ".heic" in low or "format=heic" in low:
            fmt_score = 0
        elif ".png" in low:
            fmt_score = 4
        elif ".jpeg" in low or ".jpg" in low:
            fmt_score = 3
        elif ".webp" in low:
            fmt_score = 2
        else:
            fmt_score = 1
        return (clean_bonus, fmt_score)

    ranked = sorted(cleaned, key=_score, reverse=True)
    return ranked[0], ranked[1:]


class DouyinExtractor(BaseExtractor):
    platform = Platform.DOUYIN

    async def extract(
        self,
        target: ParsedTarget,
        *,
        cookie: str | None = None,
        browser_cookies: str | None = None,
        allow_third_party_apis: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> ExtractResult:
        aweme_id = target.content_id
        errors: list[str] = []

        # Strategy 1: Mobile share page (iesdouyin.com) -> window._ROUTER_DATA (works without cookies on most public items!)
        if aweme_id:
            await self.emit_progress(
                on_progress,
                stage="douyin_mobile",
                percent=32,
                message="正在解析抖音作品页面与无水印原画流…",
                detail="直连抖音移动分享页",
            )
            is_note = "/note/" in target.resolved_url.lower() or "/slides/" in target.resolved_url.lower()
            share_urls = (
                [
                    f"https://www.iesdouyin.com/share/note/{aweme_id}/",
                    f"https://www.iesdouyin.com/share/video/{aweme_id}/",
                ]
                if is_note
                else [
                    f"https://www.iesdouyin.com/share/video/{aweme_id}/",
                    f"https://www.iesdouyin.com/share/note/{aweme_id}/",
                ]
            )
            for share_url in share_urls:
                try:
                    resp = await fetch_url(
                        share_url,
                        headers=self.build_download_headers(mobile=True, referer="https://www.iesdouyin.com/", cookie=cookie),
                        mobile=True,
                        impersonate=True,
                        timeout=20.0,
                    )
                    m = ROUTER_DATA_RE.search(resp.text)
                    if not m:
                        errors.append(f"iesdouyin({share_url}): 未找到 _ROUTER_DATA")
                        continue
                    router_data = json.loads(m.group(1))
                    item = _find_aweme_item(router_data)
                    if item:
                        return self.parse_aweme_item(item, target=target, extractor_name="douyin-mobile-router", cookie=cookie)
                    errors.append(f"iesdouyin({share_url}): 作品可能已删除或设为私密")
                except Exception as exc:
                    errors.append(f"iesdouyin: {exc}")

        # Strategy 2: Desktop page RENDER_DATA (especially when user configured Douyin Cookie)
        if aweme_id and cookie:
            await self.emit_progress(
                on_progress,
                stage="douyin_desktop",
                percent=58,
                message="正在使用 Cookie 请求抖音桌面页面…",
            )
            desktop_urls = (
                [f"https://www.douyin.com/note/{aweme_id}", f"https://www.douyin.com/video/{aweme_id}"]
                if ("/note/" in target.resolved_url.lower() or "/slides/" in target.resolved_url.lower())
                else [f"https://www.douyin.com/video/{aweme_id}", f"https://www.douyin.com/note/{aweme_id}"]
            )
            for desktop_url in desktop_urls:
                try:
                    resp = await fetch_url(
                        desktop_url,
                        headers=self.build_download_headers(mobile=False, referer="https://www.douyin.com/", cookie=cookie),
                        mobile=False,
                        impersonate=True,
                        timeout=20.0,
                    )
                    m_render = RENDER_DATA_RE.search(resp.text)
                    if m_render:
                        decoded = unquote(m_render.group(1))
                        render_data = json.loads(decoded)
                        item = _find_aweme_item(render_data)
                        if item:
                            return self.parse_aweme_item(item, target=target, extractor_name="douyin-render-data", cookie=cookie)
                except Exception as exc:
                    errors.append(f"desktop: {exc}")

        # Strategy 3: yt-dlp fallback
        await self.emit_progress(
            on_progress,
            stage="ytdlp",
            percent=75,
            message="正在尝试本机 yt-dlp 解析抖音视频…",
        )
        try:
            info = await extract_info(
                target.resolved_url,
                cookie_header=cookie,
                browser_cookies=browser_cookies,
                on_progress=on_progress,
            )
            return self.parse_ytdlp_info(info, target=target, cookie=cookie, browser_cookies=browser_cookies)
        except YtDlpError as exc:
            errors.append(f"yt-dlp: {exc}")

        raise ExtractionError(
            "抖音解析失败：可能触发了抖音风控验证，或作品已删除/私密。"
            "请在右上角「设置」中粘贴抖音浏览器 Cookie 或开启浏览器 Cookie 读取后重试。"
            f"（详情：{'; '.join(errors[-2:])}）",
            needs_cookie=True,
        )

    def parse_aweme_item(
        self,
        item: dict[str, Any],
        *,
        target: ParsedTarget,
        extractor_name: str = "douyin-mobile-router",
        cookie: str | None = None,
    ) -> ExtractResult:
        aweme_id = str(item.get("aweme_id") or item.get("awemeId") or target.content_id or "")
        desc = str(item.get("desc") or "").strip()
        author_raw = item.get("author") or {}
        author_name = author_raw.get("nickname") or "抖音用户"
        unique_id = author_raw.get("unique_id") or author_raw.get("short_id")
        title = (desc[:80] if desc else f"{author_name} 的抖音作品").strip()

        mobile_headers = self.build_download_headers(mobile=True, referer="https://www.iesdouyin.com/", cookie=cookie)
        img_headers = self.build_download_headers(mobile=False, referer="https://www.douyin.com/", cookie=cookie)

        avatar_list = (author_raw.get("avatar_larger") or author_raw.get("avatar_thumb") or {}).get("url_list") or []
        avatar_token = self.register_preview_asset(avatar_list[0] if avatar_list else None, title="dy_avatar", ext="jpg", headers=img_headers)

        media_items: list[MediaItem] = []
        warnings: list[str] = []
        cover_token: str | None = None

        # Case A: 图文 / 实况图 (images array)
        images = item.get("images") or []
        has_live_video = False
        if images:
            for idx, img in enumerate(images):
                if not isinstance(img, dict):
                    continue
                # Prefer clean `url_list` over `download_url_list` (which often carries `-water` Douyin watermark!)
                url_list = list(img.get("url_list") or []) + list(img.get("download_url_list") or [])
                primary, backups = _pick_best_image_url(url_list)
                if not primary:
                    continue
                ext = guess_ext_from_url(primary, "jpg")
                if ext == "heic":
                    ext = "jpg"
                w = img.get("width")
                h = img.get("height")
                tok = self.register_token(
                    url=primary,
                    title=title,
                    ext=ext,
                    suffix=f"img{idx + 1}",
                    headers=img_headers,
                    backup_urls=backups,
                )
                cover_token = cover_token or tok
                media_items.append(
                    MediaItem(
                        id=f"dy_img_{aweme_id}_{idx}",
                        type=MediaType.IMAGE,
                        title=f"图文原图 {idx + 1}",
                        index=len(media_items),
                        width=w,
                        height=h,
                        thumbnail_token=tok,
                        preview_token=tok,
                        watermark_free=True,
                        variants=[
                            MediaVariant(
                                label=f"原始无水印图 · {ext.upper()}" + (f" ({w}×{h})" if w and h else ""),
                                quality="原图",
                                ext=ext,
                                width=w,
                                height=h,
                                watermark_free=True,
                                is_default=True,
                                token=tok,
                                direct_url=primary,
                            )
                        ],
                    )
                )

                # Live Photo (实况图) embedded video inside image entry
                live_vid = img.get("video") or img.get("live_photo") or {}
                live_pa = (live_vid.get("play_addr") or live_vid.get("playAddr") or {}) if isinstance(live_vid, dict) else {}
                live_urls = list(live_pa.get("url_list") or [])
                if not live_urls and isinstance(live_vid, dict):
                    for br_entry in live_vid.get("bit_rate") or []:
                        br_urls = (br_entry.get("play_addr") or {}).get("url_list") or []
                        live_urls.extend(br_urls)
                if live_urls:
                    has_live_video = True
                    clean_live = [strip_douyin_watermark(str(u)) for u in live_urls if u]
                    lv_tok = self.register_token(
                        url=clean_live[0],
                        title=title,
                        ext="mp4",
                        suffix=f"live{idx + 1}",
                        headers=mobile_headers,
                        backup_urls=clean_live[1:],
                    )
                    media_items.append(
                        MediaItem(
                            id=f"dy_live_{aweme_id}_{idx}",
                            type=MediaType.LIVE_PHOTO,
                            title=f"实况动态视频 {idx + 1}",
                            index=len(media_items),
                            width=live_vid.get("width") or w,
                            height=live_vid.get("height") or h,
                            thumbnail_token=tok,
                            preview_token=lv_tok,
                            watermark_free=True,
                            variants=[
                                MediaVariant(
                                    label="实况视频无水印 · MP4",
                                    quality="实况原画",
                                    ext="mp4",
                                    width=live_vid.get("width") or w,
                                    height=live_vid.get("height") or h,
                                    watermark_free=True,
                                    is_default=True,
                                    token=lv_tok,
                                    direct_url=clean_live[0],
                                )
                            ],
                        )
                    )
            if not has_live_video and extractor_name == "douyin-mobile-router":
                warnings.append(
                    "抖音免登录移动分享页仅返回图文静态原图（不吐出实况图 Live Photo 内嵌动态视频流）；"
                    "若该作品为实况图，需借助登录态接口方可获取实况视频片段。"
                )
        else:
            # Case B: Video post
            video = item.get("video") or {}
            cover_urls = (
                (video.get("origin_cover") or {}).get("url_list")
                or (video.get("cover") or {}).get("url_list")
                or []
            )
            cover_token = self.register_preview_asset(cover_urls[0] if cover_urls else None, title=f"{title}_cover", ext="jpg", headers=img_headers)

            variants: list[MediaVariant] = []
            seen_urls: set[str] = set()

            # 1) bit_rate list (highest quality multi-bitrate streams)
            bit_rates = video.get("bit_rate") or []
            bit_rates = sorted(
                bit_rates,
                key=lambda b: (
                    int((b.get("play_addr") or {}).get("height") or 0) * int((b.get("play_addr") or {}).get("width") or 0),
                    int(b.get("bit_rate") or 0),
                ),
                reverse=True,
            )
            for b in bit_rates:
                pa = b.get("play_addr") or {}
                raw_urls = pa.get("url_list") or []
                clean_urls = [strip_douyin_watermark(str(u)) for u in raw_urls if u]
                if not clean_urls or clean_urls[0] in seen_urls:
                    continue
                seen_urls.add(clean_urls[0])
                w = pa.get("width") or video.get("width")
                h = pa.get("height") or video.get("height")
                res_tag = format_resolution_tag(w, h)
                gear = str(b.get("gear_name") or "")
                codec = "HEVC" if (b.get("is_h265") == 1 or "265" in gear) else "H.264"
                tok = self.register_token(
                    url=clean_urls[0],
                    title=title,
                    ext="mp4",
                    suffix=f"{h or 'orig'}p_{codec.lower()}",
                    headers=mobile_headers,
                    backup_urls=clean_urls[1:],
                )
                variants.append(
                    MediaVariant(
                        label=f"{res_tag} 无水印 · MP4 ({codec})",
                        quality=res_tag,
                        ext="mp4",
                        width=w,
                        height=h,
                        filesize=int(pa["data_size"]) if pa.get("data_size") else None,
                        vcodec=codec,
                        bitrate=int(b.get("bit_rate") or 0) or None,
                        watermark_free=True,
                        is_default=(len(variants) == 0),
                        token=tok,
                        direct_url=clean_urls[0],
                    )
                )

            # 2) play_addr (classic playwm -> play watermark-free direct stream)
            play_addr = video.get("play_addr") or {}
            raw_play_urls = [str(u) for u in (play_addr.get("url_list") or []) if u]
            play_urls = [strip_douyin_watermark(u) for u in raw_play_urls]
            # Keep original ratio fallback (playwm -> play without forcing 1080p) in case 1080p isn't available
            for raw_u in raw_play_urls:
                basic_clean = raw_u.replace("/playwm/", "/play/").replace("playwm?", "play?")
                if basic_clean not in play_urls:
                    play_urls.append(basic_clean)
            video_uri = play_addr.get("uri")
            if video_uri and not str(video_uri).startswith("http"):
                snssdk_url = f"https://aweme.snssdk.com/aweme/v1/play/?video_id={video_uri}&ratio=1080p&line=0"
                if snssdk_url not in play_urls:
                    play_urls.insert(0, snssdk_url)

            if play_urls and play_urls[0] not in seen_urls:
                w = play_addr.get("width") or video.get("width")
                h = play_addr.get("height") or video.get("height")
                res_tag = format_resolution_tag(w, h)
                tok = self.register_token(
                    url=play_urls[0],
                    title=title,
                    ext="mp4",
                    suffix="nowm",
                    headers=mobile_headers,
                    backup_urls=play_urls[1:],
                )
                variants.append(
                    MediaVariant(
                        label=f"{res_tag} 原画无水印 · MP4",
                        quality=res_tag,
                        ext="mp4",
                        width=w,
                        height=h,
                        filesize=int(play_addr["data_size"]) if play_addr.get("data_size") else None,
                        watermark_free=True,
                        is_default=(len(variants) == 0),
                        token=tok,
                        direct_url=play_urls[0],
                    )
                )

            if variants:
                dur_ms = video.get("duration") or item.get("duration") or 0
                duration = (float(dur_ms) / 1000.0) if float(dur_ms) > 600 else float(dur_ms) or None
                media_items.append(
                    MediaItem(
                        id=f"dy_vid_{aweme_id or '0'}",
                        type=MediaType.VIDEO,
                        title=title,
                        index=0,
                        width=variants[0].width,
                        height=variants[0].height,
                        duration=duration,
                        thumbnail_token=cover_token,
                        preview_token=variants[0].token,
                        watermark_free=True,
                        variants=variants,
                    )
                )

        # Background music (audio)
        music = item.get("music") or {}
        music_urls = list((music.get("play_url") or {}).get("url_list") or [])
        # On Douyin image/note posts, iesdouyin often puts the M4A background music URL inside video.play_addr.uri
        if not music_urls and images:
            note_audio_uri = str(((item.get("video") or {}).get("play_addr") or {}).get("uri") or "")
            if note_audio_uri.startswith(("http://", "https://")):
                music_urls.append(note_audio_uri)
        if music_urls:
            m_title = str(music.get("title") or "背景原声")
            m_ext = guess_ext_from_url(str(music_urls[0]), "m4a" if "douyinstatic" in str(music_urls[0]) else "mp3")
            m_tok = self.register_token(
                url=str(music_urls[0]),
                title=m_title,
                ext=m_ext,
                suffix="audio",
                headers=mobile_headers,
                backup_urls=[str(u) for u in music_urls[1:] if u],
            )
            media_items.append(
                MediaItem(
                    id=f"dy_audio_{aweme_id or '0'}",
                    type=MediaType.AUDIO,
                    title=m_title,
                    index=len(media_items),
                    duration=float(music.get("duration") or 0) or None,
                    thumbnail_token=cover_token,
                    preview_token=m_tok,
                    watermark_free=True,
                    variants=[
                        MediaVariant(
                            label=f"背景原声 · {m_ext.upper()}",
                            quality="原声",
                            ext=m_ext,
                            watermark_free=True,
                            is_default=True,
                            token=m_tok,
                            direct_url=str(music_urls[0]),
                        )
                    ],
                )
            )

        if not media_items:
            raise ExtractionError("未能在抖音作品中找到可下载的视频或图片")

        stats_raw = item.get("statistics") or {}
        canonical = f"https://www.douyin.com/video/{aweme_id}" if aweme_id else target.resolved_url
        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=canonical,
            content_id=aweme_id or None,
            title=title,
            description=desc or None,
            author=AuthorInfo(
                name=author_name,
                handle=f"@{unique_id}" if unique_id else None,
                avatar_token=avatar_token,
            ),
            cover_token=cover_token,
            media_items=media_items,
            extractor_used=extractor_name,
            warnings=warnings,
            stats={
                "likes": stats_raw.get("digg_count"),
                "comments": stats_raw.get("comment_count"),
                "shares": stats_raw.get("share_count"),
            },
        )

    def parse_ytdlp_info(
        self,
        info: dict[str, Any],
        *,
        target: ParsedTarget,
        cookie: str | None = None,
        browser_cookies: str | None = None,
    ) -> ExtractResult:
        title = str(info.get("title") or "抖音视频").strip()[:100]
        aweme_id = str(info.get("id") or target.content_id or "")
        headers = self.build_download_headers(mobile=True, referer="https://www.douyin.com/", cookie=cookie)
        if isinstance(info.get("http_headers"), dict):
            headers.update({k: str(v) for k, v in info["http_headers"].items()})

        formats = [
            f for f in (info.get("formats") or [])
            if f.get("url")
            and str(f.get("vcodec") or "").lower() != "none"
            and "m3u8" not in str(f.get("protocol") or "").lower()
            and ".m3u8" not in str(f.get("url") or "").lower()
        ]
        # Prefer non-watermarked formats
        non_wm = [f for f in formats if "watermark" not in str(f.get("format_note") or "").lower() and "playwm" not in str(f.get("url") or "")]
        pool = non_wm if non_wm else formats
        pool.sort(key=lambda f: (int(f.get("height") or 0) * int(f.get("width") or 0), float(f.get("tbr") or 0)), reverse=True)

        cover_token = self.register_preview_asset(info.get("thumbnail"), title=f"{title}_cover", ext="jpg", headers=headers)
        variants: list[MediaVariant] = []
        for f in pool[:5]:
            clean_url = strip_douyin_watermark(str(f["url"]))
            w = f.get("width")
            h = f.get("height")
            ext = normalize_ext(f.get("ext"), "mp4")
            res_tag = format_resolution_tag(w, h)
            tok = self.register_token(
                url=clean_url,
                title=title,
                ext=ext,
                suffix=f"{h or 'orig'}p",
                headers=self.merge_ytdlp_format_headers(headers, f),
                cookie=cookie,
                browser_cookies=browser_cookies,
            )
            variants.append(
                MediaVariant(
                    label=f"{res_tag} 无水印 · {ext.upper()}",
                    quality=res_tag,
                    ext=ext,
                    width=w,
                    height=h,
                    filesize=int(f["filesize"]) if f.get("filesize") else None,
                    watermark_free=True,
                    is_default=(len(variants) == 0),
                    token=tok,
                    direct_url=clean_url,
                )
            )

        if not variants:
            raise ExtractionError("yt-dlp 未找到可用的抖音视频流")

        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=str(info.get("webpage_url") or target.resolved_url),
            content_id=aweme_id or None,
            title=title,
            description=info.get("description"),
            author=AuthorInfo(name=info.get("uploader")),
            cover_token=cover_token,
            media_items=[
                MediaItem(
                    id=f"dy_ytdlp_{aweme_id or '0'}",
                    type=MediaType.VIDEO,
                    title=title,
                    index=0,
                    width=variants[0].width,
                    height=variants[0].height,
                    duration=float(info.get("duration") or 0) or None,
                    thumbnail_token=cover_token,
                    preview_token=variants[0].token,
                    watermark_free=True,
                    variants=variants,
                )
            ],
            extractor_used="yt-dlp",
            stats={"likes": info.get("like_count"), "comments": info.get("comment_count")},
        )
