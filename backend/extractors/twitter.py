from __future__ import annotations

import json
import math
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import httpx

from backend.config import DESKTOP_USER_AGENT, find_executable
from backend.extractors.base import BaseExtractor, ExtractionError
from backend.models import AuthorInfo, ExtractResult, MediaItem, MediaType, MediaVariant, Platform
from backend.utils.http_client import fetch_url
from backend.utils.media_probe import format_resolution_tag, guess_ext_from_url, normalize_ext
from backend.utils.url_parser import ParsedTarget
from backend.utils.ytdlp_runner import ProgressCallback, YtDlpError, extract_info

# X official public web-client bearer token & TweetResultByRestId GraphQL query (same as yt-dlp)
_X_WEB_BEARER = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
    "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)
_X_GRAPHQL_ENDPOINT = "2ICDjqPd81tulZcYrtpTuQ/TweetResultByRestId"
_X_GRAPHQL_FEATURES: dict[str, bool] = {
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "tweetypie_unmention_optimization_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": False,
    "tweet_awards_web_tipping_enabled": False,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": True,
    "responsive_web_graphql_exclude_directive_enabled": True,
    "verified_phone_label_enabled": False,
    "responsive_web_media_download_video_enabled": False,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "responsive_web_enhance_cards_enabled": False,
}


def _is_hls_format(fmt: dict[str, Any]) -> bool:
    proto = str(fmt.get("protocol") or "").lower()
    url = str(fmt.get("url") or "").lower()
    if "m3u8" in proto or "dash" in proto:
        return True
    if ".m3u8" in url or ".mpd" in url:
        return True
    return False


def _is_video_format(fmt: dict[str, Any]) -> bool:
    if not fmt.get("url"):
        return False
    # In yt-dlp, vcodec="none" explicitly means audio-only; vcodec=None means combined stream with unknown codec
    if str(fmt.get("vcodec") or "").lower() == "none":
        return False
    fid = str(fmt.get("format_id") or "").lower()
    if fid.startswith("hls-audio"):
        return False
    return True


def _extract_cookie_value(cookie_header: str | None, name: str) -> str | None:
    if not cookie_header:
        return None
    for part in cookie_header.split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip() == name:
            val = v.strip().strip('"')
            if val:
                return val
    return None


def _unwrap_graphql_tweet(node: Any) -> dict[str, Any] | None:
    if not isinstance(node, dict):
        return None
    typename = node.get("__typename")
    if typename == "TweetWithVisibilityResults" and isinstance(node.get("tweet"), dict):
        return node["tweet"]
    if typename in ("TweetUnavailable", "TweetTombstone"):
        return None
    if "legacy" in node or "core" in node:
        return node
    return None


def _is_twitter_gif(media_type: str | None, urls: list[str] | None = None) -> bool:
    mt = (media_type or "").strip().lower()
    if mt in ("gif", "animated_gif"):
        return True
    for u in urls or []:
        if "/tweet_video/" in str(u).lower():
            return True
    return False


def upgrade_twimg_to_orig(url: str) -> tuple[str, str]:
    """Upgrade a pbs.twimg.com media URL to original uncompressed quality (?format=ext&name=orig)."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if "pbs.twimg.com" not in host or "/media/" not in parsed.path:
        return url, guess_ext_from_url(url, "jpg")

    qs = parse_qs(parsed.query)
    ext = "jpg"
    path = parsed.path

    # Handle /media/xxx.png or /media/xxx.jpg:large
    m = re.match(r"^(/media/[^.:/]+)\.([a-zA-Z0-9]+)(?::[a-zA-Z0-9_]+)?$", path)
    if m:
        path = m.group(1)
        ext = normalize_ext(m.group(2), "jpg")
    elif "format" in qs and qs["format"]:
        ext = normalize_ext(qs["format"][0], "jpg")

    if ext not in ("jpg", "png", "webp"):
        ext = "jpg"

    new_query = urlencode({"format": ext, "name": "orig"})
    orig_url = urlunparse((parsed.scheme or "https", parsed.netloc, path, "", new_query, ""))
    return orig_url, ext


def _syndication_token(tweet_id: str) -> str:
    # Deterministic token used by Twitter's public embed syndication endpoint
    val = (int(tweet_id) / 1e15) * math.pi
    base36 = ""
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    int_part = int(val)
    frac_part = val - int_part
    if int_part == 0:
        base36 = "0"
    else:
        n = int_part
        while n > 0:
            base36 = chars[n % 36] + base36
            n //= 36
    frac_digits = []
    f = frac_part
    for _ in range(10):
        f *= 36
        d = int(f)
        frac_digits.append(chars[d])
        f -= d
    token = (base36 + "".join(frac_digits)).replace("0", "").replace(".", "")
    return token[:12] or "1"


def _extract_screen_name(url: str) -> str | None:
    m = re.search(r"https?://(?:[^/]+)/([A-Za-z0-9_]{1,20})/status(?:es)?/\d+", url)
    if m and m.group(1).lower() not in ("i", "web", "status"):
        return m.group(1)
    return None


class XTwitterExtractor(BaseExtractor):
    platform = Platform.X

    def __init__(self) -> None:
        self._guest_token: str | None = None
        self._guest_token_expires: float = 0.0

    async def _get_guest_token(self, client: httpx.AsyncClient, *, force_refresh: bool = False) -> str:
        now = time.time()
        if not force_refresh and self._guest_token and now < self._guest_token_expires:
            return self._guest_token
        resp = await client.post(
            "https://api.x.com/1.1/guest/activate.json",
            headers={
                "Authorization": f"Bearer {_X_WEB_BEARER}",
                "User-Agent": DESKTOP_USER_AGENT,
            },
            content=b"",
        )
        if resp.status_code != 200:
            raise ExtractionError(f"X Guest Token 获取失败 (HTTP {resp.status_code})")
        gt = str((resp.json() or {}).get("guest_token") or "")
        if not gt:
            raise ExtractionError("X Guest Token 返回为空")
        self._guest_token = gt
        self._guest_token_expires = now + 900.0
        return gt

    async def _fetch_graphql_tweet(
        self,
        tweet_id: str,
        *,
        cookie: str | None = None,
    ) -> dict[str, Any]:
        params = {
            "variables": json.dumps(
                {
                    "tweetId": tweet_id,
                    "withCommunity": False,
                    "includePromotedContent": False,
                    "withVoice": False,
                },
                separators=(",", ":"),
            ),
            "features": json.dumps(_X_GRAPHQL_FEATURES, separators=(",", ":")),
            "fieldToggles": json.dumps({"withArticleRichContentState": False}, separators=(",", ":")),
        }
        url = f"https://x.com/i/api/graphql/{_X_GRAPHQL_ENDPOINT}"
        auth_token = _extract_cookie_value(cookie, "auth_token")
        ct0 = _extract_cookie_value(cookie, "ct0")

        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            for attempt in range(2):
                headers: dict[str, str] = {
                    "Authorization": f"Bearer {_X_WEB_BEARER}",
                    "User-Agent": DESKTOP_USER_AGENT,
                    "Accept": "*/*",
                    "Referer": "https://x.com/",
                    "x-twitter-client-language": "en",
                    "x-twitter-active-user": "yes",
                }
                if auth_token and ct0 and cookie:
                    headers["Cookie"] = cookie
                    headers["x-csrf-token"] = ct0
                    headers["x-twitter-auth-type"] = "OAuth2Session"
                else:
                    headers["x-guest-token"] = await self._get_guest_token(
                        client, force_refresh=(attempt > 0)
                    )

                resp = await client.get(url, headers=headers, params=params)
                if resp.status_code in (401, 403, 429) and attempt == 0 and not (auth_token and ct0):
                    continue
                if resp.status_code != 200:
                    raise ExtractionError(f"X GraphQL HTTP {resp.status_code}")
                payload = resp.json()
                raw_res = (((payload or {}).get("data") or {}).get("tweetResult") or {}).get("result")
                tweet_node = _unwrap_graphql_tweet(raw_res)
                if tweet_node is None:
                    raise ExtractionError("X GraphQL 未返回有效推文数据")
                return tweet_node
        raise ExtractionError("X GraphQL 请求失败")

    async def extract(
        self,
        target: ParsedTarget,
        *,
        cookie: str | None = None,
        browser_cookies: str | None = None,
        allow_third_party_apis: bool = False,
        on_progress: ProgressCallback | None = None,
    ) -> ExtractResult:
        tweet_id = target.content_id
        screen_name = _extract_screen_name(target.resolved_url) or "i"
        errors: list[str] = []

        if tweet_id:
            # Strategy 1: X official GraphQL API (direct, no third-party service; supports photos, GIFs, videos & quotes)
            await self.emit_progress(
                on_progress,
                stage="x_graphql",
                percent=28,
                message="正在直连 X 官方接口获取推文媒体…",
                detail="直连 x.com 官方 GraphQL 接口",
            )
            try:
                tweet_node = await self._fetch_graphql_tweet(tweet_id, cookie=cookie)
                return self.parse_graphql_tweet(tweet_node, target=target, cookie=cookie)
            except Exception as exc:
                errors.append(f"X-GraphQL: {exc}")

            # Strategy 2: Twitter official Syndication embed endpoint (direct fallback)
            await self.emit_progress(
                on_progress,
                stage="syndication",
                percent=42,
                message="正在尝试 X 官方嵌入接口…",
                detail="直连 cdn.syndication.twimg.com",
            )
            try:
                tok = _syndication_token(tweet_id)
                syn_url = f"https://cdn.syndication.twimg.com/tweet-result?id={tweet_id}&lang=en&token={tok}"
                resp = await fetch_url(syn_url, headers={"Accept": "application/json"}, impersonate=False, timeout=15.0)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and data.get("id_str"):
                        return self.parse_syndication_tweet(data, target=target, cookie=cookie)
                errors.append(f"Syndication HTTP {resp.status_code}")
            except Exception as exc:
                errors.append(f"Syndication: {exc}")

            if allow_third_party_apis:
                # Strategy 3 (opt-in third-party fallback): FxTwitter public API
                await self.emit_progress(
                    on_progress,
                    stage="fxtwitter",
                    percent=56,
                    message="官方接口受限，正在尝试 FxTwitter 第三方回退…",
                    detail="已开启第三方解析回退（不发送 Cookie）",
                )
                try:
                    fx_url = f"https://api.fxtwitter.com/{screen_name}/status/{tweet_id}"
                    resp = await fetch_url(fx_url, headers={"Accept": "application/json"}, impersonate=False, timeout=15.0)
                    if resp.status_code == 200:
                        data = resp.json()
                        tweet = data.get("tweet")
                        if isinstance(tweet, dict):
                            return self.parse_fxtwitter_tweet(tweet, target=target, cookie=cookie)
                    errors.append(f"FxTwitter HTTP {resp.status_code}")
                except Exception as exc:
                    errors.append(f"FxTwitter: {exc}")

                # Strategy 4 (opt-in third-party fallback): VxTwitter public API
                await self.emit_progress(
                    on_progress,
                    stage="vxtwitter",
                    percent=68,
                    message="正在尝试 VxTwitter 第三方回退…",
                    detail="已开启第三方解析回退（不发送 Cookie）",
                )
                try:
                    vx_url = f"https://api.vxtwitter.com/{screen_name}/status/{tweet_id}"
                    resp = await fetch_url(vx_url, headers={"Accept": "application/json"}, impersonate=False, timeout=15.0)
                    if resp.status_code == 200:
                        data = resp.json()
                        if isinstance(data, dict) and (data.get("media_extended") or data.get("mediaURLs")):
                            return self.parse_vxtwitter_tweet(data, target=target, cookie=cookie)
                    errors.append(f"VxTwitter HTTP {resp.status_code}")
                except Exception as exc:
                    errors.append(f"VxTwitter: {exc}")

        # Strategy 5: Local yt-dlp fallback (broadcast replays, cards & browser-cookie auth)
        await self.emit_progress(
            on_progress,
            stage="ytdlp",
            percent=76,
            message="正在使用本机 yt-dlp 解析 X 视频流…",
            detail="探测最高码率 MP4 原画与 HLS 流",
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

        third_party_hint = (
            " 当前已关闭第三方解析回退，可在右上角「设置」中配置 Cookie 或手动开启「允许第三方解析回退」后重试。"
            if not allow_third_party_apis
            else ""
        )
        raise ExtractionError(
            "X (Twitter) 媒体解析失败，可能是私密推文、受年龄限制推文或不包含视频/图片。"
            f"{third_party_hint}（详情：{'; '.join(errors[-2:])}）",
            needs_cookie=True,
        )

    def _build_gif_item(
        self,
        *,
        item_id: str,
        idx: int,
        title: str,
        mp4_url: str,
        backup_urls: list[str] | None = None,
        width: int | None = None,
        height: int | None = None,
        duration: float | None = None,
        thumbnail_token: str | None = None,
        headers: dict[str, str],
        cookie: str | None = None,
        browser_cookies: str | None = None,
    ) -> MediaItem:
        has_ffmpeg = bool(find_executable("ffmpeg"))
        dim_label = f" ({width}×{height})" if width and height else ""
        mp4_tok = self.register_token(
            url=mp4_url,
            title=title,
            ext="mp4",
            suffix=f"gif{idx + 1}",
            headers=headers,
            backup_urls=backup_urls,
            cookie=cookie,
            browser_cookies=browser_cookies,
        )

        variants: list[MediaVariant] = []
        if has_ffmpeg:
            orig_cap = None if (width and width <= 960) else 960
            gif_orig_tok = self.register_token(
                url=mp4_url,
                title=title,
                ext="gif",
                suffix=f"gif{idx + 1}",
                headers=headers,
                backup_urls=backup_urls,
                download_mode="ffmpeg_gif",
                gif_max_width=orig_cap,
                gif_fps=20,
                cookie=cookie,
                browser_cookies=browser_cookies,
            )
            variants.append(
                MediaVariant(
                    label=f"原始动图 · GIF{dim_label} (高清调色板转换)",
                    quality="原画 GIF",
                    ext="gif",
                    width=width,
                    height=height,
                    watermark_free=True,
                    is_default=True,
                    download_mode="ffmpeg_gif",
                    token=gif_orig_tok,
                )
            )
            if width is None or width > 500:
                gif_lite_tok = self.register_token(
                    url=mp4_url,
                    title=title,
                    ext="gif",
                    suffix=f"gif{idx + 1}_480p",
                    headers=headers,
                    backup_urls=backup_urls,
                    download_mode="ffmpeg_gif",
                    gif_max_width=480,
                    gif_fps=15,
                    cookie=cookie,
                    browser_cookies=browser_cookies,
                )
                variants.append(
                    MediaVariant(
                        label="轻量表情包 · GIF (≤480px · 适合聊天发送)",
                        quality="480p GIF",
                        ext="gif",
                        width=480 if width else None,
                        height=int(round(height * 480 / width)) if (width and height) else None,
                        watermark_free=True,
                        is_default=False,
                        download_mode="ffmpeg_gif",
                        token=gif_lite_tok,
                    )
                )

        variants.append(
            MediaVariant(
                label=f"原始循环动图 · MP4{dim_label} (无损直下)",
                quality="原画 MP4",
                ext="mp4",
                width=width,
                height=height,
                watermark_free=True,
                is_default=(len(variants) == 0),
                download_mode="direct",
                token=mp4_tok,
                direct_url=mp4_url,
            )
        )

        return MediaItem(
            id=item_id,
            type=MediaType.GIF,
            title=f"GIF 动图 {idx + 1}",
            index=idx,
            width=width,
            height=height,
            duration=duration,
            thumbnail_token=thumbnail_token,
            preview_token=mp4_tok,
            watermark_free=True,
            variants=variants,
        )

    def _maybe_append_short_video_gif_variant(
        self,
        variants: list[MediaVariant],
        *,
        idx: int,
        title: str,
        mp4_url: str,
        duration: float | None,
        width: int | None,
        height: int | None,
        headers: dict[str, str],
        cookie: str | None = None,
        browser_cookies: str | None = None,
    ) -> None:
        if not duration or duration <= 0 or duration > 20.0:
            return
        if not find_executable("ffmpeg"):
            return
        gif_tok = self.register_token(
            url=mp4_url,
            title=title,
            ext="gif",
            suffix=f"vid{idx + 1}_gif",
            headers=headers,
            download_mode="ffmpeg_gif",
            gif_max_width=480,
            gif_fps=15,
            cookie=cookie,
            browser_cookies=browser_cookies,
        )
        variants.append(
            MediaVariant(
                label="短视频转存 · GIF (≤480px · FFmpeg 转换)",
                quality="480p GIF",
                ext="gif",
                width=min(width, 480) if width else None,
                height=int(round(height * min(width, 480) / width)) if (width and height) else None,
                watermark_free=True,
                is_default=False,
                download_mode="ffmpeg_gif",
                token=gif_tok,
            )
        )

    def parse_graphql_tweet(
        self,
        tweet_node: dict[str, Any],
        *,
        target: ParsedTarget,
        cookie: str | None = None,
    ) -> ExtractResult:
        legacy = tweet_node.get("legacy") or {}
        tweet_id = str(tweet_node.get("rest_id") or legacy.get("id_str") or target.content_id or "")

        user_res = ((tweet_node.get("core") or {}).get("user_results") or {}).get("result") or {}
        user_legacy = user_res.get("legacy") or {}
        user_core = user_res.get("core") or {}
        handle = user_legacy.get("screen_name") or user_core.get("screen_name")
        author_name = user_legacy.get("name") or user_core.get("name") or handle or "X User"
        avatar_url = (user_res.get("avatar") or {}).get("image_url") or user_legacy.get("profile_image_url_https")

        note_text = (((tweet_node.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result") or {}).get("text")
        text = str(note_text or legacy.get("full_text") or "").strip()
        title = (text.splitlines()[0][:80] if text else f"{author_name} 的推文").strip()

        warnings: list[str] = []
        media_list = list((legacy.get("extended_entities") or {}).get("media") or [])
        if not media_list:
            media_list = list((legacy.get("entities") or {}).get("media") or [])

        if not media_list:
            quoted_raw = (tweet_node.get("quoted_status_result") or {}).get("result")
            quoted_node = _unwrap_graphql_tweet(quoted_raw)
            if quoted_node:
                q_legacy = quoted_node.get("legacy") or {}
                media_list = list(
                    (q_legacy.get("extended_entities") or {}).get("media")
                    or (q_legacy.get("entities") or {}).get("media")
                    or []
                )
                if media_list:
                    warnings.append("主推文未附带媒体，已自动提取其引用推文中的原始媒体。")

        headers = self.build_download_headers(referer="https://x.com/", cookie=cookie)
        avatar_token = self.register_preview_asset(avatar_url, title="x_avatar", ext="jpg", headers=headers)

        media_items: list[MediaItem] = []
        cover_token: str | None = None

        for idx, item in enumerate(media_list):
            mtype = str(item.get("type") or "").lower()
            orig_info = item.get("original_info") or {}
            orig_w, orig_h = orig_info.get("width"), orig_info.get("height")

            if mtype == "photo":
                raw_url = str(item.get("media_url_https") or "")
                if not raw_url:
                    continue
                orig_url, ext = upgrade_twimg_to_orig(raw_url)
                tok = self.register_token(
                    url=orig_url,
                    title=title,
                    ext=ext,
                    suffix=f"img{idx + 1}",
                    headers=headers,
                    backup_urls=[raw_url] if raw_url != orig_url else [],
                )
                cover_token = cover_token or tok
                dim_label = f" ({orig_w}×{orig_h})" if orig_w and orig_h else ""
                media_items.append(
                    MediaItem(
                        id=f"x_gql_img_{tweet_id}_{idx}",
                        type=MediaType.IMAGE,
                        title=f"图片 {idx + 1}",
                        index=idx,
                        width=orig_w,
                        height=orig_h,
                        thumbnail_token=tok,
                        preview_token=tok,
                        watermark_free=True,
                        variants=[
                            MediaVariant(
                                label=f"原始无损画质 · {ext.upper()}{dim_label}",
                                quality="原图 (orig)",
                                ext=ext,
                                width=orig_w,
                                height=orig_h,
                                watermark_free=True,
                                is_default=True,
                                token=tok,
                                direct_url=orig_url,
                            )
                        ],
                    )
                )
            elif mtype in ("video", "animated_gif", "gif"):
                vinfo = item.get("video_info") or {}
                mp4_variants = [
                    v for v in (vinfo.get("variants") or [])
                    if v.get("url")
                    and ".m3u8" not in str(v.get("url")).lower()
                    and ("mp4" in str(v.get("content_type") or "").lower() or ".mp4" in str(v.get("url")).lower())
                ]
                mp4_variants.sort(key=lambda v: int(v.get("bitrate") or 0), reverse=True)
                thumb_tok = self.register_preview_asset(
                    item.get("media_url_https"),
                    title=f"x_thumb_{idx + 1}",
                    ext="jpg",
                    headers=headers,
                )
                cover_token = cover_token or thumb_tok
                dur = float(vinfo.get("duration_millis") or 0) / 1000.0 or None
                candidate_urls = [str(v["url"]) for v in mp4_variants if v.get("url")]

                if _is_twitter_gif(mtype, candidate_urls) and candidate_urls:
                    media_items.append(
                        self._build_gif_item(
                            item_id=f"x_gql_gif_{tweet_id}_{idx}",
                            idx=idx,
                            title=title,
                            mp4_url=candidate_urls[0],
                            backup_urls=candidate_urls[1:],
                            width=orig_w,
                            height=orig_h,
                            duration=dur,
                            thumbnail_token=thumb_tok,
                            headers=headers,
                            cookie=cookie,
                        )
                    )
                    continue

                built: list[MediaVariant] = []
                seen_urls: set[str] = set()
                for v_idx, v in enumerate(mp4_variants):
                    v_url = str(v["url"])
                    if v_url in seen_urls:
                        continue
                    seen_urls.add(v_url)
                    br = int(v.get("bitrate") or 0) or None
                    m_dim = re.search(r"/(\d{3,4})x(\d{3,4})/", v_url)
                    vw = int(m_dim.group(1)) if m_dim else (orig_w if v_idx == 0 else None)
                    vh = int(m_dim.group(2)) if m_dim else (orig_h if v_idx == 0 else None)
                    res_tag = format_resolution_tag(vw, vh)
                    br_tag = f" · {round(br / 1000)}kbps" if br else ""
                    tok = self.register_token(
                        url=v_url,
                        title=title,
                        ext="mp4",
                        suffix=f"vid{idx + 1}_{vh or v_idx}",
                        headers=headers,
                    )
                    built.append(
                        MediaVariant(
                            label=f"{res_tag}{br_tag} · MP4",
                            quality=res_tag,
                            ext="mp4",
                            width=vw,
                            height=vh,
                            bitrate=br,
                            watermark_free=True,
                            is_default=(len(built) == 0),
                            download_mode="direct",
                            token=tok,
                            direct_url=v_url,
                        )
                    )
                if built:
                    self._maybe_append_short_video_gif_variant(
                        built,
                        idx=idx,
                        title=title,
                        mp4_url=built[0].direct_url or candidate_urls[0],
                        duration=dur,
                        width=built[0].width or orig_w,
                        height=built[0].height or orig_h,
                        headers=headers,
                        cookie=cookie,
                    )
                    media_items.append(
                        MediaItem(
                            id=f"x_gql_vid_{tweet_id}_{idx}",
                            type=MediaType.VIDEO,
                            title=f"视频 {idx + 1}",
                            index=idx,
                            width=built[0].width or orig_w,
                            height=built[0].height or orig_h,
                            duration=dur,
                            thumbnail_token=thumb_tok,
                            preview_token=built[0].token,
                            watermark_free=True,
                            variants=built,
                        )
                    )

        if not media_items:
            raise ExtractionError("该推文未包含媒体资源")

        views_raw = (tweet_node.get("views") or {}).get("count")
        views_count = int(views_raw) if str(views_raw or "").isdigit() else None
        canonical = f"https://x.com/{handle}/status/{tweet_id}" if (handle and tweet_id) else target.resolved_url
        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=canonical,
            content_id=tweet_id or None,
            title=title,
            description=text or None,
            author=AuthorInfo(
                name=author_name,
                handle=f"@{handle}" if handle else None,
                avatar_token=avatar_token,
                url=f"https://x.com/{handle}" if handle else None,
            ),
            published_at=legacy.get("created_at"),
            cover_token=cover_token,
            media_items=media_items,
            extractor_used="x-graphql",
            warnings=warnings,
            stats={
                "views": views_count,
                "likes": legacy.get("favorite_count"),
                "comments": legacy.get("reply_count"),
                "shares": legacy.get("retweet_count"),
            },
        )

    def parse_fxtwitter_tweet(
        self,
        tweet: dict[str, Any],
        *,
        target: ParsedTarget,
        cookie: str | None = None,
    ) -> ExtractResult:
        tweet_id = str(tweet.get("id") or target.content_id or "")
        author_raw = tweet.get("author") or {}
        author_name = author_raw.get("name") or author_raw.get("screen_name") or "X User"
        handle = author_raw.get("screen_name")
        avatar_url = author_raw.get("avatar_url")
        text = str(tweet.get("text") or "").strip()
        title = (text.splitlines()[0][:80] if text else f"{author_name} 的推文").strip()

        warnings: list[str] = []
        media_block = tweet.get("media") or {}
        all_media = media_block.get("all") or []
        if not all_media:
            all_media = list(media_block.get("photos") or []) + list(media_block.get("videos") or [])

        if not all_media and isinstance(tweet.get("quote"), dict):
            q_media = tweet["quote"].get("media") or {}
            all_media = q_media.get("all") or list(q_media.get("photos") or []) + list(q_media.get("videos") or [])
            if all_media:
                warnings.append("主推文未附带媒体，已自动提取其引用推文中的原始媒体。")

        if not all_media:
            raise ExtractionError("该 X 推文不包含可下载的视频或图片资源。")

        headers = self.build_download_headers(referer="https://x.com/", cookie=cookie)
        avatar_token = self.register_preview_asset(avatar_url, title=f"{handle or 'x'}_avatar", ext="jpg", headers=headers)

        media_items: list[MediaItem] = []
        cover_token: str | None = None

        for idx, item in enumerate(all_media):
            mtype = str(item.get("type") or "").lower()
            if mtype == "photo":
                raw_url = str(item.get("url") or "")
                if not raw_url:
                    continue
                orig_url, ext = upgrade_twimg_to_orig(raw_url)
                w = item.get("width")
                h = item.get("height")
                tok = self.register_token(
                    url=orig_url,
                    title=title,
                    ext=ext,
                    suffix=f"img{idx + 1}",
                    headers=headers,
                    backup_urls=[raw_url] if raw_url != orig_url else [],
                )
                if cover_token is None:
                    cover_token = tok
                dim_label = f" ({w}×{h})" if w and h else ""
                media_items.append(
                    MediaItem(
                        id=f"x_photo_{tweet_id}_{idx}",
                        type=MediaType.IMAGE,
                        title=f"图片 {idx + 1}",
                        index=idx,
                        width=w,
                        height=h,
                        thumbnail_token=tok,
                        preview_token=tok,
                        watermark_free=True,
                        variants=[
                            MediaVariant(
                                label=f"原始无损画质 · {ext.upper()}{dim_label}",
                                quality="原图 (orig)",
                                ext=ext,
                                width=w,
                                height=h,
                                watermark_free=True,
                                is_default=True,
                                download_mode="direct",
                                token=tok,
                                direct_url=orig_url,
                            )
                        ],
                    )
                )
            elif mtype in ("video", "gif", "animated_gif"):
                variants_raw = item.get("variants") or []
                mp4_variants = [
                    v for v in variants_raw
                    if v.get("url") and ("mp4" in str(v.get("content_type") or "").lower() or ".mp4" in str(v.get("url")))
                ]
                mp4_variants.sort(key=lambda v: int(v.get("bitrate") or 0), reverse=True)
                if not mp4_variants and item.get("url"):
                    mp4_variants = [{"url": item["url"], "bitrate": 0}]

                thumb_url = item.get("thumbnail_url")
                thumb_tok = self.register_preview_asset(thumb_url, title=f"{title}_thumb_{idx + 1}", ext="jpg", headers=headers)
                if cover_token is None:
                    cover_token = thumb_tok

                w = item.get("width")
                h = item.get("height")
                dur = float(item.get("duration") or 0) or None
                candidate_urls = [str(v["url"]) for v in mp4_variants if v.get("url")]

                if _is_twitter_gif(mtype, candidate_urls) and candidate_urls:
                    media_items.append(
                        self._build_gif_item(
                            item_id=f"x_gif_{tweet_id}_{idx}",
                            idx=idx,
                            title=title,
                            mp4_url=candidate_urls[0],
                            backup_urls=candidate_urls[1:],
                            width=w,
                            height=h,
                            duration=dur,
                            thumbnail_token=thumb_tok,
                            headers=headers,
                            cookie=cookie,
                        )
                    )
                    continue

                built_variants: list[MediaVariant] = []
                seen_urls: set[str] = set()
                for v_idx, v in enumerate(mp4_variants):
                    v_url = str(v["url"])
                    if v_url in seen_urls:
                        continue
                    seen_urls.add(v_url)
                    # Try parsing WxH from Twitter video URL path e.g. /vid/avc1/1280x720/
                    m_dim = re.search(r"/(\d{3,4})x(\d{3,4})/", v_url)
                    vw = int(m_dim.group(1)) if m_dim else (w if v_idx == 0 else None)
                    vh = int(m_dim.group(2)) if m_dim else (h if v_idx == 0 else None)
                    br = int(v.get("bitrate") or 0) or None
                    res_tag = format_resolution_tag(vw, vh)
                    br_tag = f" · {round(br / 1000)}kbps" if br else ""
                    tok = self.register_token(
                        url=v_url,
                        title=title,
                        ext="mp4",
                        suffix=f"vid{idx + 1}_{vh or v_idx}",
                        headers=headers,
                    )
                    built_variants.append(
                        MediaVariant(
                            label=f"{res_tag}{br_tag} · MP4",
                            quality=res_tag,
                            ext="mp4",
                            width=vw,
                            height=vh,
                            bitrate=br,
                            watermark_free=True,
                            is_default=(v_idx == 0),
                            download_mode="direct",
                            token=tok,
                            direct_url=v_url,
                        )
                    )
                if built_variants:
                    self._maybe_append_short_video_gif_variant(
                        built_variants,
                        idx=idx,
                        title=title,
                        mp4_url=built_variants[0].direct_url or candidate_urls[0],
                        duration=dur,
                        width=built_variants[0].width or w,
                        height=built_variants[0].height or h,
                        headers=headers,
                        cookie=cookie,
                    )
                    media_items.append(
                        MediaItem(
                            id=f"x_video_{tweet_id}_{idx}",
                            type=MediaType.VIDEO,
                            title=f"视频 {idx + 1}",
                            index=idx,
                            width=built_variants[0].width or w,
                            height=built_variants[0].height or h,
                            duration=dur,
                            thumbnail_token=thumb_tok,
                            preview_token=built_variants[0].token,
                            watermark_free=True,
                            variants=built_variants,
                        )
                    )

        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=str(tweet.get("url") or target.resolved_url),
            content_id=tweet_id or None,
            title=title,
            description=text or None,
            author=AuthorInfo(
                name=author_name,
                handle=f"@{handle}" if handle else None,
                avatar_token=avatar_token,
                url=f"https://x.com/{handle}" if handle else None,
            ),
            published_at=tweet.get("created_at"),
            cover_token=cover_token,
            media_items=media_items,
            extractor_used="fxtwitter-api",
            warnings=warnings,
            stats={
                "views": tweet.get("views"),
                "likes": tweet.get("likes"),
                "comments": tweet.get("replies"),
                "shares": tweet.get("retweets"),
            },
        )

    def parse_vxtwitter_tweet(
        self,
        data: dict[str, Any],
        *,
        target: ParsedTarget,
        cookie: str | None = None,
    ) -> ExtractResult:
        tweet_id = str(data.get("tweetID") or target.content_id or "")
        author_name = data.get("user_name") or data.get("user_screen_name") or "X User"
        handle = data.get("user_screen_name")
        text = str(data.get("text") or "").strip()
        title = (text.splitlines()[0][:80] if text else f"{author_name} 的推文").strip()
        headers = self.build_download_headers(referer="https://x.com/", cookie=cookie)
        avatar_token = self.register_preview_asset(data.get("user_profile_image_url"), title="x_avatar", ext="jpg", headers=headers)

        media_extended = data.get("media_extended") or []
        media_items: list[MediaItem] = []
        cover_token: str | None = None

        for idx, item in enumerate(media_extended):
            mtype = str(item.get("type") or "").lower()
            raw_url = str(item.get("url") or "")
            if not raw_url:
                continue
            size = item.get("size") or {}
            w = size.get("width")
            h = size.get("height")

            if mtype == "image":
                orig_url, ext = upgrade_twimg_to_orig(raw_url)
                tok = self.register_token(
                    url=orig_url,
                    title=title,
                    ext=ext,
                    suffix=f"img{idx + 1}",
                    headers=headers,
                    backup_urls=[raw_url] if raw_url != orig_url else [],
                )
                if cover_token is None:
                    cover_token = tok
                media_items.append(
                    MediaItem(
                        id=f"x_vx_photo_{tweet_id}_{idx}",
                        type=MediaType.IMAGE,
                        title=f"图片 {idx + 1}",
                        index=idx,
                        width=w,
                        height=h,
                        thumbnail_token=tok,
                        preview_token=tok,
                        watermark_free=True,
                        variants=[
                            MediaVariant(
                                label=f"原始无损画质 · {ext.upper()}",
                                quality="原图 (orig)",
                                ext=ext,
                                width=w,
                                height=h,
                                watermark_free=True,
                                is_default=True,
                                token=tok,
                                direct_url=orig_url,
                            )
                        ],
                    )
                )
            elif mtype in ("video", "gif", "animated_gif"):
                thumb_tok = self.register_preview_asset(item.get("thumbnail_url"), title=f"{title}_thumb", ext="jpg", headers=headers)
                if cover_token is None:
                    cover_token = thumb_tok
                dur = float(item.get("duration_millis") or 0) / 1000.0 or None
                if _is_twitter_gif(mtype, [raw_url]):
                    media_items.append(
                        self._build_gif_item(
                            item_id=f"x_vx_gif_{tweet_id}_{idx}",
                            idx=idx,
                            title=title,
                            mp4_url=raw_url,
                            width=w,
                            height=h,
                            duration=dur,
                            thumbnail_token=thumb_tok,
                            headers=headers,
                            cookie=cookie,
                        )
                    )
                    continue
                tok = self.register_token(url=raw_url, title=title, ext="mp4", suffix=f"vid{idx + 1}", headers=headers)
                res_tag = format_resolution_tag(w, h)
                vid_variants = [
                    MediaVariant(
                        label=f"{res_tag} · MP4",
                        quality=res_tag,
                        ext="mp4",
                        width=w,
                        height=h,
                        watermark_free=True,
                        is_default=True,
                        token=tok,
                        direct_url=raw_url,
                    )
                ]
                self._maybe_append_short_video_gif_variant(
                    vid_variants,
                    idx=idx,
                    title=title,
                    mp4_url=raw_url,
                    duration=dur,
                    width=w,
                    height=h,
                    headers=headers,
                    cookie=cookie,
                )
                media_items.append(
                    MediaItem(
                        id=f"x_vx_vid_{tweet_id}_{idx}",
                        type=MediaType.VIDEO,
                        title=f"视频 {idx + 1}",
                        index=idx,
                        width=w,
                        height=h,
                        duration=dur,
                        thumbnail_token=thumb_tok,
                        preview_token=tok,
                        watermark_free=True,
                        variants=vid_variants,
                    )
                )

        if not media_items:
            raise ExtractionError("该推文未包含媒体资源")

        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=str(data.get("tweetURL") or target.resolved_url),
            content_id=tweet_id or None,
            title=title,
            description=text or None,
            author=AuthorInfo(
                name=author_name,
                handle=f"@{handle}" if handle else None,
                avatar_token=avatar_token,
                url=f"https://x.com/{handle}" if handle else None,
            ),
            published_at=data.get("date"),
            cover_token=cover_token,
            media_items=media_items,
            extractor_used="vxtwitter-api",
            stats={
                "likes": data.get("likes"),
                "comments": data.get("replies"),
                "shares": data.get("retweets"),
            },
        )

    def parse_syndication_tweet(
        self,
        data: dict[str, Any],
        *,
        target: ParsedTarget,
        cookie: str | None = None,
    ) -> ExtractResult:
        tweet_id = str(data.get("id_str") or target.content_id or "")
        user = data.get("user") or {}
        author_name = user.get("name") or user.get("screen_name") or "X User"
        handle = user.get("screen_name")
        text = str(data.get("text") or "").strip()
        title = (text.splitlines()[0][:80] if text else f"{author_name} 的推文").strip()
        headers = self.build_download_headers(referer="https://x.com/", cookie=cookie)
        warnings: list[str] = []
        media_details = list(data.get("mediaDetails") or [])
        if not media_details and isinstance(data.get("quoted_tweet"), dict):
            media_details = list(data["quoted_tweet"].get("mediaDetails") or [])
            if media_details:
                warnings.append("主推文未附带媒体，已自动提取其引用推文中的原始媒体。")

        # Fallback to top-level `photos` / `video` fields returned by Twitter Syndication when `mediaDetails` is empty
        if not media_details:
            for p in data.get("photos") or []:
                if isinstance(p, dict) and p.get("url"):
                    media_details.append(
                        {
                            "type": "photo",
                            "media_url_https": p["url"],
                            "original_info": {"width": p.get("width"), "height": p.get("height")},
                        }
                    )
            top_vid = data.get("video")
            if isinstance(top_vid, dict) and top_vid.get("variants"):
                is_top_gif = str(top_vid.get("contentType") or "").lower() == "gif"
                mapped_vars = [
                    {
                        "url": v.get("src") or v.get("url"),
                        "content_type": v.get("type") or v.get("content_type") or "",
                        "bitrate": v.get("bitrate") or 0,
                    }
                    for v in (top_vid.get("variants") or [])
                    if isinstance(v, dict)
                ]
                media_details.append(
                    {
                        "type": "animated_gif" if is_top_gif else "video",
                        "media_url_https": top_vid.get("poster"),
                        "video_info": {
                            "duration_millis": top_vid.get("durationMs") or 0,
                            "variants": mapped_vars,
                        },
                    }
                )

        media_items: list[MediaItem] = []
        cover_token: str | None = None
        for idx, item in enumerate(media_details):
            mtype = str(item.get("type") or "").lower()
            orig_info = item.get("original_info") or {}
            orig_w, orig_h = orig_info.get("width"), orig_info.get("height")

            if mtype == "photo":
                raw_url = str(item.get("media_url_https") or "")
                if not raw_url:
                    continue
                orig_url, ext = upgrade_twimg_to_orig(raw_url)
                tok = self.register_token(url=orig_url, title=title, ext=ext, suffix=f"img{idx + 1}", headers=headers, backup_urls=[raw_url])
                cover_token = cover_token or tok
                dim_label = f" ({orig_w}×{orig_h})" if orig_w and orig_h else ""
                media_items.append(
                    MediaItem(
                        id=f"x_syn_img_{tweet_id}_{idx}",
                        type=MediaType.IMAGE,
                        title=f"图片 {idx + 1}",
                        index=idx,
                        width=orig_w,
                        height=orig_h,
                        thumbnail_token=tok,
                        preview_token=tok,
                        watermark_free=True,
                        variants=[
                            MediaVariant(
                                label=f"原始无损画质 · {ext.upper()}{dim_label}",
                                quality="原图 (orig)",
                                ext=ext,
                                width=orig_w,
                                height=orig_h,
                                watermark_free=True,
                                is_default=True,
                                token=tok,
                                direct_url=orig_url,
                            )
                        ],
                    )
                )
            elif mtype in ("video", "animated_gif", "gif"):
                vinfo = item.get("video_info") or {}
                variants = [
                    v for v in (vinfo.get("variants") or [])
                    if v.get("url") and ("mp4" in str(v.get("content_type") or "").lower() or ".mp4" in str(v.get("url")))
                ]
                variants.sort(key=lambda v: int(v.get("bitrate") or 0), reverse=True)
                thumb_tok = self.register_preview_asset(item.get("media_url_https"), title=f"x_thumb_{idx + 1}", ext="jpg", headers=headers)
                cover_token = cover_token or thumb_tok
                dur = float(vinfo.get("duration_millis") or 0) / 1000.0 or None
                candidate_urls = [str(v["url"]) for v in variants if v.get("url")]

                if _is_twitter_gif(mtype, candidate_urls) and candidate_urls:
                    media_items.append(
                        self._build_gif_item(
                            item_id=f"x_syn_gif_{tweet_id}_{idx}",
                            idx=idx,
                            title=title,
                            mp4_url=candidate_urls[0],
                            backup_urls=candidate_urls[1:],
                            width=orig_w,
                            height=orig_h,
                            duration=dur,
                            thumbnail_token=thumb_tok,
                            headers=headers,
                            cookie=cookie,
                        )
                    )
                    continue

                built: list[MediaVariant] = []
                seen_urls: set[str] = set()
                for v_idx, v in enumerate(variants):
                    v_url = str(v["url"])
                    if v_url in seen_urls:
                        continue
                    seen_urls.add(v_url)
                    br = int(v.get("bitrate") or 0) or None
                    m_dim = re.search(r"/(\d{3,4})x(\d{3,4})/", v_url)
                    vw = int(m_dim.group(1)) if m_dim else (orig_w if v_idx == 0 else None)
                    vh = int(m_dim.group(2)) if m_dim else (orig_h if v_idx == 0 else None)
                    res_tag = format_resolution_tag(vw, vh)
                    br_tag = f" · {round(br / 1000)}kbps" if br else ""
                    tok = self.register_token(url=v_url, title=title, ext="mp4", suffix=f"vid{idx + 1}_{vh or v_idx}", headers=headers)
                    built.append(
                        MediaVariant(
                            label=f"{res_tag}{br_tag} · MP4",
                            quality=res_tag,
                            ext="mp4",
                            width=vw,
                            height=vh,
                            bitrate=br,
                            watermark_free=True,
                            is_default=(len(built) == 0),
                            token=tok,
                            direct_url=v_url,
                        )
                    )
                if built:
                    self._maybe_append_short_video_gif_variant(
                        built,
                        idx=idx,
                        title=title,
                        mp4_url=built[0].direct_url or candidate_urls[0],
                        duration=dur,
                        width=built[0].width or orig_w,
                        height=built[0].height or orig_h,
                        headers=headers,
                        cookie=cookie,
                    )
                    media_items.append(
                        MediaItem(
                            id=f"x_syn_vid_{tweet_id}_{idx}",
                            type=MediaType.VIDEO,
                            title=f"视频 {idx + 1}",
                            index=idx,
                            width=built[0].width or orig_w,
                            height=built[0].height or orig_h,
                            duration=dur,
                            thumbnail_token=thumb_tok,
                            preview_token=built[0].token,
                            watermark_free=True,
                            variants=built,
                        )
                    )

        if not media_items:
            raise ExtractionError("该推文未包含媒体资源")

        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=target.resolved_url,
            content_id=tweet_id or None,
            title=title,
            description=text or None,
            author=AuthorInfo(
                name=author_name,
                handle=f"@{handle}" if handle else None,
                avatar_token=self.register_preview_asset(user.get("profile_image_url_https"), title="x_avatar", ext="jpg", headers=headers),
                url=f"https://x.com/{handle}" if handle else None,
            ),
            published_at=data.get("created_at"),
            cover_token=cover_token,
            media_items=media_items,
            extractor_used="twitter-syndication",
            warnings=warnings,
            stats={"likes": data.get("favorite_count")},
        )

    def _parse_ytdlp_info(
        self,
        info: dict[str, Any],
        *,
        target: ParsedTarget,
        cookie: str | None = None,
        browser_cookies: str | None = None,
    ) -> ExtractResult:
        entries = info.get("entries") or [info]
        title = str(info.get("title") or "X Video").strip()
        canonical_root = str(info.get("webpage_url") or target.resolved_url)
        headers = self.build_download_headers(referer="https://x.com/", cookie=cookie)
        has_ffmpeg = bool(find_executable("ffmpeg"))
        media_items: list[MediaItem] = []
        cover_token: str | None = None

        for idx, entry in enumerate(entries):
            raw_formats = [f for f in (entry.get("formats") or []) if _is_video_format(f)]
            if not raw_formats and entry.get("url") and _is_video_format(entry):
                raw_formats = [entry]

            # Separate genuine progressive MP4s (vcodec may be None!) from HLS .m3u8 playlists
            direct_mp4 = [
                f for f in raw_formats
                if not _is_hls_format(f) and str(f.get("ext") or "mp4").lower() == "mp4"
            ]
            hls_formats = [f for f in raw_formats if _is_hls_format(f)]

            direct_mp4.sort(key=lambda f: (int(f.get("height") or 0), float(f.get("tbr") or 0)), reverse=True)
            hls_formats.sort(key=lambda f: (int(f.get("height") or 0), float(f.get("tbr") or 0)), reverse=True)

            thumb_tok = self.register_preview_asset(entry.get("thumbnail"), title=f"{title}_thumb_{idx}", ext="jpg", headers=headers)
            cover_token = cover_token or thumb_tok
            dur = float(entry.get("duration") or 0) or None

            direct_urls = [str(f["url"]) for f in direct_mp4 if f.get("url")]
            if direct_urls and _is_twitter_gif(None, direct_urls):
                top_f = direct_mp4[0]
                media_items.append(
                    self._build_gif_item(
                        item_id=f"x_ytdlp_gif_{idx}",
                        idx=idx,
                        title=title,
                        mp4_url=direct_urls[0],
                        backup_urls=direct_urls[1:],
                        width=top_f.get("width") or entry.get("width"),
                        height=top_f.get("height") or entry.get("height"),
                        duration=dur,
                        thumbnail_token=thumb_tok,
                        headers=top_f.get("http_headers") or headers,
                        cookie=cookie,
                        browser_cookies=browser_cookies,
                    )
                )
                continue

            variants: list[MediaVariant] = []
            seen_h: set[int] = set()
            preview_token: str | None = None
            entry_source_url = str(entry.get("webpage_url") or canonical_root)
            if len(entries) > 1 and "/video/" not in entry_source_url:
                entry_source_url = f"{canonical_root.rstrip('/')}/video/{idx + 1}"

            # 1) Direct progressive MP4 streams (instant preview & direct download)
            for v_idx, f in enumerate(direct_mp4):
                h = int(f.get("height") or 0)
                if h and h in seen_h:
                    continue
                if h:
                    seen_h.add(h)
                res_tag = format_resolution_tag(f.get("width"), h or None)
                tbr = float(f.get("tbr") or 0)
                br_tag = f" · {round(tbr)}kbps" if tbr else ""
                tok = self.register_token(
                    url=str(f["url"]),
                    title=title,
                    ext="mp4",
                    suffix=f"vid{idx + 1}_{h or v_idx}",
                    headers=f.get("http_headers") or headers,
                    cookie=cookie,
                    browser_cookies=browser_cookies,
                )
                if preview_token is None:
                    preview_token = tok
                variants.append(
                    MediaVariant(
                        label=f"{res_tag}{br_tag} · MP4",
                        quality=res_tag,
                        ext="mp4",
                        width=f.get("width"),
                        height=h or None,
                        bitrate=int(tbr * 1000) or None,
                        watermark_free=True,
                        is_default=(len(variants) == 0),
                        download_mode="direct",
                        token=tok,
                        direct_url=str(f["url"]),
                    )
                )

            # 2) HLS-only resolutions (e.g. X Broadcast 4K/1080p replays or higher HLS-only tiers):
            #    NEVER serve raw .m3u8 as direct .mp4 — always download & remux via yt-dlp + FFmpeg!
            max_direct_h = max(seen_h) if seen_h else 0
            if has_ffmpeg:
                for v_idx, f in enumerate(hls_formats):
                    h = int(f.get("height") or 0)
                    if h and h in seen_h:
                        continue
                    # Only include HLS tiers if no progressive MP4 exists, or HLS offers higher resolution
                    if max_direct_h and h and h <= max_direct_h:
                        continue
                    fmt_id = str(f.get("format_id") or "")
                    if not fmt_id:
                        continue
                    if h:
                        seen_h.add(h)
                    needs_audio = str(f.get("acodec") or "").lower() == "none"
                    selector = f"{fmt_id}+bestaudio/best" if needs_audio else fmt_id
                    res_tag = format_resolution_tag(f.get("width"), h or None)
                    tok = self.register_token(
                        url=str(f["url"]),
                        title=title,
                        ext="mp4",
                        suffix=f"vid{idx + 1}_{h or v_idx}",
                        download_mode="ytdlp_merge",
                        source_url=entry_source_url,
                        ytdlp_format=selector,
                        cookie=cookie,
                        browser_cookies=browser_cookies,
                    )
                    variants.append(
                        MediaVariant(
                            label=f"{res_tag} · MP4 原画合成 (HLS)",
                            quality=res_tag,
                            ext="mp4",
                            width=f.get("width"),
                            height=h or None,
                            bitrate=int((f.get("tbr") or 0) * 1000) or None,
                            watermark_free=True,
                            is_default=(len(variants) == 0),
                            download_mode="ytdlp_merge",
                            token=tok,
                        )
                    )

            # Re-sort so highest resolution is first and default
            if variants:
                variants.sort(
                    key=lambda v: (int(v.height or 0), 1 if v.download_mode == "direct" else 0, int(v.bitrate or 0)),
                    reverse=True,
                )
                for i, v in enumerate(variants):
                    v.is_default = (i == 0)

                if direct_urls:
                    self._maybe_append_short_video_gif_variant(
                        variants,
                        idx=idx,
                        title=title,
                        mp4_url=direct_urls[0],
                        duration=dur,
                        width=variants[0].width,
                        height=variants[0].height,
                        headers=direct_mp4[0].get("http_headers") or headers,
                        cookie=cookie,
                        browser_cookies=browser_cookies,
                    )
                media_items.append(
                    MediaItem(
                        id=f"x_ytdlp_{idx}",
                        type=MediaType.VIDEO,
                        title=f"视频 {idx + 1}",
                        index=idx,
                        width=variants[0].width,
                        height=variants[0].height,
                        duration=dur,
                        thumbnail_token=thumb_tok,
                        preview_token=preview_token,
                        watermark_free=True,
                        variants=variants,
                    )
                )

        if not media_items:
            raise ExtractionError("yt-dlp 未能提取到 X 视频资源")

        return ExtractResult(
            platform=self.platform,
            platform_name=self.platform_name,
            original_input=target.original_input,
            canonical_url=str(info.get("webpage_url") or target.resolved_url),
            content_id=str(info.get("id") or target.content_id or "") or None,
            title=title,
            description=info.get("description"),
            author=AuthorInfo(name=info.get("uploader"), handle=info.get("uploader_id")),
            cover_token=cover_token,
            media_items=media_items,
            extractor_used="yt-dlp",
            stats={"likes": info.get("like_count"), "views": info.get("view_count")},
        )
