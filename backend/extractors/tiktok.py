from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

from backend.extractors.base import BaseExtractor, ExtractionError
from backend.models import AuthorInfo, ExtractResult, MediaItem, MediaType, MediaVariant, Platform
from backend.utils.http_client import fetch_url, normalize_cookie_header
from backend.utils.media_probe import format_resolution_tag, guess_ext_from_url, normalize_ext
from backend.utils.url_parser import ParsedTarget
from backend.utils.ytdlp_runner import ProgressCallback, YtDlpError, extract_info

REHYDRATION_RE = re.compile(
    r'<script[^>]+id=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)


def _is_watermarked_format(fmt: dict[str, Any]) -> bool:
    fid = str(fmt.get("format_id") or "").lower()
    note = str(fmt.get("format_note") or "").lower()
    url = str(fmt.get("url") or "").lower()
    if "watermark" in fid or "watermark" in note or "playwm" in url:
        return True
    # yt-dlp labels TikTok watermarked download_addr explicitly
    if fid.startswith("download") and "no_watermark" not in note and "watermark" in (note or "watermark"):
        return True
    return False


class TikTokExtractor(BaseExtractor):
    platform = Platform.TIKTOK

    async def extract(
        self,
        target: ParsedTarget,
        *,
        cookie: str | None = None,
        browser_cookies: str | None = None,
        allow_third_party_apis: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> ExtractResult:
        is_photo = "/photo/" in target.resolved_url.lower()
        errors: list[str] = []

        if is_photo:
            # Photo slideshows: try local direct methods first; only fall back to TikWM when explicitly enabled
            strategies = [
                ("html", "正在直连解析 TikTok 图集页面…", 35, self._try_html_rehydration),
                ("ytdlp", "正在通过本机 yt-dlp 解析 TikTok 媒体…", 65, self._try_ytdlp),
            ]
        else:
            # Videos: yt-dlp (cleanest multi-bitrate) -> HTML rehydration -> opt-in TikWM fallback
            strategies = [
                ("ytdlp", "正在通过本机 yt-dlp 解析 TikTok 无水印视频…", 30, self._try_ytdlp),
                ("html", "正在直连解析 TikTok 页面数据…", 65, self._try_html_rehydration),
            ]

        if allow_third_party_apis:
            strategies.append(("tikwm", "本地解析受限，正在尝试 TikWM 第三方回退…", 82, self._try_tikwm))

        for name, msg, pct, fn in strategies:
            await self.emit_progress(on_progress, stage=name, percent=pct, message=msg)
            try:
                if name == "ytdlp":
                    return await fn(target, cookie=cookie, browser_cookies=browser_cookies, on_progress=on_progress)
                return await fn(target, cookie=cookie, browser_cookies=browser_cookies)
            except Exception as exc:
                errors.append(f"{name}: {exc}")

        third_party_hint = (
            " 当前已关闭第三方解析回退，可在右上角「设置」中配置 Cookie 或手动开启「允许第三方解析回退」后重试。"
            if not allow_third_party_apis
            else ""
        )
        raise ExtractionError(
            "TikTok 媒体解析失败，可能是私密视频、地区限制或链接已失效。"
            f"{third_party_hint}（详情：{'; '.join(errors[-2:])}）",
            needs_cookie=True,
        )

    async def _try_ytdlp(
        self,
        target: ParsedTarget,
        *,
        cookie: str | None = None,
        browser_cookies: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> ExtractResult:
        info = await extract_info(
            target.resolved_url,
            cookie_header=cookie,
            browser_cookies=browser_cookies,
            on_progress=on_progress,
        )
        return self.parse_ytdlp_info(info, target=target, cookie=cookie, browser_cookies=browser_cookies)

    def parse_ytdlp_info(
        self,
        info: dict[str, Any],
        *,
        target: ParsedTarget,
        cookie: str | None = None,
        browser_cookies: str | None = None,
    ) -> ExtractResult:
        title = str(info.get("title") or info.get("description") or "TikTok Video").strip()[:100]
        video_id = str(info.get("id") or target.content_id or "")
        formats = [
            f for f in (info.get("formats") or [])
            if f.get("url")
            and str(f.get("vcodec") or "").lower() != "none"
            and "m3u8" not in str(f.get("protocol") or "").lower()
            and ".m3u8" not in str(f.get("url") or "").lower()
        ]
        clean_formats = [f for f in formats if not _is_watermarked_format(f)]
        selected_pool = clean_formats if clean_formats else formats
        all_watermark_free = bool(clean_formats)

        def _fmt_score(f: dict[str, Any]) -> tuple[int, int, int, float]:
            vc = str(f.get("vcodec") or "").lower()
            h264_bonus = 1 if ("h264" in vc or vc.startswith("avc")) else 0
            h = int(f.get("height") or 0)
            w = int(f.get("width") or 0)
            tbr = float(f.get("tbr") or f.get("vbr") or 0)
            return (h * w, h264_bonus, int(f.get("filesize") or 0), tbr)

        selected_pool.sort(key=_fmt_score, reverse=True)

        base_headers = self.build_download_headers(referer="https://www.tiktok.com/", cookie=cookie)
        if isinstance(info.get("http_headers"), dict):
            base_headers.update({k: str(v) for k, v in info["http_headers"].items()})

        cover_token = self.register_preview_asset(
            info.get("thumbnail"),
            title=f"{title}_cover",
            ext="jpg",
            headers=base_headers,
        )

        # Group mirror URLs of identical (height, codec) as backup_urls for CDN failover
        grouped: list[tuple[dict[str, Any], str, list[str]]] = []
        group_index: dict[tuple[int, str], int] = {}

        for f in selected_pool:
            h = int(f.get("height") or 0)
            vc = str(f.get("vcodec") or "").lower()
            codec_tag = (
                "H.264"
                if ("h264" in vc or vc.startswith("avc"))
                else ("HEVC" if ("h265" in vc or "hevc" in vc or "bytevc1" in vc) else "")
            )
            dedup_key = (h, codec_tag)
            if h and dedup_key in group_index:
                grouped[group_index[dedup_key]][2].append(str(f["url"]))
                continue
            if h:
                group_index[dedup_key] = len(grouped)
            grouped.append((f, codec_tag, []))

        variants: list[MediaVariant] = []
        for f, codec_tag, backups in grouped:
            h = int(f.get("height") or 0)
            w = int(f.get("width") or 0)

            fmt_headers = dict(base_headers)
            if isinstance(f.get("http_headers"), dict):
                fmt_headers.update({k: str(v) for k, v in f["http_headers"].items()})
            if f.get("cookies"):
                cleaned_cookie = normalize_cookie_header(str(f["cookies"]))
                if cleaned_cookie:
                    existing_cookie = fmt_headers.get("Cookie", "")
                    fmt_headers["Cookie"] = f"{existing_cookie}; {cleaned_cookie}" if existing_cookie else cleaned_cookie

            ext = normalize_ext(f.get("ext"), "mp4")
            res_tag = format_resolution_tag(w or None, h or None)
            wm_free = not _is_watermarked_format(f)
            wm_text = "无水印" if wm_free else "含水印"
            tok = self.register_token(
                url=str(f["url"]),
                title=title,
                ext=ext,
                suffix=f"{h}p_{codec_tag or 'orig'}" if h else "orig",
                headers=fmt_headers,
                backup_urls=backups,
                source_url=target.resolved_url,
                cookie=cookie,
                browser_cookies=browser_cookies,
            )
            variants.append(
                MediaVariant(
                    label=f"{res_tag} {wm_text} · {ext.upper()}" + (f" ({codec_tag})" if codec_tag else ""),
                    quality=res_tag,
                    ext=ext,
                    width=w or None,
                    height=h or None,
                    filesize=int(f["filesize"]) if f.get("filesize") else None,
                    vcodec=codec_tag or None,
                    bitrate=int((f.get("tbr") or 0) * 1000) or None,
                    watermark_free=wm_free,
                    is_default=(len(variants) == 0),
                    token=tok,
                    direct_url=str(f["url"]),
                )
            )

        if not variants:
            raise ExtractionError("yt-dlp 未找到可用的 TikTok 视频流")

        media_items = [
            MediaItem(
                id=f"tt_video_{video_id or '0'}",
                type=MediaType.VIDEO,
                title=title,
                index=0,
                width=variants[0].width,
                height=variants[0].height,
                duration=float(info.get("duration") or 0) or None,
                thumbnail_token=cover_token,
                preview_token=variants[0].token,
                watermark_free=all_watermark_free,
                variants=variants,
            )
        ]

        # Extract standalone audio if present in yt-dlp formats
        audio_fmts = [
            f for f in (info.get("formats") or [])
            if f.get("url") and str(f.get("vcodec") or "none") == "none" and str(f.get("acodec") or "none") != "none"
        ]
        if audio_fmts:
            af = audio_fmts[0]
            a_ext = normalize_ext(af.get("ext"), "m4a")
            a_tok = self.register_token(url=str(af["url"]), title=title, ext=a_ext, suffix="audio", headers=base_headers)
            media_items.append(
                MediaItem(
                    id=f"tt_audio_{video_id or '0'}",
                    type=MediaType.AUDIO,
                    title=str(info.get("track") or "背景原声"),
                    index=1,
                    thumbnail_token=cover_token,
                    preview_token=a_tok,
                    watermark_free=True,
                    variants=[
                        MediaVariant(
                            label=f"背景原声 · {a_ext.upper()}",
                            quality="原声",
                            ext=a_ext,
                            watermark_free=True,
                            is_default=True,
                            token=a_tok,
                            direct_url=str(af["url"]),
                        )
                    ],
                )
            )

        warnings = [] if all_watermark_free else ["仅检测到带水印流，已回退提供可用视频。"]
        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=str(info.get("webpage_url") or target.resolved_url),
            content_id=video_id or None,
            title=title,
            description=info.get("description"),
            author=AuthorInfo(
                name=info.get("creator") or info.get("uploader"),
                handle=f"@{info['uploader']}" if info.get("uploader") else None,
                url=info.get("uploader_url"),
            ),
            cover_token=cover_token,
            media_items=media_items,
            extractor_used="yt-dlp",
            warnings=warnings,
            stats={
                "views": info.get("view_count"),
                "likes": info.get("like_count"),
                "comments": info.get("comment_count"),
                "shares": info.get("repost_count"),
            },
        )

    async def _try_html_rehydration(
        self,
        target: ParsedTarget,
        *,
        cookie: str | None = None,
        browser_cookies: str | None = None,
    ) -> ExtractResult:
        headers = self.build_download_headers(referer="https://www.tiktok.com/", cookie=cookie)
        resp = await fetch_url(target.resolved_url, headers=headers, mobile=False, impersonate=True, timeout=20.0)
        m = REHYDRATION_RE.search(resp.text)
        if not m:
            raise ExtractionError("未在 TikTok 页面中找到 Rehydration 数据")
        payload = json.loads(m.group(1))
        scope = payload.get("__DEFAULT_SCOPE__") or {}
        detail = scope.get("webapp.video-detail") or {}
        item = (detail.get("itemInfo") or {}).get("itemStruct")
        if not isinstance(item, dict):
            raise ExtractionError("TikTok 页面未返回有效的作品信息")

        set_cookie = resp.headers.get("set-cookie", "")
        dl_headers = dict(headers)
        if set_cookie:
            pairs = [seg.split(";", 1)[0].strip() for seg in set_cookie.split(",") if "=" in seg.split(";", 1)[0]]
            if pairs:
                existing = dl_headers.get("Cookie", "")
                joined = "; ".join(pairs)
                dl_headers["Cookie"] = f"{existing}; {joined}" if existing else joined

        return self.parse_rehydration_item(item, target=target, headers=dl_headers)

    def parse_rehydration_item(
        self,
        item: dict[str, Any],
        *,
        target: ParsedTarget,
        headers: dict[str, str],
    ) -> ExtractResult:
        item_id = str(item.get("id") or target.content_id or "")
        desc = str(item.get("desc") or "").strip()
        author_raw = item.get("author") or {}
        author_name = author_raw.get("nickname") or author_raw.get("uniqueId") or "TikTok User"
        handle = author_raw.get("uniqueId")
        title = (desc[:80] if desc else f"{author_name} 的 TikTok 作品").strip()

        avatar_token = self.register_preview_asset(
            author_raw.get("avatarLarger") or author_raw.get("avatarMedium"),
            title=f"{handle or 'tt'}_avatar",
            ext="jpg",
            headers=headers,
        )

        media_items: list[MediaItem] = []
        cover_token: str | None = None

        # Photo slideshow (imagePost)
        image_post = item.get("imagePost") or {}
        images = image_post.get("images") or []
        if images:
            for idx, img in enumerate(images):
                url_list = (img.get("imageURL") or {}).get("urlList") or []
                if not url_list:
                    continue
                primary = str(url_list[0])
                backups = [str(u) for u in url_list[1:] if u]
                ext = guess_ext_from_url(primary, "jpg")
                w = img.get("imageWidth")
                h = img.get("imageHeight")
                tok = self.register_token(
                    url=primary,
                    title=title,
                    ext=ext,
                    suffix=f"img{idx + 1}",
                    headers=headers,
                    backup_urls=backups,
                )
                cover_token = cover_token or tok
                media_items.append(
                    MediaItem(
                        id=f"tt_img_{item_id}_{idx}",
                        type=MediaType.IMAGE,
                        title=f"图集图片 {idx + 1}",
                        index=idx,
                        width=w,
                        height=h,
                        thumbnail_token=tok,
                        preview_token=tok,
                        watermark_free=True,
                        variants=[
                            MediaVariant(
                                label=f"原始无水印图 · {ext.upper()}",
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
        else:
            video = item.get("video") or {}
            cover_url = video.get("originCover") or video.get("cover")
            cover_token = self.register_preview_asset(cover_url, title=f"{title}_cover", ext="jpg", headers=headers)

            variants: list[MediaVariant] = []
            bitrate_info = video.get("bitrateInfo") or []
            bitrate_info = sorted(bitrate_info, key=lambda b: int(b.get("Bitrate") or 0), reverse=True)
            seen_urls: set[str] = set()

            for b in bitrate_info:
                play_addr = b.get("PlayAddr") or {}
                url_list = play_addr.get("UrlList") or []
                if not url_list:
                    continue
                primary = str(url_list[0])
                if primary in seen_urls:
                    continue
                seen_urls.add(primary)
                w = play_addr.get("Width") or video.get("width")
                h = play_addr.get("Height") or video.get("height")
                res_tag = format_resolution_tag(w, h)
                codec = "HEVC" if str(b.get("CodecType") or "").lower().startswith(("h265", "hevc", "bytevc1")) else "H.264"
                tok = self.register_token(
                    url=primary,
                    title=title,
                    ext="mp4",
                    suffix=f"{h or 'hd'}p",
                    headers=headers,
                    backup_urls=[str(u) for u in url_list[1:] if u],
                )
                variants.append(
                    MediaVariant(
                        label=f"{res_tag} 无水印 · MP4 ({codec})",
                        quality=res_tag,
                        ext="mp4",
                        width=w,
                        height=h,
                        filesize=int(play_addr["DataSize"]) if str(play_addr.get("DataSize") or "").isdigit() else None,
                        vcodec=codec,
                        bitrate=int(b.get("Bitrate") or 0) or None,
                        watermark_free=True,
                        is_default=(len(variants) == 0),
                        token=tok,
                        direct_url=primary,
                    )
                )

            if not variants and video.get("playAddr"):
                p_url = str(video["playAddr"])
                w = video.get("width")
                h = video.get("height")
                res_tag = format_resolution_tag(w, h)
                tok = self.register_token(url=p_url, title=title, ext="mp4", suffix="orig", headers=headers)
                variants.append(
                    MediaVariant(
                        label=f"{res_tag} 无水印 · MP4",
                        quality=res_tag,
                        ext="mp4",
                        width=w,
                        height=h,
                        watermark_free=True,
                        is_default=True,
                        token=tok,
                        direct_url=p_url,
                    )
                )

            if variants:
                media_items.append(
                    MediaItem(
                        id=f"tt_vid_{item_id or '0'}",
                        type=MediaType.VIDEO,
                        title=title,
                        index=0,
                        width=variants[0].width,
                        height=variants[0].height,
                        duration=float(video.get("duration") or 0) or None,
                        thumbnail_token=cover_token,
                        preview_token=variants[0].token,
                        watermark_free=True,
                        variants=variants,
                    )
                )

        # Background music
        music = item.get("music") or {}
        music_url = music.get("playUrl")
        if music_url:
            m_title = str(music.get("title") or "背景原声")
            m_tok = self.register_token(url=str(music_url), title=m_title, ext="mp3", suffix="audio", headers=headers)
            media_items.append(
                MediaItem(
                    id=f"tt_music_{item_id or '0'}",
                    type=MediaType.AUDIO,
                    title=m_title,
                    index=len(media_items),
                    duration=float(music.get("duration") or 0) or None,
                    thumbnail_token=cover_token,
                    preview_token=m_tok,
                    watermark_free=True,
                    variants=[
                        MediaVariant(
                            label="背景原声 · MP3",
                            quality="原声",
                            ext="mp3",
                            watermark_free=True,
                            is_default=True,
                            token=m_tok,
                            direct_url=str(music_url),
                        )
                    ],
                )
            )

        if not media_items:
            raise ExtractionError("未从 TikTok 页面提取到视频或图片")

        stats_raw = item.get("stats") or {}
        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=target.resolved_url,
            content_id=item_id or None,
            title=title,
            description=desc or None,
            author=AuthorInfo(
                name=author_name,
                handle=f"@{handle}" if handle else None,
                avatar_token=avatar_token,
                url=f"https://www.tiktok.com/@{handle}" if handle else None,
            ),
            cover_token=cover_token,
            media_items=media_items,
            extractor_used="tiktok-html-rehydration",
            stats={
                "views": stats_raw.get("playCount"),
                "likes": stats_raw.get("diggCount"),
                "comments": stats_raw.get("commentCount"),
                "shares": stats_raw.get("shareCount"),
            },
        )

    async def _try_tikwm(
        self,
        target: ParsedTarget,
        *,
        cookie: str | None = None,
        browser_cookies: str | None = None,
    ) -> ExtractResult:
        api_url = f"https://www.tikwm.com/api/?url={quote(target.resolved_url, safe='')}&hd=1"
        resp = await fetch_url(api_url, headers={"Accept": "application/json"}, impersonate=False, timeout=20.0)
        if resp.status_code != 200:
            raise ExtractionError(f"TikWM HTTP {resp.status_code}")
        payload = resp.json()
        if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
            raise ExtractionError(str(payload.get("msg") or "TikWM 返回异常"))
        return self.parse_tikwm_data(payload["data"], target=target)

    def parse_tikwm_data(self, data: dict[str, Any], *, target: ParsedTarget) -> ExtractResult:
        item_id = str(data.get("id") or target.content_id or "")
        title = str(data.get("title") or "TikTok Media").strip()[:100]
        author_raw = data.get("author") or {}
        author_name = author_raw.get("nickname") or author_raw.get("unique_id") or "TikTok User"
        handle = author_raw.get("unique_id")
        headers = self.build_download_headers(referer="https://www.tikwm.com/")

        avatar_token = self.register_preview_asset(author_raw.get("avatar"), title="tt_avatar", ext="jpg", headers=headers)
        cover_token = self.register_preview_asset(data.get("origin_cover") or data.get("cover"), title=f"{title}_cover", ext="jpg", headers=headers)

        media_items: list[MediaItem] = []

        # Slideshow images
        images = data.get("images") or []
        if images:
            for idx, img_url in enumerate(images):
                if not img_url:
                    continue
                ext = guess_ext_from_url(str(img_url), "jpg")
                tok = self.register_token(url=str(img_url), title=title, ext=ext, suffix=f"img{idx + 1}", headers=headers)
                cover_token = cover_token or tok
                media_items.append(
                    MediaItem(
                        id=f"tt_wm_img_{item_id}_{idx}",
                        type=MediaType.IMAGE,
                        title=f"图集图片 {idx + 1}",
                        index=idx,
                        thumbnail_token=tok,
                        preview_token=tok,
                        watermark_free=True,
                        variants=[
                            MediaVariant(
                                label=f"原始无水印图 · {ext.upper()}",
                                quality="原图",
                                ext=ext,
                                watermark_free=True,
                                is_default=True,
                                token=tok,
                                direct_url=str(img_url),
                            )
                        ],
                    )
                )
        else:
            variants: list[MediaVariant] = []
            hd_url = data.get("hdplay")
            sd_url = data.get("play")
            if hd_url:
                tok_hd = self.register_token(url=str(hd_url), title=title, ext="mp4", suffix="hd_nowm", headers=headers)
                variants.append(
                    MediaVariant(
                        label="HD 原画无水印 · MP4",
                        quality="HD 原画",
                        ext="mp4",
                        filesize=int(data["hd_size"]) if data.get("hd_size") else None,
                        watermark_free=True,
                        is_default=True,
                        token=tok_hd,
                        direct_url=str(hd_url),
                    )
                )
            if sd_url and sd_url != hd_url:
                tok_sd = self.register_token(url=str(sd_url), title=title, ext="mp4", suffix="nowm", headers=headers)
                variants.append(
                    MediaVariant(
                        label="标清无水印 · MP4",
                        quality="标清",
                        ext="mp4",
                        filesize=int(data["size"]) if data.get("size") else None,
                        watermark_free=True,
                        is_default=(len(variants) == 0),
                        token=tok_sd,
                        direct_url=str(sd_url),
                    )
                )
            if variants:
                media_items.append(
                    MediaItem(
                        id=f"tt_wm_vid_{item_id or '0'}",
                        type=MediaType.VIDEO,
                        title=title,
                        index=0,
                        duration=float(data.get("duration") or 0) or None,
                        thumbnail_token=cover_token,
                        preview_token=variants[0].token,
                        watermark_free=True,
                        variants=variants,
                    )
                )

        music_url = data.get("music")
        if music_url:
            music_info = data.get("music_info") or {}
            m_title = str(music_info.get("title") or "背景原声")
            m_tok = self.register_token(url=str(music_url), title=m_title, ext="mp3", suffix="audio", headers=headers)
            media_items.append(
                MediaItem(
                    id=f"tt_wm_audio_{item_id or '0'}",
                    type=MediaType.AUDIO,
                    title=m_title,
                    index=len(media_items),
                    thumbnail_token=cover_token,
                    preview_token=m_tok,
                    watermark_free=True,
                    variants=[
                        MediaVariant(
                            label="背景原声 · MP3",
                            quality="原声",
                            ext="mp3",
                            watermark_free=True,
                            is_default=True,
                            token=m_tok,
                            direct_url=str(music_url),
                        )
                    ],
                )
            )

        if not media_items:
            raise ExtractionError("TikWM 未返回可下载媒体")

        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=target.resolved_url,
            content_id=item_id or None,
            title=title,
            description=data.get("title"),
            author=AuthorInfo(
                name=author_name,
                handle=f"@{handle}" if handle else None,
                avatar_token=avatar_token,
                url=f"https://www.tiktok.com/@{handle}" if handle else None,
            ),
            cover_token=cover_token,
            media_items=media_items,
            extractor_used="tikwm-api",
            stats={
                "views": data.get("play_count"),
                "likes": data.get("digg_count"),
                "comments": data.get("comment_count"),
                "shares": data.get("share_count"),
            },
        )
