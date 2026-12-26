from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

from backend.extractors.base import BaseExtractor, ExtractionError
from backend.models import AuthorInfo, ExtractResult, MediaItem, MediaType, MediaVariant, Platform
from backend.utils.http_client import fetch_url, probe_url_ok
from backend.utils.media_probe import format_resolution_tag, guess_ext_from_url, normalize_ext
from backend.utils.url_parser import ParsedTarget
from backend.utils.ytdlp_runner import ProgressCallback, YtDlpError, extract_info

INITIAL_STATE_RE = re.compile(
    r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*(?:;</script>|</script>)",
    re.DOTALL,
)
JS_UNDEFINED_RE = re.compile(r"(?<=[:\[,\s])undefined(?=[,\]\}\s])")


def parse_xhs_initial_state(html: str) -> dict[str, Any] | None:
    m = INITIAL_STATE_RE.search(html)
    if not m:
        return None
    raw = m.group(1).strip()
    # Replace JavaScript `undefined` literals with valid JSON `null`
    normalized = JS_UNDEFINED_RE.sub("null", raw)
    try:
        return json.loads(normalized)
    except json.JSONDecodeError:
        return None


def _extract_xhs_image_token(url: str, trace_id: str | None = None, file_id: str | None = None) -> str | None:
    if trace_id and trace_id.strip():
        return trace_id.strip().lstrip("/")
    if file_id and file_id.strip():
        return file_id.strip().lstrip("/")
    parsed = urlparse(url)
    path = parsed.path.lstrip("/")
    if not path:
        return None
    # Strip !nd_dft_wlteh_webp_3 style processing suffix
    base = path.split("!", 1)[0]
    # Remove leading date/hash segments like 20251225/abcdef0123456789/spectrum/1040g... or /1040g...
    m_spec = re.search(r"(spectrum/[A-Za-z0-9_.-]+)$", base)
    if m_spec:
        return m_spec.group(1)
    m_id = re.search(r"(notes_pre_post/[A-Za-z0-9_.-]+|[0-9a-zA-Z]{20,}[A-Za-z0-9_.-]*)$", base)
    if m_id:
        return m_id.group(1)
    return base


def build_xhs_clean_image_candidates(img: dict[str, Any]) -> list[str]:
    """Build ordered watermark-free original image URL candidates for a Xiaohongshu image."""
    raw_urls: list[str] = []
    for key in ("urlDefault", "url", "urlPre"):
        if img.get(key):
            raw_urls.append(str(img[key]))
    for info in img.get("infoList") or []:
        if isinstance(info, dict) and info.get("url"):
            # Prefer WB_DFT (default full-size) over WB_PRV (preview)
            if info.get("imageScene") == "WB_DFT":
                raw_urls.insert(0, str(info["url"]))
            else:
                raw_urls.append(str(info["url"]))

    normalized_raw = [u.replace("http://", "https://", 1) if u.startswith("http://") else u for u in raw_urls]
    primary_raw = normalized_raw[0] if normalized_raw else ""

    token = _extract_xhs_image_token(primary_raw, img.get("traceId"), img.get("fileId"))
    candidates: list[str] = []

    if token:
        # Clean watermark-free PNG/original endpoints on XHS CDN
        candidates.append(f"https://ci.xiaohongshu.com/{token}?imageView2/2/w/0/format/png")
        candidates.append(f"https://sns-img-bd.xhscdn.com/{token}")
        candidates.append(f"https://sns-img-hw.xhscdn.com/{token}")

    # Also rewrite `!nd_dft_wlteh_...` (potentially watermarked) to `!nd_dft_wgth_jpg_3` (non-watermarked)
    for u in normalized_raw:
        if "!" in u:
            prefix, suffix = u.split("!", 1)
            if "wlteh" in suffix or "wl" in suffix:
                candidates.append(f"{prefix}!nd_dft_wgth_jpg_3")
        candidates.append(u)

    # Deduplicate preserving priority
    deduped: list[str] = []
    seen: set[str] = set()
    for c in candidates:
        if c and c not in seen:
            seen.add(c)
            deduped.append(c)
    return deduped


def _locate_note_dict(state: dict[str, Any], note_id: str | None) -> dict[str, Any] | None:
    note_section = state.get("note") or {}
    detail_map = note_section.get("noteDetailMap") or {}
    if isinstance(detail_map, dict):
        if note_id and note_id in detail_map and isinstance(detail_map[note_id], dict):
            n = detail_map[note_id].get("note")
            if isinstance(n, dict) and n:
                return n
        for val in detail_map.values():
            if isinstance(val, dict) and isinstance(val.get("note"), dict) and val["note"]:
                return val["note"]

    # Mobile discovery page layout
    note_data = (state.get("noteData") or {}).get("data") or {}
    if isinstance(note_data.get("noteData"), dict) and note_data["noteData"]:
        return note_data["noteData"]

    return None


class XiaohongshuExtractor(BaseExtractor):
    platform = Platform.XIAOHONGSHU

    async def extract(
        self,
        target: ParsedTarget,
        *,
        cookie: str | None = None,
        browser_cookies: str | None = None,
        allow_third_party_apis: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> ExtractResult:
        errors: list[str] = []

        # Strategy 1: Fetch note page with Chrome TLS impersonation and parse __INITIAL_STATE__
        await self.emit_progress(
            on_progress,
            stage="xhs_html",
            percent=32,
            message="正在获取小红书笔记页面数据…",
            detail="解析原始视频母片与无水印原图",
        )
        try:
            headers = self.build_download_headers(
                mobile=False,
                referer="https://www.xiaohongshu.com/",
                cookie=cookie,
            )
            resp = await fetch_url(
                target.resolved_url,
                headers=headers,
                mobile=False,
                impersonate=True,
                timeout=20.0,
            )
            state = parse_xhs_initial_state(resp.text)
            if state:
                note = _locate_note_dict(state, target.content_id)
                if note and (note.get("imageList") or note.get("video")):
                    await self.emit_progress(
                        on_progress,
                        stage="xhs_probe",
                        percent=68,
                        message="正在探测无水印原图 / 母片节点…",
                    )
                    return await self.parse_note_dict(note, target=target, cookie=cookie, probe_candidates=True)
                errors.append("页面未返回笔记详情（可能触发登录验证或链接缺少 xsec_token）")
            else:
                errors.append(f"未在页面中找到 __INITIAL_STATE__ (HTTP {resp.status_code})")
        except Exception as exc:
            errors.append(f"html: {exc}")

        # Strategy 2: yt-dlp fallback (supports XHS video notes & browser cookies)
        await self.emit_progress(
            on_progress,
            stage="ytdlp",
            percent=78,
            message="正在尝试本机 yt-dlp 解析小红书视频…",
        )
        try:
            info = await extract_info(
                target.resolved_url,
                cookie_header=cookie,
                browser_cookies=browser_cookies,
                on_progress=on_progress,
            )
            return self._parse_ytdlp_info(info, target=target, cookie=cookie, browser_cookies=browser_cookies)
        except YtDlpError as exc:
            errors.append(f"yt-dlp: {exc}")

        raise ExtractionError(
            "小红书解析失败：可能触发了小红书登录风控、链接缺少 xsec_token，或笔记已删除/私密。"
            "建议直接粘贴小红书 App 分享的完整链接，或在右上角「设置」中配置小红书浏览器 Cookie 后重试。"
            f"（详情：{'; '.join(errors[-2:])}）",
            needs_cookie=True,
        )

    async def parse_note_dict(
        self,
        note: dict[str, Any],
        *,
        target: ParsedTarget,
        cookie: str | None = None,
        probe_candidates: bool = True,
    ) -> ExtractResult:
        note_id = str(note.get("noteId") or note.get("id") or target.content_id or "")
        raw_title = str(note.get("title") or "").strip()
        desc = str(note.get("desc") or "").strip()
        user = note.get("user") or {}
        author_name = user.get("nickname") or "小红书用户"
        user_id = user.get("userId")
        title = (raw_title or (desc.splitlines()[0][:80] if desc else f"{author_name} 的小红书笔记")).strip()

        dl_headers = self.build_download_headers(mobile=False, referer="https://www.xiaohongshu.com/", cookie=cookie)
        avatar_token = self.register_preview_asset(user.get("avatar"), title="xhs_avatar", ext="jpg", headers=dl_headers)

        media_items: list[MediaItem] = []
        cover_token: str | None = None
        note_type = str(note.get("type") or "").lower()

        # Video Note
        video = note.get("video") or {}
        if note_type == "video" or (isinstance(video, dict) and (video.get("consumer") or video.get("media"))):
            variants: list[MediaVariant] = []
            seen_urls: set[str] = set()

            # 1) Primary watermark-free master video via originVideoKey
            origin_key = (video.get("consumer") or {}).get("originVideoKey")
            if origin_key:
                key_clean = str(origin_key).lstrip("/")
                mirrors = [
                    f"https://sns-video-bd.xhscdn.com/{key_clean}",
                    f"https://sns-video-hw.xhscdn.com/{key_clean}",
                    f"https://sns-video-al.xhscdn.com/{key_clean}",
                    f"https://sns-video-qc.xhscdn.com/{key_clean}",
                ]
                chosen_master: str | None = None
                chosen_size: int | None = None
                if probe_candidates:
                    for m_url in mirrors:
                        ok, size, _ = await probe_url_ok(m_url, headers=dl_headers, timeout=6.0)
                        if ok:
                            chosen_master = m_url
                            chosen_size = size
                            break
                else:
                    chosen_master = mirrors[0]

                if chosen_master:
                    seen_urls.add(chosen_master)
                    capa = video.get("capa") or {}
                    meta = (video.get("media") or {}).get("video") or {}
                    w = meta.get("width")
                    h = meta.get("height")
                    res_tag = format_resolution_tag(w, h)
                    tok = self.register_token(
                        url=chosen_master,
                        title=title,
                        ext="mp4",
                        suffix="orig_nowm",
                        headers=dl_headers,
                        backup_urls=[m for m in mirrors if m != chosen_master],
                    )
                    variants.append(
                        MediaVariant(
                            label=f"{res_tag} 原始母片无水印 · MP4",
                            quality=f"{res_tag} 母片",
                            ext="mp4",
                            width=w,
                            height=h,
                            filesize=chosen_size,
                            watermark_free=True,
                            is_default=True,
                            token=tok,
                            direct_url=chosen_master,
                        )
                    )

            # 2) Encoded streams (h264 / h265 / av1)
            stream_map = ((video.get("media") or {}).get("stream") or {})
            stream_candidates: list[tuple[str, dict[str, Any]]] = []
            for codec_key in ("h264", "h265", "av1"):
                for s in stream_map.get(codec_key) or []:
                    if isinstance(s, dict) and s.get("masterUrl"):
                        stream_candidates.append((codec_key.upper(), s))

            stream_candidates.sort(
                key=lambda pair: (
                    int(pair[1].get("height") or 0) * int(pair[1].get("width") or 0),
                    int(pair[1].get("videoBitrate") or 0),
                ),
                reverse=True,
            )

            for codec_label, s in stream_candidates:
                m_url = str(s["masterUrl"]).replace("http://", "https://", 1)
                if m_url in seen_urls:
                    continue
                seen_urls.add(m_url)
                backups = [str(b).replace("http://", "https://", 1) for b in (s.get("backupUrls") or []) if b]
                w = s.get("width")
                h = s.get("height")
                res_tag = format_resolution_tag(w, h)
                tok = self.register_token(
                    url=m_url,
                    title=title,
                    ext="mp4",
                    suffix=f"{h or 'hd'}p_{codec_label.lower()}",
                    headers=dl_headers,
                    backup_urls=backups,
                )
                variants.append(
                    MediaVariant(
                        label=f"{res_tag} 无水印 · MP4 ({codec_label})",
                        quality=res_tag,
                        ext="mp4",
                        width=w,
                        height=h,
                        fps=float(s.get("fps") or 0) or None,
                        filesize=int(s["size"]) if s.get("size") else None,
                        vcodec=codec_label,
                        bitrate=int(s.get("videoBitrate") or 0) or None,
                        watermark_free=True,
                        is_default=(len(variants) == 0),
                        token=tok,
                        direct_url=m_url,
                    )
                )

            # Cover from first imageList item if present
            img_list = note.get("imageList") or []
            if img_list:
                cands = build_xhs_clean_image_candidates(img_list[0])
                if cands:
                    cover_token = self.register_preview_asset(
                        cands[-1],
                        title=f"{title}_cover",
                        ext=guess_ext_from_url(cands[-1], "jpg"),
                        headers=dl_headers,
                        backup_urls=cands[:-1],
                    )

            if variants:
                capa = video.get("capa") or {}
                dur = float(capa.get("duration") or 0) or None
                media_items.append(
                    MediaItem(
                        id=f"xhs_vid_{note_id or '0'}",
                        type=MediaType.VIDEO,
                        title=title,
                        index=0,
                        width=variants[0].width,
                        height=variants[0].height,
                        duration=dur,
                        thumbnail_token=cover_token,
                        preview_token=variants[0].token,
                        watermark_free=True,
                        variants=variants,
                    )
                )

        # Image Note (or cover images when not video)
        image_list = note.get("imageList") or []
        if image_list and not media_items:
            preferred_pattern_idx: int | None = None

            for idx, img in enumerate(image_list):
                if not isinstance(img, dict):
                    continue
                candidates = build_xhs_clean_image_candidates(img)
                if not candidates:
                    continue

                chosen_url = candidates[0]
                chosen_ext = "png" if "format/png" in chosen_url else guess_ext_from_url(chosen_url, "jpg")

                # Probe the first image's candidate URLs once to ensure 200 OK watermark-free delivery
                if probe_candidates and idx == 0:
                    for c_idx, cand in enumerate(candidates):
                        ok, _, ctype = await probe_url_ok(cand, headers=dl_headers, timeout=6.0)
                        if ok:
                            preferred_pattern_idx = c_idx
                            chosen_url = cand
                            if ctype and "png" in ctype:
                                chosen_ext = "png"
                            elif ctype and "webp" in ctype:
                                chosen_ext = "webp"
                            elif ctype and "jpeg" in ctype:
                                chosen_ext = "jpg"
                            break
                elif preferred_pattern_idx is not None and preferred_pattern_idx < len(candidates):
                    chosen_url = candidates[preferred_pattern_idx]
                    chosen_ext = "png" if "format/png" in chosen_url else guess_ext_from_url(chosen_url, "jpg")

                backups = [c for c in candidates if c != chosen_url]
                w = img.get("width")
                h = img.get("height")
                tok = self.register_token(
                    url=chosen_url,
                    title=title,
                    ext=chosen_ext,
                    suffix=f"img{idx + 1}",
                    headers=dl_headers,
                    backup_urls=backups,
                )
                cover_token = cover_token or tok
                media_items.append(
                    MediaItem(
                        id=f"xhs_img_{note_id}_{idx}",
                        type=MediaType.IMAGE,
                        title=f"笔记原图 {idx + 1}",
                        index=len(media_items),
                        width=w,
                        height=h,
                        thumbnail_token=tok,
                        preview_token=tok,
                        watermark_free=True,
                        variants=[
                            MediaVariant(
                                label=f"原图无水印 · {chosen_ext.upper()}" + (f" ({w}×{h})" if w and h else ""),
                                quality="原图",
                                ext=chosen_ext,
                                width=w,
                                height=h,
                                watermark_free=True,
                                is_default=True,
                                token=tok,
                                direct_url=chosen_url,
                            )
                        ],
                    )
                )

                # Live Photo (实况图) clip if present!
                if img.get("livePhoto") and isinstance(img.get("stream"), dict):
                    lp_stream = img["stream"]
                    lp_urls: list[str] = []
                    for ck in ("h264", "h265", "av1"):
                        for entry in lp_stream.get(ck) or []:
                            if isinstance(entry, dict) and entry.get("masterUrl"):
                                lp_urls.append(str(entry["masterUrl"]).replace("http://", "https://", 1))
                    if lp_urls:
                        lp_tok = self.register_token(
                            url=lp_urls[0],
                            title=title,
                            ext="mp4",
                            suffix=f"live{idx + 1}",
                            headers=dl_headers,
                            backup_urls=lp_urls[1:],
                        )
                        media_items.append(
                            MediaItem(
                                id=f"xhs_live_{note_id}_{idx}",
                                type=MediaType.LIVE_PHOTO,
                                title=f"实况动态视频 {idx + 1}",
                                index=len(media_items),
                                width=w,
                                height=h,
                                thumbnail_token=tok,
                                preview_token=lp_tok,
                                watermark_free=True,
                                variants=[
                                    MediaVariant(
                                        label="实况视频无水印 · MP4",
                                        quality="实况原画",
                                        ext="mp4",
                                        width=w,
                                        height=h,
                                        watermark_free=True,
                                        is_default=True,
                                        token=lp_tok,
                                        direct_url=lp_urls[0],
                                    )
                                ],
                            )
                        )

        if not media_items:
            raise ExtractionError("未能在小红书笔记中找到视频或图片资源")

        interact = note.get("interactInfo") or {}

        def _parse_count(val: Any) -> int | None:
            if isinstance(val, int):
                return val
            if isinstance(val, str) and val.isdigit():
                return int(val)
            return None

        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=target.resolved_url,
            content_id=note_id or None,
            title=title,
            description=desc or None,
            author=AuthorInfo(
                name=author_name,
                handle=user_id,
                avatar_token=avatar_token,
                url=f"https://www.xiaohongshu.com/user/profile/{user_id}" if user_id else None,
            ),
            cover_token=cover_token,
            media_items=media_items,
            extractor_used="xiaohongshu-initial-state",
            stats={
                "likes": _parse_count(interact.get("likedCount")),
                "comments": _parse_count(interact.get("commentCount")),
                "shares": _parse_count(interact.get("shareCount")),
            },
        )

    def _parse_ytdlp_info(
        self,
        info: dict[str, Any],
        *,
        target: ParsedTarget,
        cookie: str | None = None,
        browser_cookies: str | None = None,
    ) -> ExtractResult:
        title = str(info.get("title") or "小红书视频").strip()[:100]
        note_id = str(info.get("id") or target.content_id or "")
        headers = self.build_download_headers(referer="https://www.xiaohongshu.com/", cookie=cookie)
        formats = [
            f for f in (info.get("formats") or [])
            if f.get("url")
            and str(f.get("vcodec") or "").lower() != "none"
            and "m3u8" not in str(f.get("protocol") or "").lower()
            and ".m3u8" not in str(f.get("url") or "").lower()
        ]
        formats.sort(key=lambda f: (int(f.get("height") or 0) * int(f.get("width") or 0), float(f.get("tbr") or 0)), reverse=True)
        if not formats and info.get("url"):
            formats = [info]

        cover_token = self.register_preview_asset(info.get("thumbnail"), title=f"{title}_cover", ext="jpg", headers=headers)
        variants: list[MediaVariant] = []
        for f in formats[:5]:
            w, h = f.get("width"), f.get("height")
            ext = normalize_ext(f.get("ext"), "mp4")
            res_tag = format_resolution_tag(w, h)
            tok = self.register_token(
                url=str(f["url"]),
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
                    direct_url=str(f["url"]),
                )
            )
        if not variants:
            raise ExtractionError("yt-dlp 未找到小红书视频流")

        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=str(info.get("webpage_url") or target.resolved_url),
            content_id=note_id or None,
            title=title,
            description=info.get("description"),
            author=AuthorInfo(name=info.get("uploader")),
            cover_token=cover_token,
            media_items=[
                MediaItem(
                    id=f"xhs_ytdlp_{note_id or '0'}",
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
            stats={"likes": info.get("like_count")},
        )
