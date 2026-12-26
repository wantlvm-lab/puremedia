from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from backend.config import find_executable

ProgressCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


class YtDlpError(RuntimeError):
    """Raised when yt-dlp fails to extract or download media."""


def _is_netscape_cookies(cookie_str: str) -> bool:
    return "# Netscape HTTP Cookie File" in cookie_str or "\tTRUE\t" in cookie_str or "\tFALSE\t" in cookie_str


def _format_bytes_human(num: float | int | None) -> str:
    if num is None or num < 0:
        return ""
    val = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.0f} {unit}" if unit == "B" or val >= 100 else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} GB"


def _format_eta_human(seconds: float | int | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    m, s = divmod(total, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m"


def _parse_optional_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in ("na", "n/a", "none", "unknown"):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _parse_optional_int(raw: str | None) -> int | None:
    val = _parse_optional_float(raw)
    return int(round(val)) if val is not None else None


async def _emit_progress(cb: ProgressCallback | None, event: dict[str, Any]) -> None:
    if cb is None:
        return
    try:
        res = cb(event)
        if inspect.isawaitable(res):
            await res
    except Exception:
        pass


async def _iter_stream_lines(stream: asyncio.StreamReader) -> AsyncIterator[str]:
    """Read lines split by \\n or \\r without asyncio's 64KB readline limit."""
    buf = b""
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        buf += chunk
        while True:
            idx_n = buf.find(b"\n")
            idx_r = buf.find(b"\r")
            if idx_n == -1 and idx_r == -1:
                break
            if idx_n != -1 and idx_r != -1:
                idx = min(idx_n, idx_r)
            else:
                idx = idx_n if idx_n != -1 else idx_r
            line = buf[:idx].decode("utf-8", errors="replace").strip()
            buf = buf[idx + 1 :]
            if line:
                yield line
    if buf:
        tail = buf.decode("utf-8", errors="replace").strip()
        if tail:
            yield tail


async def _read_stream_all(stream: asyncio.StreamReader) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _extract_error_summary(stderr_lines: list[str], returncode: int) -> str:
    for line in reversed(stderr_lines):
        if line.startswith("ERROR:"):
            return line
    for line in reversed(stderr_lines):
        if line and not line.startswith("[debug]"):
            return line
    return stderr_lines[-1] if stderr_lines else f"yt-dlp exit code {returncode}"


def parse_ytdlp_extract_line(line: str, current_percent: float = 20.0) -> dict[str, Any] | None:
    """Map yt-dlp verbose extraction log lines to user-friendly progress updates."""
    text = line.strip()
    if not text or text.startswith("[debug]"):
        return None
    low = text.lower()

    if "extracting cookies" in low:
        return {
            "stage": "cookies",
            "percent": max(current_percent, 22),
            "message": "正在读取本机浏览器 Cookie…",
            "detail": "用于身份校验与解锁受限画质",
        }
    if "extracting url:" in low:
        return {
            "stage": "connect",
            "percent": max(current_percent, 26),
            "message": "正在连接目标平台…",
            "detail": "正在建立连接并请求页面元数据",
        }
    if "downloading webpage" in low:
        return {
            "stage": "webpage",
            "percent": max(current_percent, 38),
            "message": "正在获取视频页面信息…",
            "detail": "读取标题、作者与基础媒体配置",
        }
    if "downloading tv client config" in low or "downloading initial data" in low:
        return {
            "stage": "config",
            "percent": max(current_percent, 48),
            "message": "正在拉取播放器配置…",
            "detail": "同步客户端参数以获取最高原画流",
        }
    if "downloading player" in low or "solving" in low or "challenge" in low or "ejs" in low:
        return {
            "stage": "player",
            "percent": max(current_percent, 60),
            "message": "正在解析播放器签名参数…",
            "detail": "YouTube 防盗链校验中，通常需要数秒",
        }
    if "player api json" in low or "downloading api json" in low:
        next_pct = min(max(current_percent + 8, 56), 80)
        return {
            "stage": "formats",
            "percent": next_pct,
            "message": "正在探测多画质音视频流列表…",
            "detail": "枚举 4K / 2K / 1080p / 纯音频格式",
        }
    if "m3u8 information" in low or "mpd manifest" in low:
        return {
            "stage": "manifest",
            "percent": max(current_percent, 84),
            "message": "正在解析高清流清单 (DASH / HLS)…",
            "detail": "核对码率、编码与无损音轨信息",
        }
    if "downloading" in low and ("video" in low or "info" in low or "json" in low):
        next_pct = min(max(current_percent + 6, 45), 78)
        return {
            "stage": "metadata",
            "percent": next_pct,
            "message": "正在拉取媒体元数据…",
            "detail": "获取可用分辨率与文件大小",
        }
    return None


class _DownloadProgressTracker:
    """Tracks multi-stream yt-dlp download and FFmpeg post-processing progress."""

    def __init__(self, *, audio_only: bool, expect_two_streams: bool, audio_format: str) -> None:
        self.audio_only = audio_only
        self.expect_two_streams = expect_two_streams
        self.audio_format = audio_format
        self.stream_index = 0
        self.current_percent = 3.0

    def feed_line(self, line: str) -> dict[str, Any] | None:
        text = line.strip()
        if not text:
            return None

        # Detect whether yt-dlp actually resolved 2 formats (video+audio)
        m_fmt = re.search(r"Downloading \d+ format\(s\):\s*(.+)$", text)
        if m_fmt:
            selected = m_fmt.group(1).strip()
            self.expect_two_streams = ("+" in selected) and not self.audio_only
            self.current_percent = max(self.current_percent, 6.0)
            return {
                "stage": "downloading_audio" if self.audio_only else "downloading_video",
                "percent": self.current_percent,
                "message": "已锁定最佳音轨，开始下载…" if self.audio_only else "已锁定原画流，开始下载…",
                "detail": f"格式编号：{selected}",
            }

        if "PM_DL|" in text:
            parts = text.split("PM_DL|", 1)[1].split("|")
            # status|downloaded|total|total_est|speed|eta|frag_idx|frag_cnt
            status = parts[0].strip().lower() if len(parts) > 0 else ""
            downloaded = _parse_optional_int(parts[1] if len(parts) > 1 else None)
            total = _parse_optional_int(parts[2] if len(parts) > 2 else None)
            total_est = _parse_optional_int(parts[3] if len(parts) > 3 else None)
            speed = _parse_optional_float(parts[4] if len(parts) > 4 else None)
            eta = _parse_optional_float(parts[5] if len(parts) > 5 else None)
            frag_idx = _parse_optional_int(parts[6] if len(parts) > 6 else None)
            frag_cnt = _parse_optional_int(parts[7] if len(parts) > 7 else None)
            eff_total = total or total_est

            if status == "finished":
                if self.audio_only:
                    self.current_percent = max(self.current_percent, 75.0)
                    self.stream_index += 1
                    return {
                        "stage": "converting",
                        "percent": self.current_percent,
                        "message": f"原始音轨下载完成，准备转换为 {self.audio_format.upper()}…",
                        "detail": _format_bytes_human(eff_total or downloaded),
                        "downloaded_bytes": downloaded,
                        "total_bytes": eff_total,
                    }
                if self.expect_two_streams and self.stream_index == 0:
                    self.stream_index = 1
                    self.current_percent = max(self.current_percent, 76.0)
                    return {
                        "stage": "downloading_audio",
                        "percent": self.current_percent,
                        "message": "视频流下载完成，正在下载音频流 (2/2)…",
                        "detail": f"视频大小：{_format_bytes_human(eff_total or downloaded)}" if (eff_total or downloaded) else "",
                    }
                self.stream_index += 1
                self.current_percent = max(self.current_percent, 90.0)
                return {
                    "stage": "merging",
                    "percent": self.current_percent,
                    "message": "音视频流下载完成，准备 FFmpeg 无损合成…",
                    "detail": _format_bytes_human(eff_total or downloaded),
                    "downloaded_bytes": downloaded,
                    "total_bytes": eff_total,
                }

            if status == "downloading":
                stream_pct: float | None = None
                if downloaded is not None and eff_total and eff_total > 0:
                    stream_pct = min(100.0, max(0.0, (downloaded / eff_total) * 100.0))
                elif frag_idx is not None and frag_cnt and frag_cnt > 0:
                    stream_pct = min(100.0, max(0.0, (frag_idx / frag_cnt) * 100.0))

                if self.audio_only:
                    base, span = 6.0, 69.0  # 6% -> 75%
                    stage = "downloading_audio"
                    label = "正在下载原始音轨"
                elif self.expect_two_streams:
                    if self.stream_index == 0:
                        base, span = 6.0, 70.0  # 6% -> 76%
                        stage = "downloading_video"
                        label = "正在下载视频流 (1/2)"
                    else:
                        base, span = 76.0, 14.0  # 76% -> 90%
                        stage = "downloading_audio"
                        label = "正在下载音频流 (2/2)"
                else:
                    base, span = 6.0, 86.0  # 6% -> 92%
                    stage = "downloading_video"
                    label = "正在下载媒体流"

                if stream_pct is not None:
                    overall = base + (stream_pct / 100.0) * span
                else:
                    overall = min(self.current_percent + 1.5, base + span * 0.85)
                self.current_percent = max(self.current_percent, overall)

                detail_parts: list[str] = []
                if downloaded is not None and eff_total:
                    approx = "~" if (total is None and total_est is not None) else ""
                    detail_parts.append(f"{_format_bytes_human(downloaded)} / {approx}{_format_bytes_human(eff_total)}")
                elif downloaded is not None:
                    detail_parts.append(f"已下载 {_format_bytes_human(downloaded)}")
                if speed is not None and speed > 0:
                    detail_parts.append(f"{_format_bytes_human(speed)}/s")
                if eta is not None and eta >= 0:
                    detail_parts.append(f"剩余 {_format_eta_human(eta)}")

                pct_str = f" · {stream_pct:.1f}%" if stream_pct is not None else ""
                return {
                    "stage": stage,
                    "percent": round(self.current_percent, 1),
                    "message": f"{label}{pct_str}",
                    "detail": " · ".join(detail_parts),
                    "downloaded_bytes": downloaded,
                    "total_bytes": eff_total,
                    "speed": speed,
                    "eta": eta,
                }

        if "PM_PP|" in text:
            parts = text.split("PM_PP|", 1)[1].split("|")
            status = parts[0].strip().lower() if len(parts) > 0 else ""
            pp_name = parts[1].strip() if len(parts) > 1 else ""
            if status in ("started", "processing"):
                if self.audio_only or "audio" in pp_name.lower():
                    self.current_percent = max(self.current_percent, 82.0)
                    return {
                        "stage": "converting",
                        "percent": self.current_percent,
                        "message": f"正在使用 FFmpeg 转换为 {self.audio_format.upper()}…",
                        "detail": "高码率音频编码处理中",
                    }
                self.current_percent = max(self.current_percent, 93.0)
                return {
                    "stage": "merging",
                    "percent": self.current_percent,
                    "message": "正在使用 FFmpeg 无损合成音视频…",
                    "detail": "封装高清画面与原声音轨，无需重新压缩",
                }
            if status == "finished":
                self.current_percent = max(self.current_percent, 98.0)
                return {
                    "stage": "finalizing",
                    "percent": self.current_percent,
                    "message": "合成完成，正在准备保存文件…",
                    "detail": "即将开始浏览器下载",
                }

        if text.startswith("[Merger]"):
            self.current_percent = max(self.current_percent, 93.0)
            return {
                "stage": "merging",
                "percent": self.current_percent,
                "message": "正在使用 FFmpeg 无损合成音视频…",
                "detail": "封装高清画面与原声音轨",
            }
        if text.startswith("[ExtractAudio]"):
            self.current_percent = max(self.current_percent, 82.0)
            return {
                "stage": "converting",
                "percent": self.current_percent,
                "message": f"正在使用 FFmpeg 转换为 {self.audio_format.upper()}…",
                "detail": "高码率音频编码处理中",
            }
        return None


_CACHED_YTDLP_VERSION: str | None = None
_CACHED_YTDLP_CHECKED: bool = False


async def get_ytdlp_version() -> str | None:
    global _CACHED_YTDLP_VERSION, _CACHED_YTDLP_CHECKED
    if _CACHED_YTDLP_CHECKED:
        return _CACHED_YTDLP_VERSION
    exe = find_executable("yt-dlp")
    if not exe:
        _CACHED_YTDLP_CHECKED = True
        _CACHED_YTDLP_VERSION = None
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            exe,
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        if proc.returncode == 0:
            _CACHED_YTDLP_VERSION = stdout.decode("utf-8", errors="replace").strip()
            _CACHED_YTDLP_CHECKED = True
            return _CACHED_YTDLP_VERSION
    except Exception:
        return None
    return None


def _prepare_cookie_args(
    cookie_header: str | None,
    browser_cookies: str | None,
) -> tuple[list[str], Path | None]:
    args: list[str] = []
    temp_cookie_file: Path | None = None

    if cookie_header and cookie_header.strip():
        cleaned = cookie_header.strip()
        if _is_netscape_cookies(cleaned):
            fd, tmp_path = tempfile.mkstemp(prefix="pm_cookies_", suffix=".txt")
            os.close(fd)
            Path(tmp_path).write_text(cleaned, encoding="utf-8")
            os.chmod(tmp_path, 0o600)
            temp_cookie_file = Path(tmp_path)
            args.extend(["--cookies", str(temp_cookie_file)])
        else:
            args.extend(["--add-header", f"Cookie:{cleaned}"])
    elif browser_cookies and browser_cookies.strip():
        args.extend(["--cookies-from-browser", browser_cookies.strip()])

    return args, temp_cookie_file


async def extract_info(
    url: str,
    *,
    cookie_header: str | None = None,
    browser_cookies: str | None = None,
    extra_args: list[str] | None = None,
    timeout: float = 45.0,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    exe = find_executable("yt-dlp")
    if not exe:
        raise YtDlpError("未找到 yt-dlp 可执行文件，请先安装 yt-dlp")

    cookie_args, temp_cookie_file = _prepare_cookie_args(cookie_header, browser_cookies)
    cmd = [
        exe,
        "--dump-single-json",
        "--no-warnings",
        "--no-playlist",
        "--no-check-certificates",
        "--socket-timeout",
        "20",
        *(["--verbose"] if on_progress is not None else []),
        *cookie_args,
        *(extra_args or []),
        url,
    ]

    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"

    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        assert proc.stdout is not None and proc.stderr is not None

        stderr_lines: list[str] = []
        current_percent = 20.0

        async def _consume_stderr() -> None:
            nonlocal current_percent
            assert proc is not None and proc.stderr is not None
            async for line in _iter_stream_lines(proc.stderr):
                stderr_lines.append(line)
                if on_progress is not None:
                    ev = parse_ytdlp_extract_line(line, current_percent)
                    if ev is not None:
                        current_percent = max(current_percent, float(ev["percent"]))
                        await _emit_progress(on_progress, ev)

        async def _run() -> bytes:
            assert proc is not None and proc.stdout is not None
            stdout_bytes, _ = await asyncio.gather(
                _read_stream_all(proc.stdout),
                _consume_stderr(),
            )
            await proc.wait()
            return stdout_bytes

        try:
            stdout_bytes = await asyncio.wait_for(_run(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise YtDlpError("yt-dlp 解析超时，请检查网络连接或稍后重试")
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise

        if proc.returncode != 0:
            summary = _extract_error_summary(stderr_lines, proc.returncode or 1)
            raise YtDlpError(summary)

        raw = stdout_bytes.decode("utf-8", errors="replace").strip()
        if not raw:
            raise YtDlpError("yt-dlp 返回空结果")
        return json.loads(raw)
    finally:
        if temp_cookie_file and temp_cookie_file.exists():
            try:
                temp_cookie_file.unlink()
            except OSError:
                pass


async def download_with_ytdlp(
    source_url: str,
    output_dir: Path,
    *,
    format_selector: str | None = None,
    merge_ext: str = "mp4",
    audio_only: bool = False,
    audio_format: str = "mp3",
    cookie_header: str | None = None,
    browser_cookies: str | None = None,
    timeout: float = 300.0,
    on_progress: ProgressCallback | None = None,
) -> Path:
    exe = find_executable("yt-dlp")
    if not exe:
        raise YtDlpError("未找到 yt-dlp 可执行文件")

    ffmpeg_exe = find_executable("ffmpeg")
    output_dir.mkdir(parents=True, exist_ok=True)
    output_template = str(output_dir / "media.%(ext)s")

    cookie_args, temp_cookie_file = _prepare_cookie_args(cookie_header, browser_cookies)
    cmd = [
        exe,
        "--no-warnings",
        "--no-playlist",
        "--no-part",
        "--no-check-certificates",
        "-o",
        output_template,
        *cookie_args,
    ]

    if on_progress is not None:
        cmd.extend([
            "--newline",
            "--progress",
            "--progress-delta",
            "0.2",
            "--progress-template",
            "download:PM_DL|%(progress.status)s|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s|%(progress.fragment_index)s|%(progress.fragment_count)s",
            "--progress-template",
            "postprocess:PM_PP|%(progress.status)s|%(progress.postprocessor)s",
        ])

    if ffmpeg_exe:
        cmd.extend(["--ffmpeg-location", str(Path(ffmpeg_exe).parent)])

    if audio_only:
        cmd.extend(["-f", format_selector or "bestaudio/best"])
        if audio_format in ("mp3", "m4a", "opus", "flac", "wav"):
            cmd.extend(["-x", "--audio-format", audio_format, "--audio-quality", "0"])
    else:
        if format_selector:
            cmd.extend(["-f", format_selector])
        if merge_ext in ("mp4", "mkv", "webm"):
            cmd.extend(["--merge-output-format", merge_ext])

    cmd.append(source_url)

    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"

    primary_selector = (format_selector or "").split("/", 1)[0]
    expect_two = (not audio_only) and ("+" in primary_selector)
    tracker = _DownloadProgressTracker(
        audio_only=audio_only,
        expect_two_streams=expect_two,
        audio_format=audio_format,
    )

    await _emit_progress(
        on_progress,
        {
            "stage": "init",
            "percent": 3.0,
            "message": "正在连接媒体服务器并准备下载…",
            "detail": "正在解析实际下载地址",
        },
    )

    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        assert proc.stdout is not None and proc.stderr is not None

        stderr_lines: list[str] = []

        async def _consume_output(stream: asyncio.StreamReader, *, record_err: bool) -> None:
            async for line in _iter_stream_lines(stream):
                if record_err:
                    stderr_lines.append(line)
                if on_progress is not None:
                    ev = tracker.feed_line(line)
                    if ev is not None:
                        await _emit_progress(on_progress, ev)

        async def _run() -> None:
            assert proc is not None and proc.stdout is not None and proc.stderr is not None
            await asyncio.gather(
                _consume_output(proc.stdout, record_err=False),
                _consume_output(proc.stderr, record_err=True),
            )
            await proc.wait()

        try:
            await asyncio.wait_for(_run(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise YtDlpError("视频合成下载超时")
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise

        if proc.returncode != 0:
            raise YtDlpError(_extract_error_summary(stderr_lines, proc.returncode or 1))

        files = sorted(
            (p for p in output_dir.iterdir() if p.is_file() and not p.name.endswith(".part")),
            key=lambda p: p.stat().st_size,
            reverse=True,
        )
        if not files:
            raise YtDlpError("yt-dlp 未生成输出文件")
        return files[0]
    finally:
        if temp_cookie_file and temp_cookie_file.exists():
            try:
                temp_cookie_file.unlink()
            except OSError:
                pass
