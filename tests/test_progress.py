from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.config import token_store
from backend.main import app
from backend.models import ExtractResult, MediaItem, MediaType, MediaVariant, Platform
from backend.utils.ytdlp_runner import _DownloadProgressTracker, parse_ytdlp_extract_line

client = TestClient(app)


def _parse_sse_events(body: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in body.strip().split("\n\n"):
        ev_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if not line or line.startswith(":"):
                continue
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


def test_parse_ytdlp_extract_line_maps_youtube_stages_monotonically():
    lines = [
        "[debug] Command-line config: ...",
        "[youtube] Extracting URL: https://www.youtube.com/watch?v=abc12345678",
        "[youtube] abc12345678: Downloading webpage",
        "[youtube] abc12345678: Downloading tv client config",
        "[youtube] abc12345678: Downloading player 1234abcd",
        "[youtube] abc12345678: Downloading ios player API JSON",
        "[youtube] abc12345678: Downloading m3u8 information",
    ]
    pct = 20.0
    percents: list[float] = []
    for line in lines:
        ev = parse_ytdlp_extract_line(line, pct)
        if ev is not None:
            assert ev["percent"] >= pct
            pct = float(ev["percent"])
            percents.append(pct)

    assert len(percents) == 6
    assert percents[0] >= 26
    assert percents[-1] >= 84


def test_download_progress_tracker_two_streams_and_ffmpeg_merge():
    tracker = _DownloadProgressTracker(audio_only=False, expect_two_streams=True, audio_format="mp3")

    ev_fmt = tracker.feed_line("[info] abc123: Downloading 1 format(s): 313+140")
    assert ev_fmt is not None
    assert ev_fmt["stage"] == "downloading_video"

    # Video stream 50% (including yt-dlp multiline prefix like "1: PM_DL|...")
    ev_v50 = tracker.feed_line("1: PM_DL|downloading|52428800|104857600|NA|10485760|5|NA|NA")
    assert ev_v50 is not None
    assert ev_v50["stage"] == "downloading_video"
    assert 35 <= ev_v50["percent"] <= 45
    assert "50.0%" in ev_v50["message"]
    assert "10.0 MB/s" in ev_v50["detail"]
    assert "剩余 5s" in ev_v50["detail"]

    # Video stream finished -> switches to audio stream
    ev_vdone = tracker.feed_line("PM_DL|finished|104857600|104857600|NA|10485760|0|NA|NA")
    assert ev_vdone is not None
    assert ev_vdone["stage"] == "downloading_audio"
    assert ev_vdone["percent"] >= 76.0

    # Audio stream 50%
    ev_a50 = tracker.feed_line("PM_DL|downloading|1048576|2097152|NA|2097152|1|NA|NA")
    assert ev_a50 is not None
    assert ev_a50["stage"] == "downloading_audio"
    assert 80.0 <= ev_a50["percent"] <= 86.0

    # Audio finished -> ready to merge
    ev_adone = tracker.feed_line("PM_DL|finished|2097152|2097152|NA|2097152|0|NA|NA")
    assert ev_adone is not None
    assert ev_adone["stage"] == "merging"
    assert ev_adone["percent"] >= 90.0

    # FFmpeg Merger postprocessor
    ev_pp_start = tracker.feed_line("PM_PP|started|Merger")
    assert ev_pp_start is not None
    assert ev_pp_start["stage"] == "merging"
    assert ev_pp_start["percent"] >= 93.0

    ev_pp_done = tracker.feed_line("PM_PP|finished|Merger")
    assert ev_pp_done is not None
    assert ev_pp_done["percent"] >= 98.0


def test_extract_stream_sse_emits_progress_and_result(monkeypatch):
    import backend.main as main_mod

    async def fake_extract_media(raw_input, **kwargs):
        on_progress = kwargs.get("on_progress")
        if on_progress:
            await on_progress({"stage": "detect", "percent": 10, "message": "正在识别平台…", "detail": ""})
            await on_progress({"stage": "webpage", "percent": 45, "message": "正在获取 YouTube 页面…", "detail": ""})
            await on_progress({"stage": "done", "percent": 100, "message": "提取完成", "detail": ""})
        return ExtractResult(
            platform=Platform.YOUTUBE,
            platform_name="YouTube",
            original_input=raw_input,
            canonical_url="https://www.youtube.com/watch?v=abc12345678",
            content_id="abc12345678",
            title="Demo YouTube Video",
            media_items=[
                MediaItem(
                    id="yt_video_abc12345678",
                    type=MediaType.VIDEO,
                    title="Demo YouTube Video",
                    variants=[
                        MediaVariant(
                            label="4K · MP4 原画合成",
                            quality="4K",
                            ext="mp4",
                            is_default=True,
                            download_mode="ytdlp_merge",
                            token="tok_demo",
                        )
                    ],
                )
            ],
            extractor_used="yt-dlp",
        )

    monkeypatch.setattr(main_mod, "extract_media", fake_extract_media)

    resp = client.post("/api/extract-stream", json={"input": "https://www.youtube.com/watch?v=abc12345678"})
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]

    events = _parse_sse_events(resp.text)
    progress_events = [d for name, d in events if name == "progress"]
    result_events = [d for name, d in events if name == "result"]
    assert len(progress_events) == 3
    assert [p["percent"] for p in progress_events] == [10, 45, 100]
    assert len(result_events) == 1
    assert result_events[0]["title"] == "Demo YouTube Video"


def test_download_job_sse_and_file_delivery(monkeypatch):
    import backend.main as main_mod

    tok = token_store.register(
        url="https://www.youtube.com/watch?v=abc12345678",
        platform=Platform.YOUTUBE,
        filename="Demo_4K.mp4",
        ext="mp4",
        mime_type="video/mp4",
        download_mode="ytdlp_merge",
        source_url="https://www.youtube.com/watch?v=abc12345678",
        ytdlp_format="313+140",
    )

    async def fake_download_with_ytdlp(source_url, output_dir: Path, **kwargs):
        on_progress = kwargs.get("on_progress")
        if on_progress:
            on_progress({"stage": "downloading_video", "percent": 42.5, "message": "正在下载视频流 (1/2) · 50.0%", "detail": "50 MB / 100 MB"})
            on_progress({"stage": "merging", "percent": 94.0, "message": "正在使用 FFmpeg 无损合成音视频…", "detail": ""})
        out = output_dir / "media.mp4"
        out.write_bytes(b"fake-mp4-binary-payload")
        return out

    monkeypatch.setattr(main_mod, "download_with_ytdlp", fake_download_with_ytdlp)

    start_resp = client.post(f"/api/download-jobs/{tok}")
    assert start_resp.status_code == 200
    job_id = start_resp.json()["job_id"]

    ev_resp = client.get(f"/api/download-jobs/{job_id}/events")
    assert ev_resp.status_code == 200
    events = _parse_sse_events(ev_resp.text)
    done_events = [d for name, d in events if name == "done"]
    assert len(done_events) == 1
    assert done_events[0]["percent"] == 100.0
    assert done_events[0]["download_url"] == f"/api/download-jobs/{job_id}/file"

    file_resp = client.get(done_events[0]["download_url"])
    assert file_resp.status_code == 200
    assert file_resp.content == b"fake-mp4-binary-payload"
    assert "attachment" in file_resp.headers["content-disposition"]


async def test_ffmpeg_gif_converter_produces_valid_gif89a_and_progress(tmp_path: Path):
    import asyncio

    from backend.config import find_executable
    from backend.utils.gif_converter import convert_mp4_file_to_gif

    ffmpeg = find_executable("ffmpeg")
    assert ffmpeg is not None

    src_mp4 = tmp_path / "sample.mp4"
    proc = await asyncio.create_subprocess_exec(
        ffmpeg,
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=0.6:size=320x240:rate=12",
        "-pix_fmt",
        "yuv420p",
        str(src_mp4),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.communicate()
    assert proc.returncode == 0 and src_mp4.exists()

    events: list[dict] = []
    out_gif = tmp_path / "out.gif"
    result_path = await convert_mp4_file_to_gif(
        src_mp4,
        out_gif,
        max_width=240,
        max_fps=12,
        on_progress=events.append,
    )
    assert result_path == out_gif
    raw = out_gif.read_bytes()
    assert raw.startswith(b"GIF89a")
    assert len(raw) > 500
    assert len(events) >= 1


def test_download_job_ffmpeg_gif_sse_and_file(monkeypatch):
    import backend.main as main_mod

    tok = token_store.register(
        url="https://video.twimg.com/tweet_video/DEMO.mp4",
        platform=Platform.X,
        filename="Funny_gif1.gif",
        ext="gif",
        mime_type="image/gif",
        download_mode="ffmpeg_gif",
        gif_max_width=480,
        gif_fps=15,
    )

    async def fake_download_and_convert_gif(url, output_dir: Path, **kwargs):
        on_progress = kwargs.get("on_progress")
        if on_progress:
            on_progress({"stage": "downloading_gif_src", "percent": 30.0, "message": "正在拉取原始动图流…", "detail": ""})
            on_progress({"stage": "converting_gif", "percent": 80.0, "message": "正在编码高清 GIF 动图…", "detail": ""})
        out = output_dir / "animation.gif"
        out.write_bytes(b"GIF89a\x01\x00\x01\x00\x00\x00\x00;")
        return out

    monkeypatch.setattr(main_mod, "download_and_convert_gif", fake_download_and_convert_gif)

    start_resp = client.post(f"/api/download-jobs/{tok}")
    assert start_resp.status_code == 200
    job_id = start_resp.json()["job_id"]

    ev_resp = client.get(f"/api/download-jobs/{job_id}/events")
    assert ev_resp.status_code == 200
    events = _parse_sse_events(ev_resp.text)
    done_events = [d for name, d in events if name == "done"]
    assert len(done_events) == 1
    assert done_events[0]["filename"].endswith(".gif")

    file_resp = client.get(done_events[0]["download_url"])
    assert file_resp.status_code == 200
    assert file_resp.headers["content-type"].startswith("image/gif")
    assert file_resp.content.startswith(b"GIF89a")
