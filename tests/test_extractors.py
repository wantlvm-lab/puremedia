from __future__ import annotations

import pytest

from backend.config import token_store
from backend.extractors.douyin import DouyinExtractor, strip_douyin_watermark
from backend.extractors.tiktok import TikTokExtractor
from backend.extractors.twitter import XTwitterExtractor, upgrade_twimg_to_orig
from backend.extractors.xiaohongshu import (
    XiaohongshuExtractor,
    build_xhs_clean_image_candidates,
    parse_xhs_initial_state,
)
from backend.extractors.youtube import YouTubeExtractor
from backend.models import MediaType, Platform
from backend.utils.url_parser import ParsedTarget


def test_youtube_extractor_builds_merged_4k_audio_and_cover():
    ext = YouTubeExtractor()
    target = ParsedTarget(
        original_input="https://youtu.be/abc12345678",
        extracted_url="https://youtu.be/abc12345678",
        resolved_url="https://www.youtube.com/watch?v=abc12345678",
        platform=Platform.YOUTUBE,
        content_id="abc12345678",
    )
    info = {
        "id": "abc12345678",
        "title": "Sample 4K Showcase",
        "uploader": "Demo Channel",
        "upload_date": "20260501",
        "duration": 125,
        "webpage_url": "https://www.youtube.com/watch?v=abc12345678",
        "thumbnails": [
            {"url": "https://i.ytimg.com/vi/abc12345678/hqdefault.jpg", "width": 480, "height": 360},
            {"url": "https://i.ytimg.com/vi/abc12345678/maxresdefault.jpg", "width": 1280, "height": 720},
        ],
        "formats": [
            {
                "format_id": "313",
                "ext": "webm",
                "width": 3840,
                "height": 2160,
                "fps": 60,
                "vcodec": "vp9",
                "acodec": "none",
                "filesize": 120_000_000,
                "url": "https://example.googlevideo.com/4k",
            },
            {
                "format_id": "137",
                "ext": "mp4",
                "width": 1920,
                "height": 1080,
                "fps": 30,
                "vcodec": "avc1.640028",
                "acodec": "none",
                "filesize": 40_000_000,
                "url": "https://example.googlevideo.com/1080",
            },
            {
                "format_id": "18",
                "ext": "mp4",
                "width": 640,
                "height": 360,
                "fps": 30,
                "vcodec": "avc1.42001E",
                "acodec": "mp4a.40.2",
                "filesize": 8_000_000,
                "url": "https://example.googlevideo.com/360",
            },
            {
                "format_id": "140",
                "ext": "m4a",
                "vcodec": "none",
                "acodec": "mp4a.40.2",
                "abr": 128,
                "filesize": 2_000_000,
                "url": "https://example.googlevideo.com/audio",
            },
        ],
    }

    res = ext.build_result_from_info(info, target=target)
    assert res.platform == Platform.YOUTUBE
    assert res.published_at == "2026-05-01"
    types = [m.type for m in res.media_items]
    assert MediaType.VIDEO in types
    assert MediaType.AUDIO in types
    assert MediaType.IMAGE in types

    video_item = next(m for m in res.media_items if m.type == MediaType.VIDEO)
    assert video_item.variants[0].height == 2160
    assert video_item.variants[0].is_default is True
    rec = token_store.get(video_item.variants[0].token)
    assert rec is not None
    import re
    assert re.fullmatch(r"\d{8}_[a-z0-9]{8}\.mp4", rec.filename) is not None
    assert "Sample" not in rec.filename


def test_x_twimg_orig_upgrade_and_multi_media_parsing():
    orig_url, ext = upgrade_twimg_to_orig("https://pbs.twimg.com/media/GW12345.jpg:small")
    assert orig_url == "https://pbs.twimg.com/media/GW12345?format=jpg&name=orig"
    assert ext == "jpg"

    orig_png, ext_png = upgrade_twimg_to_orig("https://pbs.twimg.com/media/GW99999?format=png&name=medium")
    assert orig_png == "https://pbs.twimg.com/media/GW99999?format=png&name=orig"
    assert ext_png == "png"

    extractor = XTwitterExtractor()
    target = ParsedTarget(
        original_input="https://x.com/nasa/status/123456",
        extracted_url="https://x.com/nasa/status/123456",
        resolved_url="https://x.com/nasa/status/123456",
        platform=Platform.X,
        content_id="123456",
    )
    tweet_fixture = {
        "id": "123456",
        "url": "https://x.com/nasa/status/123456",
        "text": "Deep space capture",
        "author": {"name": "NASA", "screen_name": "nasa"},
        "media": {
            "all": [
                {"type": "photo", "url": "https://pbs.twimg.com/media/ABC123.jpg", "width": 4096, "height": 2304},
                {
                    "type": "video",
                    "width": 1920,
                    "height": 1080,
                    "duration": 14.2,
                    "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/1/img/a.jpg",
                    "variants": [
                        {"content_type": "video/mp4", "bitrate": 832000, "url": "https://video.twimg.com/vid/640x360/low.mp4"},
                        {"content_type": "video/mp4", "bitrate": 2176000, "url": "https://video.twimg.com/vid/1280x720/hd.mp4"},
                    ],
                },
            ]
        },
    }
    res = extractor.parse_fxtwitter_tweet(tweet_fixture, target=target)
    assert len(res.media_items) == 2
    assert res.media_items[0].type == MediaType.IMAGE
    assert "name=orig" in (res.media_items[0].variants[0].direct_url or "")
    assert res.media_items[1].type == MediaType.VIDEO
    assert res.media_items[1].variants[0].bitrate == 2176000


def test_x_syndication_distinguishes_gif_and_video_in_mixed_tweet():
    extractor = XTwitterExtractor()
    target = ParsedTarget(
        original_input="https://x.com/demo/status/777888",
        extracted_url="https://x.com/demo/status/777888",
        resolved_url="https://x.com/demo/status/777888",
        platform=Platform.X,
        content_id="777888",
    )
    syndication_fixture = {
        "id_str": "777888",
        "text": "Mixed GIF, video and photo post",
        "user": {"name": "Demo", "screen_name": "demo"},
        "mediaDetails": [
            {
                "type": "animated_gif",
                "media_url_https": "https://pbs.twimg.com/tweet_video_thumb/GIF123.jpg",
                "original_info": {"width": 640, "height": 360},
                "video_info": {
                    "variants": [
                        {
                            "bitrate": 0,
                            "content_type": "video/mp4",
                            "url": "https://video.twimg.com/tweet_video/GIF123.mp4",
                        }
                    ]
                },
            },
            {
                "type": "video",
                "media_url_https": "https://pbs.twimg.com/ext_tw_video_thumb/1/img/vid.jpg",
                "original_info": {"width": 1280, "height": 720},
                "video_info": {
                    "duration_millis": 12000,
                    "variants": [
                        {
                            "bitrate": 832000,
                            "content_type": "video/mp4",
                            "url": "https://video.twimg.com/ext_tw_video/1/pu/vid/640x360/low.mp4",
                        },
                        {
                            "bitrate": 2176000,
                            "content_type": "video/mp4",
                            "url": "https://video.twimg.com/ext_tw_video/1/pu/vid/1280x720/hd.mp4",
                        },
                    ],
                },
            },
            {
                "type": "photo",
                "media_url_https": "https://pbs.twimg.com/media/PIC999.jpg",
                "original_info": {"width": 2048, "height": 1365},
            },
        ],
    }

    res = extractor.parse_syndication_tweet(syndication_fixture, target=target)
    assert [m.type for m in res.media_items] == [MediaType.GIF, MediaType.VIDEO, MediaType.IMAGE]

    gif_item = res.media_items[0]
    assert gif_item.title == "GIF 动图 1"
    assert gif_item.width == 640 and gif_item.height == 360
    assert gif_item.variants[0].ext == "gif"
    assert gif_item.variants[0].download_mode == "ffmpeg_gif"
    assert gif_item.variants[0].is_default is True
    assert any(v.ext == "gif" and v.quality == "480p GIF" for v in gif_item.variants)
    assert any(v.ext == "mp4" and v.download_mode == "direct" for v in gif_item.variants)
    # Preview token should remain direct MP4 so HTML5 <video loop> plays immediately
    prev_rec = token_store.get(gif_item.preview_token or "")
    assert prev_rec is not None and prev_rec.download_mode == "direct" and prev_rec.ext == "mp4"

    vid_item = res.media_items[1]
    assert vid_item.title == "视频 2"
    assert vid_item.variants[0].ext == "mp4" and vid_item.variants[0].is_default is True
    # Short video (12s <= 20s) also offers an optional GIF conversion variant
    assert any(v.ext == "gif" and v.download_mode == "ffmpeg_gif" and not v.is_default for v in vid_item.variants)


def test_x_ytdlp_detects_tweet_video_url_as_gif():
    extractor = XTwitterExtractor()
    target = ParsedTarget(
        original_input="https://x.com/demo/status/555",
        extracted_url="https://x.com/demo/status/555",
        resolved_url="https://x.com/demo/status/555",
        platform=Platform.X,
        content_id="555",
    )
    ytdlp_info = {
        "id": "555",
        "title": "Funny reaction",
        "uploader": "Demo",
        "formats": [
            {
                "ext": "mp4",
                "vcodec": "h264",
                "width": 480,
                "height": 270,
                "url": "https://video.twimg.com/tweet_video/REACT42.mp4",
            }
        ],
    }
    res = extractor._parse_ytdlp_info(ytdlp_info, target=target)
    assert len(res.media_items) == 1
    assert res.media_items[0].type == MediaType.GIF
    assert res.media_items[0].variants[0].ext == "gif"
    assert res.media_items[0].variants[0].download_mode == "ffmpeg_gif"


def test_x_ytdlp_prefers_progressive_mp4_with_none_vcodec_over_m3u8():
    extractor = XTwitterExtractor()
    target = ParsedTarget(
        original_input="https://x.com/oshtru/status/1577855540407197696",
        extracted_url="https://x.com/oshtru/status/1577855540407197696",
        resolved_url="https://x.com/oshtru/status/1577855540407197696",
        platform=Platform.X,
        content_id="1577855540407197696",
    )
    info = {
        "id": "1577855540407197696",
        "title": "X progressive + HLS video",
        "webpage_url": "https://x.com/oshtru/status/1577855540407197696",
        "duration": 15.0,
        "formats": [
            {
                "format_id": "hls-audio-128000-Audio",
                "ext": "mp4",
                "protocol": "m3u8_native",
                "vcodec": "none",
                "acodec": None,
                "url": "https://video.twimg.com/ext_tw_video/1/pu/pl/mp4a/128000/a.m3u8",
            },
            {
                "format_id": "http-950",
                "ext": "mp4",
                "protocol": "https",
                "vcodec": None,
                "acodec": None,
                "width": 480,
                "height": 600,
                "tbr": 950,
                "url": "https://video.twimg.com/ext_tw_video/1/pu/vid/480x600/mid.mp4",
            },
            {
                "format_id": "http-2176",
                "ext": "mp4",
                "protocol": "https",
                "vcodec": None,
                "acodec": None,
                "width": 720,
                "height": 900,
                "tbr": 2176,
                "url": "https://video.twimg.com/ext_tw_video/1/pu/vid/720x900/hd.mp4",
            },
            {
                "format_id": "hls-473",
                "ext": "mp4",
                "protocol": "m3u8_native",
                "vcodec": "avc1.640028",
                "acodec": "none",
                "width": 720,
                "height": 900,
                "tbr": 473.664,
                "url": "https://video.twimg.com/ext_tw_video/1/pu/pl/720x900/hd.m3u8",
            },
        ],
    }

    res = extractor._parse_ytdlp_info(info, target=target)
    assert len(res.media_items) == 1
    vid = res.media_items[0]
    assert vid.type == MediaType.VIDEO
    mp4_vars = [v for v in vid.variants if v.ext == "mp4"]
    assert len(mp4_vars) == 2
    assert mp4_vars[0].is_default is True
    assert mp4_vars[0].download_mode == "direct"
    assert mp4_vars[0].direct_url.endswith("/hd.mp4")
    assert all(".m3u8" not in (v.direct_url or "") for v in mp4_vars)
    prev_rec = token_store.get(vid.preview_token or "")
    assert prev_rec is not None and prev_rec.url.endswith("/hd.mp4")


def test_x_ytdlp_routes_hls_only_broadcast_to_ytdlp_merge():
    extractor = XTwitterExtractor()
    target = ParsedTarget(
        original_input="https://x.com/SpaceX/status/2077785645645209727",
        extracted_url="https://x.com/SpaceX/status/2077785645645209727",
        resolved_url="https://x.com/SpaceX/status/2077785645645209727",
        platform=Platform.X,
        content_id="2077785645645209727",
    )
    info = {
        "id": "2077785645645209727",
        "title": "SpaceX Broadcast",
        "webpage_url": "https://x.com/SpaceX/status/2077785645645209727",
        "formats": [
            {
                "format_id": "replay-5500",
                "ext": "mp4",
                "protocol": "m3u8_native",
                "vcodec": "avc1.640028",
                "acodec": "mp4a.40.2",
                "width": 1920,
                "height": 1080,
                "tbr": 5500.0,
                "url": "https://prod-fastly-a.video.pscp.tv/a/hls/1080.m3u8",
            },
            {
                "format_id": "replay-16000",
                "ext": "mp4",
                "protocol": "m3u8_native",
                "vcodec": "avc1.640033",
                "acodec": "mp4a.40.2",
                "width": 3840,
                "height": 2160,
                "tbr": 16000.0,
                "url": "https://prod-fastly-a.video.pscp.tv/a/hls/2160.m3u8",
            },
        ],
    }

    res = extractor._parse_ytdlp_info(info, target=target)
    assert len(res.media_items) == 1
    vid = res.media_items[0]
    assert vid.preview_token is None  # Never hand .m3u8 to HTML5 direct video preview
    assert len(vid.variants) == 2
    assert vid.variants[0].height == 2160
    assert vid.variants[0].download_mode == "ytdlp_merge"
    rec = token_store.get(vid.variants[0].token)
    assert rec is not None and rec.download_mode == "ytdlp_merge" and rec.ytdlp_format == "replay-16000"


def test_x_graphql_parses_mixed_photo_gif_video_and_filters_m3u8():
    extractor = XTwitterExtractor()
    target = ParsedTarget(
        original_input="https://x.com/oshtru/status/1577855540407197696",
        extracted_url="https://x.com/oshtru/status/1577855540407197696",
        resolved_url="https://x.com/oshtru/status/1577855540407197696",
        platform=Platform.X,
        content_id="1577855540407197696",
    )
    tweet_node = {
        "rest_id": "1577855540407197696",
        "core": {
            "user_results": {
                "result": {
                    "legacy": {
                        "name": "Oshtru",
                        "screen_name": "oshtru",
                        "profile_image_url_https": "https://pbs.twimg.com/profile_images/1/a.jpg",
                    }
                }
            }
        },
        "legacy": {
            "id_str": "1577855540407197696",
            "full_text": "Photo + GIF + Video in one tweet",
            "favorite_count": 42,
            "extended_entities": {
                "media": [
                    {
                        "type": "photo",
                        "media_url_https": "https://pbs.twimg.com/media/IMG1.jpg",
                        "original_info": {"width": 1536, "height": 1920},
                    },
                    {
                        "type": "animated_gif",
                        "media_url_https": "https://pbs.twimg.com/tweet_video_thumb/G1.jpg",
                        "original_info": {"width": 480, "height": 270},
                        "video_info": {
                            "variants": [
                                {"bitrate": 0, "content_type": "video/mp4", "url": "https://video.twimg.com/tweet_video/G1.mp4"}
                            ]
                        },
                    },
                    {
                        "type": "video",
                        "media_url_https": "https://pbs.twimg.com/ext_tw_video_thumb/1/v.jpg",
                        "original_info": {"width": 720, "height": 900},
                        "video_info": {
                            "duration_millis": 14000,
                            "variants": [
                                {"content_type": "application/x-mpegURL", "url": "https://video.twimg.com/ext_tw_video/1/pl/a.m3u8"},
                                {"bitrate": 632000, "content_type": "video/mp4", "url": "https://video.twimg.com/ext_tw_video/1/vid/320x400/low.mp4"},
                                {"bitrate": 2176000, "content_type": "video/mp4", "url": "https://video.twimg.com/ext_tw_video/1/vid/720x900/hd.mp4"},
                            ],
                        },
                    },
                ]
            },
        },
    }

    res = extractor.parse_graphql_tweet(tweet_node, target=target)
    assert res.extractor_used == "x-graphql"
    assert [m.type for m in res.media_items] == [MediaType.IMAGE, MediaType.GIF, MediaType.VIDEO]
    vid = res.media_items[2]
    mp4_vars = [v for v in vid.variants if v.ext == "mp4"]
    assert len(mp4_vars) == 2
    assert mp4_vars[0].direct_url.endswith("/hd.mp4")
    assert all(".m3u8" not in (v.direct_url or "") for v in mp4_vars)


def test_douyin_watermark_stripping_and_note_live_photo():
    wm = "https://aweme.snssdk.com/aweme/v1/playwm/?video_id=v0200fg10000&ratio=720p&line=0"
    clean = strip_douyin_watermark(wm)
    assert "/play/" in clean
    assert "playwm" not in clean
    assert "ratio=1080p" in clean

    ext = DouyinExtractor()
    target = ParsedTarget(
        original_input="https://v.douyin.com/abc/",
        extracted_url="https://v.douyin.com/abc/",
        resolved_url="https://www.douyin.com/note/7345678901234567890",
        platform=Platform.DOUYIN,
        content_id="7345678901234567890",
    )
    aweme_fixture = {
        "aweme_id": "7345678901234567890",
        "desc": "海边日落实况图",
        "author": {"nickname": "旅行摄影师"},
        "images": [
            {
                "width": 1440,
                "height": 1920,
                "url_list": [
                    "https://p3-sign.douyinpic.com/pic1.heic",
                    "https://p3-sign.douyinpic.com/pic1.jpeg",
                ],
                "video": {
                    "width": 1080,
                    "height": 1440,
                    "play_addr": {
                        "url_list": ["https://aweme.snssdk.com/aweme/v1/playwm/?video_id=live1&ratio=720p"]
                    },
                },
            }
        ],
        "music": {"title": "Sunset BGM", "play_url": {"url_list": ["https://sf3-cdn.douyin.com/bgm.mp3"]}},
    }
    res = ext.parse_aweme_item(aweme_fixture, target=target)
    types = [m.type for m in res.media_items]
    assert types == [MediaType.IMAGE, MediaType.LIVE_PHOTO, MediaType.AUDIO]
    assert res.media_items[0].variants[0].direct_url.endswith(".jpeg")
    assert "playwm" not in (res.media_items[1].variants[0].direct_url or "")


def test_douyin_note_prefers_watermark_free_url_list_and_extracts_note_bgm():
    ext = DouyinExtractor()
    target = ParsedTarget(
        original_input="https://v.douyin.com/sBFMTViFVew/",
        extracted_url="https://v.douyin.com/sBFMTViFVew/",
        resolved_url="https://www.iesdouyin.com/share/note/7723191801205560421/",
        platform=Platform.DOUYIN,
        content_id="7723191801205560421",
    )
    aweme_fixture = {
        "aweme_id": "7723191801205560421",
        "desc": "图文实况测试",
        "author": {"nickname": "测试作者"},
        "music": {"title": "测试BGM", "duration": 28},
        "video": {
            "play_addr": {
                "uri": "https://sf6-cdn-tos.douyinstatic.com/obj/tos-cn-ve-2774/audio123"
            },
            "duration": 0,
        },
        "images": [
            {
                "width": 1440,
                "height": 1920,
                "url_list": [
                    "https://p26-sign.douyinpic.com/pic~tplv-dy-lqen-new:1440:1920:q80.webp",
                    "https://p26-sign.douyinpic.com/pic~tplv-dy-lqen-new:1440:1920:q80.jpeg",
                ],
                "download_url_list": [
                    "https://p26-sign.douyinpic.com/pic~tplv-dy-lqen-new-water:1440:1920:xxx:q80.jpeg",
                ],
            }
        ],
    }
    res = ext.parse_aweme_item(aweme_fixture, target=target)
    assert [m.type for m in res.media_items] == [MediaType.IMAGE, MediaType.AUDIO]
    assert "-water" not in (res.media_items[0].variants[0].direct_url or "")
    assert res.media_items[0].variants[0].direct_url.endswith(".jpeg")
    assert res.media_items[1].variants[0].ext == "m4a"
    assert "douyinstatic.com" in (res.media_items[1].variants[0].direct_url or "")


def test_tiktok_filters_watermarked_ytdlp_formats_and_parses_slideshow():
    ext = TikTokExtractor()
    target = ParsedTarget(
        original_input="https://www.tiktok.com/@a/video/123",
        extracted_url="https://www.tiktok.com/@a/video/123",
        resolved_url="https://www.tiktok.com/@a/video/123",
        platform=Platform.TIKTOK,
        content_id="123",
    )
    info = {
        "id": "123",
        "title": "Dance clip",
        "uploader": "creator",
        "formats": [
            {
                "format_id": "download_addr-0",
                "format_note": "watermarked",
                "ext": "mp4",
                "width": 1080,
                "height": 1920,
                "vcodec": "h264",
                "url": "https://v16.tiktokcdn.com/wm.mp4",
            },
            {
                "format_id": "h264_1080p",
                "format_note": "Direct video",
                "ext": "mp4",
                "width": 1080,
                "height": 1920,
                "vcodec": "h264",
                "url": "https://v16.tiktokcdn.com/clean.mp4",
            },
        ],
    }
    res = ext.parse_ytdlp_info(info, target=target)
    assert res.media_items[0].watermark_free is True
    assert len(res.media_items[0].variants) == 1
    assert "clean.mp4" in (res.media_items[0].variants[0].direct_url or "")


@pytest.mark.asyncio
async def test_xiaohongshu_initial_state_video_and_clean_images():
    html = '<script>window.__INITIAL_STATE__={"note":{"noteDetailMap":{"65a1":{"note":{"noteId":"65a1","title":"咖啡拉花教程","type":"video","desc":"超简单","user":{"nickname":"咖啡师","userId":"u1"},"video":{"consumer":{"originVideoKey":"spectrum/abc123.mp4"},"media":{"video":{"width":1080,"height":1920},"stream":{"h264":[{"masterUrl":"http://sns-video-qc.xhscdn.com/stream.mp4","width":1080,"height":1920}]}}},"imageList":[{"urlDefault":"http://sns-webpic-qc.xhscdn.com/20260101/hash/1040g00831abcdef!nd_dft_wlteh_webp_3","traceId":"1040g00831abcdef"}]}}}},"extra":undefined}</script>'
    state = parse_xhs_initial_state(html)
    assert state is not None
    assert state["extra"] is None

    note = state["note"]["noteDetailMap"]["65a1"]["note"]
    cands = build_xhs_clean_image_candidates(note["imageList"][0])
    assert any("ci.xiaohongshu.com/1040g00831abcdef" in c for c in cands)
    assert any("nd_dft_wgth_jpg_3" in c for c in cands)

    ext = XiaohongshuExtractor()
    target = ParsedTarget(
        original_input="https://www.xiaohongshu.com/explore/65a1",
        extracted_url="https://www.xiaohongshu.com/explore/65a1",
        resolved_url="https://www.xiaohongshu.com/explore/65a1",
        platform=Platform.XIAOHONGSHU,
        content_id="65a1",
    )
    res = await ext.parse_note_dict(note, target=target, probe_candidates=False)
    assert res.platform == Platform.XIAOHONGSHU
    assert res.media_items[0].type == MediaType.VIDEO
    assert "sns-video-bd.xhscdn.com/spectrum/abc123.mp4" in (res.media_items[0].variants[0].direct_url or "")


@pytest.mark.asyncio
async def test_x_extractor_blocks_third_party_by_default_and_allows_when_enabled(monkeypatch):
    import json

    import backend.extractors.twitter as twitter_mod
    from backend.extractors.base import ExtractionError
    from backend.utils.http_client import FetchResponse
    from backend.utils.ytdlp_runner import YtDlpError

    called_urls: list[str] = []

    async def fake_fetch_url(url: str, **kwargs):
        called_urls.append(url)
        if "api.fxtwitter.com" in url:
            payload = {
                "tweet": {
                    "id": "123456",
                    "url": "https://x.com/nasa/status/123456",
                    "text": "Fallback capture",
                    "author": {"name": "NASA", "screen_name": "nasa"},
                    "media": {
                        "all": [
                            {"type": "photo", "url": "https://pbs.twimg.com/media/ABC123.jpg", "width": 1920, "height": 1080}
                        ]
                    },
                }
            }
            raw = json.dumps(payload)
            return FetchResponse(status_code=200, url=url, text=raw, content=raw.encode())
        return FetchResponse(status_code=404, url=url, text="{}", content=b"{}")

    async def fake_extract_info(*args, **kwargs):
        raise YtDlpError("no video")

    async def fake_fetch_graphql_tweet(tweet_id: str, **kwargs):
        raise ExtractionError("mocked graphql unavailable")

    monkeypatch.setattr(twitter_mod, "fetch_url", fake_fetch_url)
    monkeypatch.setattr(twitter_mod, "extract_info", fake_extract_info)

    ext = XTwitterExtractor()
    monkeypatch.setattr(ext, "_fetch_graphql_tweet", fake_fetch_graphql_tweet)
    target = ParsedTarget(
        original_input="https://x.com/nasa/status/123456",
        extracted_url="https://x.com/nasa/status/123456",
        resolved_url="https://x.com/nasa/status/123456",
        platform=Platform.X,
        content_id="123456",
    )

    # Default (allow_third_party_apis=False): never calls fxtwitter or vxtwitter
    with pytest.raises(ExtractionError) as exc_info:
        await ext.extract(target)
    assert "已关闭第三方解析回退" in str(exc_info.value)
    assert all("fxtwitter" not in u and "vxtwitter" not in u for u in called_urls)
    assert any("cdn.syndication.twimg.com" in u for u in called_urls)

    # Explicitly enabled: tries official syndication first, then falls back to fxtwitter
    called_urls.clear()
    res = await ext.extract(target, allow_third_party_apis=True)
    assert res.extractor_used == "fxtwitter-api"
    assert "cdn.syndication.twimg.com" in called_urls[0]
    assert "api.fxtwitter.com" in called_urls[1]


@pytest.mark.asyncio
async def test_tiktok_extractor_blocks_tikwm_by_default_and_allows_when_enabled(monkeypatch):
    import json

    import backend.extractors.tiktok as tiktok_mod
    from backend.extractors.base import ExtractionError
    from backend.utils.http_client import FetchResponse
    from backend.utils.ytdlp_runner import YtDlpError

    called_urls: list[str] = []

    async def fake_fetch_url(url: str, **kwargs):
        called_urls.append(url)
        if "tikwm.com" in url:
            payload = {
                "code": 0,
                "data": {
                    "id": "999",
                    "title": "TikTok Fallback Clip",
                    "author": {"nickname": "Tester", "unique_id": "tester"},
                    "hdplay": "https://cdn.example.com/hd.mp4",
                    "duration": 10,
                },
            }
            raw = json.dumps(payload)
            return FetchResponse(status_code=200, url=url, text=raw, content=raw.encode())
        return FetchResponse(status_code=200, url=url, text="<html>no data</html>", content=b"<html>no data</html>")

    async def fake_extract_info(*args, **kwargs):
        raise YtDlpError("blocked")

    monkeypatch.setattr(tiktok_mod, "fetch_url", fake_fetch_url)
    monkeypatch.setattr(tiktok_mod, "extract_info", fake_extract_info)

    ext = TikTokExtractor()
    for url in (
        "https://www.tiktok.com/@a/video/999",
        "https://www.tiktok.com/@a/photo/999",
    ):
        called_urls.clear()
        target = ParsedTarget(
            original_input=url,
            extracted_url=url,
            resolved_url=url,
            platform=Platform.TIKTOK,
            content_id="999",
        )
        with pytest.raises(ExtractionError) as exc_info:
            await ext.extract(target)
        assert "已关闭第三方解析回退" in str(exc_info.value)
        assert all("tikwm.com" not in u for u in called_urls)

    # Explicitly enabled: falls back to TikWM after local methods fail
    called_urls.clear()
    target = ParsedTarget(
        original_input="https://www.tiktok.com/@a/video/999",
        extracted_url="https://www.tiktok.com/@a/video/999",
        resolved_url="https://www.tiktok.com/@a/video/999",
        platform=Platform.TIKTOK,
        content_id="999",
    )
    res = await ext.extract(target, allow_third_party_apis=True)
    assert res.extractor_used == "tikwm-api"
    assert any("tikwm.com" in u for u in called_urls)
