from __future__ import annotations

import pytest

from backend.models import Platform
from backend.utils.http_client import UnsafeURLError, normalize_cookie_header, validate_external_url
from backend.utils.url_parser import (
    detect_platform,
    extract_content_id,
    extract_urls_from_text,
    is_short_link,
)


def test_extract_urls_from_douyin_share_text():
    raw = "6.12 复制打开抖音，看看【摄影师的作品】太美了！ https://v.douyin.com/iRNBho6u/ W@m.qE 03/22"
    urls = extract_urls_from_text(raw)
    assert urls == ["https://v.douyin.com/iRNBho6u/"]
    assert detect_platform(urls[0]) == Platform.DOUYIN
    assert is_short_link(urls[0]) is True


def test_extract_urls_from_xiaohongshu_share_text():
    raw = "72 某博主发布了一篇小红书笔记，快来看吧！ 😆 http://xhslink.com/a/abc123XYZ，复制本条信息，打开【小红书】App"
    urls = extract_urls_from_text(raw)
    assert urls == ["http://xhslink.com/a/abc123XYZ"]
    assert detect_platform(urls[0]) == Platform.XIAOHONGSHU
    assert is_short_link(urls[0]) is True


def test_detect_all_five_platforms_and_ids():
    cases = [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=12s", Platform.YOUTUBE, "dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ", Platform.YOUTUBE, "dQw4w9WgXcQ"),
        ("https://www.youtube.com/shorts/abcdefghijk", Platform.YOUTUBE, "abcdefghijk"),
        ("https://x.com/NASA/status/1841234567890123456?s=20", Platform.X, "1841234567890123456"),
        ("https://twitter.com/jack/status/20", Platform.X, "20"),
        ("https://www.tiktok.com/@scout2015/video/6718335390845095173", Platform.TIKTOK, "6718335390845095173"),
        ("https://www.tiktok.com/@creator/photo/7390000000000000001", Platform.TIKTOK, "7390000000000000001"),
        ("https://www.douyin.com/video/7345678901234567890", Platform.DOUYIN, "7345678901234567890"),
        ("https://www.douyin.com/discover?modal_id=7345678901234567891", Platform.DOUYIN, "7345678901234567891"),
        (
            "https://www.xiaohongshu.com/explore/65a1b2c30000000012034567?xsec_token=AB123&xsec_source=pc_feed",
            Platform.XIAOHONGSHU,
            "65a1b2c30000000012034567",
        ),
    ]
    for url, expected_platform, expected_id in cases:
        assert detect_platform(url) == expected_platform
        assert extract_content_id(expected_platform, url) == expected_id


def test_ssrf_url_validation_blocks_private_and_non_http():
    for bad in (
        "http://127.0.0.1:8000/secret",
        "http://localhost/admin",
        "http://192.168.1.1/status",
        "http://10.0.0.1/meta",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "ftp://example.com/a.mp4",
    ):
        with pytest.raises(UnsafeURLError):
            validate_external_url(bad)

    assert validate_external_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ").startswith("https://")


def test_normalize_cookie_header_strips_attributes_and_quotes():
    raw = 'ttwid=abc123; Domain=.tiktok.com; Path=/; Secure; Expires=1829299157; tt_chain_token="CmRj03=="; HttpOnly'
    assert normalize_cookie_header(raw) == "ttwid=abc123; tt_chain_token=CmRj03=="


def test_generate_random_filename_is_fixed_length_date_plus_random():
    import re

    from backend.utils.media_probe import generate_random_filename

    names = {generate_random_filename("mp4") for _ in range(20)}
    assert len(names) == 20
    for name in names:
        assert re.fullmatch(r"\d{8}_[a-z0-9]{8}\.mp4", name) is not None
        assert len(name.rsplit(".", 1)[0]) == 17

    jpg_name = generate_random_filename("jpeg")
    assert re.fullmatch(r"\d{8}_[a-z0-9]{8}\.jpg", jpg_name) is not None
