from __future__ import annotations

from datetime import datetime
from typing import Any

from backend.config import find_executable
from backend.extractors.base import BaseExtractor, ExtractionError
from backend.models import AuthorInfo, ExtractResult, MediaItem, MediaType, MediaVariant, Platform
from backend.utils.media_probe import format_resolution_tag, guess_ext_from_url, normalize_ext
from backend.utils.url_parser import ParsedTarget
from backend.utils.ytdlp_runner import ProgressCallback, YtDlpError, extract_info


def _format_upload_date(raw: str | None) -> str | None:
    if not raw or len(raw) != 8 or not raw.isdigit():
        return raw
    try:
        return datetime.strptime(raw, "%Y%m%d").strftime("%Y-%m-%d")
    except ValueError:
        return raw


def _codec_family(vcodec: str | None) -> str:
    vc = (vcodec or "").lower()
    if vc.startswith("avc") or "h264" in vc:
        return "H.264"
    if vc.startswith("av01") or "av1" in vc:
        return "AV1"
    if vc.startswith("vp9") or "vp09" in vc:
        return "VP9"
    if vc.startswith("hev") or vc.startswith("hvc") or "h265" in vc:
        return "HEVC"
    return vc.split(".")[0].upper() if vc and vc != "none" else ""


def _pick_best_thumbnail(info: dict[str, Any], video_id: str | None) -> str | None:
    thumbs = info.get("thumbnails") or []
    best_url: str | None = None
    best_score = -1
    for t in thumbs:
        url = t.get("url")
        if not url:
            continue
        w = int(t.get("width") or 0)
        h = int(t.get("height") or 0)
        score = w * h
        if "maxresdefault" in url:
            score += 10_000_000
        if url.endswith(".jpg") or ".jpg?" in url:
            score += 500
        if score > best_score:
            best_score = score
            best_url = url
    if best_url:
        return best_url
    if info.get("thumbnail"):
        return str(info["thumbnail"])
    if video_id:
        return f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg"
    return None


class YouTubeExtractor(BaseExtractor):
    platform = Platform.YOUTUBE

    async def extract(
        self,
        target: ParsedTarget,
        *,
        cookie: str | None = None,
        browser_cookies: str | None = None,
        allow_third_party_apis: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> ExtractResult:
        await self.emit_progress(
            on_progress,
            stage="ytdlp_start",
            percent=20,
            message="正在启动 yt-dlp 解析 YouTube 视频流…",
            detail="YouTube 多画质流解析通常需要 3～10 秒，请稍候",
        )
        try:
            info = await extract_info(
                target.resolved_url,
                cookie_header=cookie,
                browser_cookies=browser_cookies,
                on_progress=on_progress,
            )
        except YtDlpError as exc:
            msg = str(exc)
            needs_cookie = any(
                k in msg.lower()
                for k in ("sign in to confirm", "bot", "cookies", "members-only", "age-restricted", "private")
            )
            hint = "（可在右上角「设置」中配置 YouTube Cookie 或启用浏览器 Cookie 读取）" if needs_cookie else ""
            raise ExtractionError(f"YouTube 解析失败：{msg}{hint}", needs_cookie=needs_cookie) from exc

        await self.emit_progress(
            on_progress,
            stage="build",
            percent=94,
            message="正在整理多画质选项、纯音频与高清封面…",
            detail="筛选最佳编码与无损合并方案",
        )
        return self.build_result_from_info(
            info,
            target=target,
            cookie=cookie,
            browser_cookies=browser_cookies,
        )

    def build_result_from_info(
        self,
        info: dict[str, Any],
        *,
        target: ParsedTarget,
        cookie: str | None = None,
        browser_cookies: str | None = None,
    ) -> ExtractResult:
        title = str(info.get("title") or "YouTube Video").strip()
        video_id = str(info.get("id") or target.content_id or "")
        canonical_url = str(info.get("webpage_url") or target.resolved_url)
        formats: list[dict[str, Any]] = info.get("formats") or []
        has_ffmpeg = bool(find_executable("ffmpeg"))

        best_thumb_url = _pick_best_thumbnail(info, video_id)
        cover_token = self.register_preview_asset(
            best_thumb_url,
            title=f"{title}_cover",
            ext=guess_ext_from_url(best_thumb_url or "", "jpg"),
            cookie=cookie,
        )

        # Separate formats
        progressive: list[dict[str, Any]] = []
        video_only: list[dict[str, Any]] = []
        audio_only: list[dict[str, Any]] = []

        for fmt in formats:
            url = fmt.get("url")
            proto = str(fmt.get("protocol") or "").lower()
            if not url or proto in ("mhtml", "storyboard"):
                continue
            vcodec = str(fmt.get("vcodec") or "none")
            acodec = str(fmt.get("acodec") or "none")
            has_v = vcodec != "none"
            has_a = acodec != "none"
            if has_v and has_a:
                progressive.append(fmt)
            elif has_v:
                video_only.append(fmt)
            elif has_a:
                audio_only.append(fmt)

        # Choose best audio for merging and standalone download
        audio_only.sort(
            key=lambda f: (
                1 if (f.get("ext") == "m4a" or "mp4a" in str(f.get("acodec") or "")) else 0,
                float(f.get("abr") or f.get("tbr") or 0),
            ),
            reverse=True,
        )
        best_audio = audio_only[0] if audio_only else None
        best_audio_size = int((best_audio or {}).get("filesize") or (best_audio or {}).get("filesize_approx") or 0)

        # Group best video format per resolution height
        by_height: dict[int, dict[str, Any]] = {}
        all_video_candidates = (video_only + progressive) if has_ffmpeg else (progressive + video_only)

        def _video_rank(fmt: dict[str, Any]) -> tuple[int, int, float, float]:
            has_audio = 1 if str(fmt.get("acodec") or "none") != "none" else 0
            ext = str(fmt.get("ext") or "")
            vcodec = str(fmt.get("vcodec") or "").lower()
            # Prefer MP4/H264 for compatibility at <=1080p, allow VP9/AV1 at >1080p for true 2K/4K/8K
            height = int(fmt.get("height") or 0)
            codec_pref = 0
            if height <= 1080:
                if ext == "mp4" and (vcodec.startswith("avc") or "h264" in vcodec):
                    codec_pref = 3
                elif ext == "mp4":
                    codec_pref = 2
                else:
                    codec_pref = 1
            else:
                if ext == "mp4":
                    codec_pref = 2
                else:
                    codec_pref = 1
            fps = float(fmt.get("fps") or 0)
            tbr = float(fmt.get("vbr") or fmt.get("tbr") or 0)
            if not has_ffmpeg:
                return (has_audio, codec_pref, fps, tbr)
            return (codec_pref, has_audio, fps, tbr)

        for fmt in all_video_candidates:
            height = int(fmt.get("height") or 0)
            if height <= 0:
                continue
            prev = by_height.get(height)
            if prev is None or _video_rank(fmt) > _video_rank(prev):
                by_height[height] = fmt

        sorted_heights = sorted(by_height.keys(), reverse=True)
        video_variants: list[MediaVariant] = []

        for idx, height in enumerate(sorted_heights[:7]):
            fmt = by_height[height]
            fmt_id = str(fmt.get("format_id") or "")
            width = int(fmt.get("width") or 0) or None
            fps = float(fmt.get("fps") or 0) or None
            vcodec = _codec_family(fmt.get("vcodec"))
            has_audio = str(fmt.get("acodec") or "none") != "none"
            res_tag = format_resolution_tag(width, height)
            fps_tag = f" {int(round(fps))}fps" if fps and fps >= 48 else ""
            raw_size = fmt.get("filesize") or fmt.get("filesize_approx")

            if has_audio and fmt.get("url"):
                ext = normalize_ext(fmt.get("ext"), "mp4")
                token = self.register_token(
                    url=str(fmt["url"]),
                    title=title,
                    ext=ext,
                    suffix=f"{height}p",
                    headers=fmt.get("http_headers") or self.build_download_headers(cookie=cookie),
                    download_mode="direct",
                    source_url=canonical_url,
                    cookie=cookie,
                    browser_cookies=browser_cookies,
                )
                label = f"{res_tag}{fps_tag} · {ext.upper()}" + (f" ({vcodec})" if vcodec else "")
                video_variants.append(
                    MediaVariant(
                        label=label,
                        quality=res_tag,
                        ext=ext,
                        width=width,
                        height=height,
                        fps=fps,
                        filesize=int(fmt["filesize"]) if fmt.get("filesize") else None,
                        filesize_approx=int(fmt["filesize_approx"]) if fmt.get("filesize_approx") else None,
                        vcodec=vcodec or None,
                        acodec=str(fmt.get("acodec") or "") or None,
                        bitrate=int((fmt.get("tbr") or 0) * 1000) or None,
                        watermark_free=True,
                        is_default=(idx == 0),
                        download_mode="direct",
                        token=token,
                        direct_url=str(fmt["url"]),
                    )
                )
            elif has_ffmpeg and fmt_id:
                audio_selector = f"{best_audio['format_id']}" if best_audio and best_audio.get("format_id") else "bestaudio"
                selector = f"{fmt_id}+{audio_selector}/bestvideo[height<={height}]+bestaudio/best"
                est_size = (int(raw_size) + best_audio_size) if raw_size else None
                merge_ext = "mp4"
                token = self.register_token(
                    url=str(fmt.get("url") or canonical_url),
                    title=title,
                    ext=merge_ext,
                    suffix=f"{height}p",
                    download_mode="ytdlp_merge",
                    source_url=canonical_url,
                    ytdlp_format=selector,
                    cookie=cookie,
                    browser_cookies=browser_cookies,
                )
                label = f"{res_tag}{fps_tag} · MP4 原画合成" + (f" ({vcodec})" if vcodec else "")
                video_variants.append(
                    MediaVariant(
                        label=label,
                        quality=res_tag,
                        ext=merge_ext,
                        width=width,
                        height=height,
                        fps=fps,
                        filesize=None,
                        filesize_approx=est_size,
                        vcodec=vcodec or None,
                        acodec="AAC/Opus",
                        bitrate=int((fmt.get("tbr") or 0) * 1000) or None,
                        watermark_free=True,
                        is_default=(idx == 0),
                        download_mode="ytdlp_merge",
                        token=token,
                    )
                )

        # Fallback if formats list was empty or non-standard
        if not video_variants and info.get("url"):
            ext = normalize_ext(info.get("ext"), "mp4")
            token = self.register_token(
                url=str(info["url"]),
                title=title,
                ext=ext,
                headers=info.get("http_headers") or self.build_download_headers(cookie=cookie),
                cookie=cookie,
                browser_cookies=browser_cookies,
            )
            video_variants.append(
                MediaVariant(
                    label=f"最佳画质 · {ext.upper()}",
                    quality="原画",
                    ext=ext,
                    width=info.get("width"),
                    height=info.get("height"),
                    watermark_free=True,
                    is_default=True,
                    download_mode="direct",
                    token=token,
                    direct_url=str(info["url"]),
                )
            )

        # Preview stream for inline HTML5 player: pick best progressive MP4
        progressive.sort(
            key=lambda f: (1 if f.get("ext") == "mp4" else 0, int(f.get("height") or 0)),
            reverse=True,
        )
        preview_token: str | None = None
        if progressive and progressive[0].get("url"):
            pf = progressive[0]
            preview_token = self.register_token(
                url=str(pf["url"]),
                title=title,
                ext=normalize_ext(pf.get("ext"), "mp4"),
                suffix="preview",
                headers=pf.get("http_headers") or self.build_download_headers(cookie=cookie),
                cookie=cookie,
                browser_cookies=browser_cookies,
            )

        media_items: list[MediaItem] = []
        if video_variants:
            top = video_variants[0]
            media_items.append(
                MediaItem(
                    id=f"yt_video_{video_id or '0'}",
                    type=MediaType.VIDEO,
                    title=title,
                    index=0,
                    width=top.width,
                    height=top.height,
                    duration=float(info.get("duration") or 0) or None,
                    thumbnail_token=cover_token,
                    preview_token=preview_token,
                    watermark_free=True,
                    variants=video_variants,
                )
            )

        # Audio-only item
        audio_variants: list[MediaVariant] = []
        if best_audio and best_audio.get("url"):
            a_ext = normalize_ext(best_audio.get("ext"), "m4a")
            abr = int(round(float(best_audio.get("abr") or best_audio.get("tbr") or 0)))
            a_token = self.register_token(
                url=str(best_audio["url"]),
                title=title,
                ext=a_ext,
                suffix="audio",
                headers=best_audio.get("http_headers") or self.build_download_headers(cookie=cookie),
                download_mode="direct",
                source_url=canonical_url,
                cookie=cookie,
                browser_cookies=browser_cookies,
            )
            audio_variants.append(
                MediaVariant(
                    label=f"原始音频 · {a_ext.upper()}" + (f" ({abr}kbps)" if abr else ""),
                    quality=f"{abr}kbps" if abr else "原始音质",
                    ext=a_ext,
                    filesize=int(best_audio["filesize"]) if best_audio.get("filesize") else None,
                    filesize_approx=int(best_audio["filesize_approx"]) if best_audio.get("filesize_approx") else None,
                    acodec=str(best_audio.get("acodec") or "") or None,
                    bitrate=abr * 1000 if abr else None,
                    watermark_free=True,
                    is_default=True,
                    download_mode="direct",
                    token=a_token,
                    direct_url=str(best_audio["url"]),
                )
            )
        if has_ffmpeg:
            mp3_token = self.register_token(
                url=canonical_url,
                title=title,
                ext="mp3",
                suffix="audio",
                download_mode="ytdlp_audio",
                source_url=canonical_url,
                ytdlp_format="bestaudio/best",
                audio_format="mp3",
                cookie=cookie,
                browser_cookies=browser_cookies,
            )
            audio_variants.append(
                MediaVariant(
                    label="高码率转换 · MP3 (320kbps)",
                    quality="320kbps",
                    ext="mp3",
                    acodec="MP3",
                    watermark_free=True,
                    is_default=(len(audio_variants) == 0),
                    download_mode="ytdlp_audio",
                    token=mp3_token,
                )
            )
        if audio_variants:
            media_items.append(
                MediaItem(
                    id=f"yt_audio_{video_id or '0'}",
                    type=MediaType.AUDIO,
                    title=f"{title} (纯音频)",
                    index=len(media_items),
                    duration=float(info.get("duration") or 0) or None,
                    thumbnail_token=cover_token,
                    preview_token=audio_variants[0].token if audio_variants[0].download_mode == "direct" else None,
                    watermark_free=True,
                    variants=audio_variants,
                )
            )

        # Original high-res cover thumbnail item
        if best_thumb_url and cover_token:
            thumb_ext = guess_ext_from_url(best_thumb_url, "jpg")
            media_items.append(
                MediaItem(
                    id=f"yt_thumb_{video_id or '0'}",
                    type=MediaType.IMAGE,
                    title="原始高清封面图",
                    index=len(media_items),
                    thumbnail_token=cover_token,
                    preview_token=cover_token,
                    watermark_free=True,
                    variants=[
                        MediaVariant(
                            label=f"封面原图 · {thumb_ext.upper()}",
                            quality="原图",
                            ext=thumb_ext,
                            watermark_free=True,
                            is_default=True,
                            download_mode="direct",
                            token=cover_token,
                            direct_url=best_thumb_url,
                        )
                    ],
                )
            )

        author = AuthorInfo(
            name=info.get("uploader") or info.get("channel"),
            handle=info.get("uploader_id"),
            url=info.get("uploader_url") or info.get("channel_url"),
        )

        warnings: list[str] = []
        if not has_ffmpeg:
            warnings.append("未检测到 FFmpeg，高分辨率 YouTube 视频流无法自动合并音轨，仅展示可直下格式。")

        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=canonical_url,
            content_id=video_id or None,
            title=title,
            description=(info.get("description") or "")[:500] or None,
            author=author,
            published_at=_format_upload_date(info.get("upload_date")),
            cover_token=cover_token,
            media_items=media_items,
            extractor_used="yt-dlp",
            warnings=warnings,
            stats={
                "views": info.get("view_count"),
                "likes": info.get("like_count"),
                "comments": info.get("comment_count"),
            },
        )
