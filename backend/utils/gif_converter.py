from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from backend.config import find_executable
from backend.utils.http_client import UnsafeURLError, validate_external_url
from backend.utils.ytdlp_runner import (
    ProgressCallback,
    _emit_progress,
    _format_bytes_human,
    _iter_stream_lines,
)


class GifConvertError(RuntimeError):
    """Raised when downloading or converting a source MP4 to GIF fails."""


def _parse_rate(raw: str | None) -> float | None:
    if not raw or raw in ("0/0", "N/A"):
        return None
    try:
        if "/" in raw:
            num, den = raw.split("/", 1)
            d = float(den)
            if d <= 0:
                return None
            return float(num) / d
        return float(raw)
    except ValueError:
        return None


async def _probe_video_meta(input_path: Path) -> tuple[float | None, float | None]:
    """Return (duration_seconds, fps) via ffprobe if available."""
    ffprobe = find_executable("ffprobe")
    if not ffprobe:
        return None, None
    try:
        proc = await asyncio.create_subprocess_exec(
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=avg_frame_rate,r_frame_rate:format=duration",
            "-of",
            "json",
            str(input_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8.0)
        if proc.returncode != 0:
            return None, None
        data = json.loads(stdout.decode("utf-8", errors="replace"))
        dur_raw = (data.get("format") or {}).get("duration")
        duration = float(dur_raw) if dur_raw not in (None, "N/A", "") else None
        streams = data.get("streams") or []
        fps: float | None = None
        if streams:
            st = streams[0]
            fps = _parse_rate(st.get("avg_frame_rate")) or _parse_rate(st.get("r_frame_rate"))
            if fps is not None and (fps <= 0 or fps > 120):
                fps = None
        return duration, fps
    except Exception:
        return None, None


async def convert_mp4_file_to_gif(
    input_path: Path,
    output_path: Path,
    *,
    max_width: int | None = None,
    max_fps: int = 20,
    timeout: float = 120.0,
    on_progress: ProgressCallback | None = None,
    progress_base: float = 42.0,
    progress_span: float = 54.0,
) -> Path:
    """Convert a local MP4 file into a high-quality looping GIF using FFmpeg palettegen/paletteuse."""
    ffmpeg = find_executable("ffmpeg")
    if not ffmpeg:
        raise GifConvertError("未检测到 FFmpeg，无法将 X 动图转换为 .gif 文件")

    duration, src_fps = await _probe_video_meta(input_path)
    target_fps = float(max_fps)
    if src_fps is not None:
        target_fps = max(5.0, min(src_fps, float(max_fps)))
    fps_str = f"{target_fps:.2f}".rstrip("0").rstrip(".")

    filters = [f"fps={fps_str}"]
    if max_width and max_width > 0:
        filters.append(f"scale='min({int(max_width)},iw)':-1:flags=lanczos")
    vf_chain = (
        ",".join(filters)
        + ",split[s0][s1];[s0]palettegen=stats_mode=diff[p];[s1][p]paletteuse=dither=bayer:bayer_scale=3:diff_mode=rectangle"
    )

    await _emit_progress(
        on_progress,
        {
            "stage": "converting_gif",
            "percent": round(progress_base, 1),
            "message": "正在使用 FFmpeg 生成高清调色板并编码 GIF…",
            "detail": f"{'原尺寸' if not max_width else f'≤{max_width}px'} · {fps_str}fps",
        },
    )

    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(input_path),
        "-vf",
        vf_chain,
        "-loop",
        "0",
        "-progress",
        "pipe:1",
        "-nostats",
        str(output_path),
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stdout is not None and proc.stderr is not None

    stderr_lines: list[str] = []
    last_pct = progress_base

    async def _consume_stdout() -> None:
        nonlocal last_pct
        assert proc.stdout is not None
        async for line in _iter_stream_lines(proc.stdout):
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                raw_val = line.split("=", 1)[1].strip()
                if raw_val.lstrip("-").isdigit():
                    out_sec = max(0.0, int(raw_val) / 1_000_000.0)
                    if duration and duration > 0:
                        ratio = min(1.0, out_sec / duration)
                        pct = progress_base + ratio * progress_span
                        if pct >= last_pct + 1.0:
                            last_pct = pct
                            await _emit_progress(
                                on_progress,
                                {
                                    "stage": "converting_gif",
                                    "percent": round(min(pct, 97.0), 1),
                                    "message": f"正在编码高清 GIF 动图 · {ratio * 100:.0f}%",
                                    "detail": f"{out_sec:.1f}s / {duration:.1f}s · {'原尺寸' if not max_width else f'≤{max_width}px'}",
                                },
                            )
            elif line == "progress=end":
                await _emit_progress(
                    on_progress,
                    {
                        "stage": "finalizing",
                        "percent": 98.0,
                        "message": "GIF 动图转换完成，正在准备保存文件…",
                        "detail": "",
                    },
                )

    async def _consume_stderr() -> None:
        assert proc.stderr is not None
        async for line in _iter_stream_lines(proc.stderr):
            stderr_lines.append(line)

    async def _run() -> None:
        await asyncio.gather(_consume_stdout(), _consume_stderr())
        await proc.wait()

    try:
        await asyncio.wait_for(_run(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise GifConvertError("FFmpeg GIF 转换超时")
    except asyncio.CancelledError:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise

    if proc.returncode != 0 or not output_path.exists() or output_path.stat().st_size == 0:
        err_tail = stderr_lines[-1] if stderr_lines else f"ffmpeg exit code {proc.returncode}"
        raise GifConvertError(f"FFmpeg 转换 GIF 失败：{err_tail}")

    return output_path


async def download_and_convert_gif(
    url: str,
    output_dir: Path,
    *,
    backup_urls: list[str] | None = None,
    headers: dict[str, str] | None = None,
    max_width: int | None = None,
    max_fps: int = 20,
    on_progress: ProgressCallback | None = None,
) -> Path:
    """Download an upstream MP4 loop (e.g. X tweet_video) and convert it locally to a looping .gif."""
    output_dir.mkdir(parents=True, exist_ok=True)
    src_mp4 = output_dir / "source.mp4"
    out_gif = output_dir / "animation.gif"

    await _emit_progress(
        on_progress,
        {
            "stage": "downloading_gif_src",
            "percent": 5.0,
            "message": "正在拉取 X 原始动图视频流…",
            "detail": "准备进行高清 GIF 转换",
        },
    )

    candidates = [url, *(backup_urls or [])]
    last_err = "无法拉取原始动图流"
    downloaded_ok = False

    for cand in candidates:
        try:
            validate_external_url(cand)
        except UnsafeURLError as exc:
            last_err = str(exc)
            continue

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0),
                follow_redirects=True,
            ) as client:
                async with client.stream("GET", cand, headers=dict(headers or {})) as resp:
                    validate_external_url(str(resp.url))
                    ctype = resp.headers.get("content-type", "").lower()
                    if resp.status_code not in (200, 206) or "text/html" in ctype:
                        last_err = f"上游返回 HTTP {resp.status_code}"
                        continue

                    total_str = resp.headers.get("content-length", "")
                    total_bytes = int(total_str) if total_str.isdigit() else None
                    downloaded = 0
                    last_reported = 0

                    with src_mp4.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            fh.write(chunk)
                            downloaded += len(chunk)
                            if total_bytes and total_bytes > 0:
                                ratio = min(1.0, downloaded / total_bytes)
                                pct = 5.0 + ratio * 35.0
                                if downloaded - last_reported >= 65536 or ratio >= 1.0:
                                    last_reported = downloaded
                                    await _emit_progress(
                                        on_progress,
                                        {
                                            "stage": "downloading_gif_src",
                                            "percent": round(pct, 1),
                                            "message": f"正在拉取原始动图流 · {ratio * 100:.0f}%",
                                            "detail": f"{_format_bytes_human(downloaded)} / {_format_bytes_human(total_bytes)}",
                                            "downloaded_bytes": downloaded,
                                            "total_bytes": total_bytes,
                                        },
                                    )
                    downloaded_ok = True
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_err = str(exc)

    if not downloaded_ok or not src_mp4.exists() or src_mp4.stat().st_size == 0:
        raise GifConvertError(f"拉取原始动图流失败：{last_err}")

    return await convert_mp4_file_to_gif(
        src_mp4,
        out_gif,
        max_width=max_width,
        max_fps=max_fps,
        on_progress=on_progress,
        progress_base=42.0,
        progress_span=54.0,
    )
