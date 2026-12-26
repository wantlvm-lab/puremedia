from __future__ import annotations

import asyncio
from collections import defaultdict, deque
import json
import secrets
import shutil
import tempfile
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend.config import (
    FRONTEND_DIR,
    PLATFORM_NAMES,
    TEMP_WORK_DIR,
    TokenRecord,
    find_executable,
    get_cors_origins,
    get_deploy_mode,
    get_max_concurrent_jobs,
    get_rate_limit_per_minute,
    is_public_mode,
    settings_manager,
    token_store,
)
from backend.extractors import ExtractionError, extract_media
from backend.models import (
    BatchExtractItemResult,
    BatchExtractRequest,
    BrowserCookieImportRequest,
    BrowserCookieImportResponse,
    ExtractRequest,
    ExtractResult,
    PlatformImportSummary,
    SettingsResponse,
    SettingsUpdateRequest,
    ZipDownloadRequest,
)
from backend.utils.browser_cookies import (
    BrowserCookieImportError,
    detect_installed_browsers,
    import_cookies_from_local_browser,
)
from backend.utils.gif_converter import GifConvertError, download_and_convert_gif
from backend.utils.http_client import UnsafeURLError, validate_external_url, verify_dns_not_private
from backend.utils.job_manager import download_job_manager
from backend.utils.media_probe import build_content_disposition, generate_random_filename, sanitize_filename
from backend.utils.url_parser import detect_platform, extract_urls_from_text
from backend.utils.ytdlp_runner import YtDlpError, download_with_ytdlp, get_ytdlp_version


def _format_sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _cleanup_path(path: Path) -> None:
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink(missing_ok=True)
    except OSError:
        pass


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    TEMP_WORK_DIR.mkdir(parents=True, exist_ok=True)
    yield
    download_job_manager.shutdown()
    # Clean leftover temporary merge directories on shutdown
    for child in TEMP_WORK_DIR.iterdir():
        _cleanup_path(child)


app = FastAPI(
    title="PureMedia · 全平台多媒体无水印提取工具",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)


class _RateLimiter:
    """Lightweight in-memory per-IP sliding-window rate limiter for public deployments."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, request: Request) -> None:
        limit = get_rate_limit_per_minute()
        if limit <= 0:
            return
        forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        client_ip = forwarded or (request.client.host if request.client else "unknown")
        now = time.monotonic()
        cutoff = now - 60.0
        bucket = self._hits[client_ip]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
        bucket.append(now)


_rate_limiter = _RateLimiter()


class DetectRequest(BaseModel):
    input: str


@app.get("/api/health")
async def health() -> dict[str, object]:
    ytdlp_ver = await get_ytdlp_version()
    mode = get_deploy_mode()
    return {
        "ok": True,
        "deploy_mode": mode,
        "ytdlp_available": bool(find_executable("yt-dlp")),
        "ytdlp_version": ytdlp_ver,
        "ffmpeg_available": bool(find_executable("ffmpeg")),
        "allow_third_party_apis": False if mode == "public" else settings_manager.allow_third_party_apis,
    }


@app.post("/api/detect")
async def detect(req: DetectRequest) -> dict[str, object]:
    urls = extract_urls_from_text(req.input)
    if not urls:
        return {"detected": False, "platform": "unknown", "platform_name": "", "urls": []}
    platform = detect_platform(urls[0])
    return {
        "detected": platform.value != "unknown",
        "platform": platform.value,
        "platform_name": PLATFORM_NAMES.get(platform, ""),
        "urls": urls,
    }


@app.post("/api/extract", response_model=ExtractResult)
async def extract_endpoint(req: ExtractRequest, request: Request) -> ExtractResult:
    _rate_limiter.check(request)
    try:
        return await extract_media(
            req.input,
            cookies_override=req.cookies,
            browser_cookies_override=None if is_public_mode() else req.browser_cookies,
            allow_third_party_apis_override=req.allow_third_party_apis,
        )
    except UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ExtractionError as exc:
        return JSONResponse(  # type: ignore[return-value]
            status_code=422,
            content={"detail": str(exc), "needs_cookie": exc.needs_cookie},
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"解析过程出现异常：{exc}") from exc


@app.post("/api/extract-stream")
async def extract_stream_endpoint(req: ExtractRequest, request: Request) -> StreamingResponse:
    """Stream real-time extraction progress via SSE, ending with `result` or `error`."""
    _rate_limiter.check(request)

    async def _event_gen() -> AsyncIterator[str]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)

        async def _push_progress(ev: dict[str, Any]) -> None:
            try:
                queue.put_nowait({"event": "progress", "data": ev})
            except asyncio.QueueFull:
                pass

        async def _worker() -> None:
            try:
                res = await extract_media(
                    req.input,
                    cookies_override=req.cookies,
                    browser_cookies_override=None if is_public_mode() else req.browser_cookies,
                    allow_third_party_apis_override=req.allow_third_party_apis,
                    on_progress=_push_progress,
                )
                await queue.put({"event": "result", "data": res.model_dump(mode="json")})
            except (UnsafeURLError, ValueError) as exc:
                await queue.put({"event": "error", "data": {"detail": str(exc), "needs_cookie": False}})
            except ExtractionError as exc:
                await queue.put({"event": "error", "data": {"detail": str(exc), "needs_cookie": exc.needs_cookie}})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await queue.put({"event": "error", "data": {"detail": f"解析过程出现异常：{exc}", "needs_cookie": False}})

        task = asyncio.create_task(_worker())
        try:
            while True:
                try:
                    packet = await asyncio.wait_for(queue.get(), timeout=1.5)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield _format_sse(packet["event"], packet["data"])
                if packet["event"] in ("result", "error"):
                    break
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/extract-batch", response_model=list[BatchExtractItemResult])
async def extract_batch_endpoint(req: BatchExtractRequest, request: Request) -> list[BatchExtractItemResult]:
    _rate_limiter.check(request)
    sem = asyncio.Semaphore(4)

    async def _run_one(raw: str) -> BatchExtractItemResult:
        async with sem:
            try:
                res = await extract_media(
                    raw,
                    cookies_override=req.cookies,
                    browser_cookies_override=None if is_public_mode() else req.browser_cookies,
                    allow_third_party_apis_override=req.allow_third_party_apis,
                )
                return BatchExtractItemResult(input=raw, ok=True, result=res)
            except Exception as exc:
                return BatchExtractItemResult(input=raw, ok=False, error=str(exc))

    tasks = [_run_one(item) for item in req.inputs if item.strip()]
    return await asyncio.gather(*tasks)


async def _open_upstream_stream(
    record: TokenRecord,
    *,
    range_header: str | None = None,
) -> tuple[httpx.AsyncClient, httpx.Response]:
    candidates = [record.url, *record.backup_urls]
    last_err = "无法连接上游媒体服务器"

    for cand in candidates:
        try:
            validate_external_url(cand)
            if is_public_mode():
                await verify_dns_not_private(cand)
        except UnsafeURLError as exc:
            last_err = str(exc)
            continue

        req_headers = dict(record.headers)
        if range_header:
            req_headers["Range"] = range_header

        client = httpx.AsyncClient(timeout=httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0), follow_redirects=True)
        try:
            req = client.build_request("GET", cand, headers=req_headers)
            resp = await client.send(req, stream=True)
            validate_external_url(str(resp.url))
            ctype = resp.headers.get("content-type", "").lower()
            if resp.status_code in (200, 206) and "text/html" not in ctype:
                return client, resp
            last_err = f"上游返回 HTTP {resp.status_code} ({ctype or 'unknown'})"
            await resp.aclose()
            await client.aclose()
        except Exception as exc:
            last_err = str(exc)
            await client.aclose()

    raise HTTPException(status_code=502, detail=f"媒体资源拉取失败：{last_err}")


async def _stream_direct_record(
    record: TokenRecord,
    *,
    inline: bool,
    range_header: str | None = None,
) -> StreamingResponse:
    client, upstream = await _open_upstream_stream(record, range_header=range_header)

    async def _body_iter() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream.aiter_bytes(chunk_size=65536):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    out_headers: dict[str, str] = {
        "Content-Disposition": build_content_disposition(record.filename, inline=inline),
        "Accept-Ranges": upstream.headers.get("accept-ranges", "bytes"),
        "Cache-Control": "private, max-age=1800" if inline else "no-store",
    }
    if upstream.headers.get("content-length"):
        out_headers["Content-Length"] = upstream.headers["content-length"]
    if upstream.headers.get("content-range"):
        out_headers["Content-Range"] = upstream.headers["content-range"]

    upstream_ct = upstream.headers.get("content-type", "").split(";")[0].strip()
    media_type = upstream_ct if (upstream_ct and upstream_ct != "application/octet-stream") else record.mime_type

    return StreamingResponse(
        _body_iter(),
        status_code=upstream.status_code,
        media_type=media_type,
        headers=out_headers,
    )


@app.get("/api/preview/{token}", response_model=None)
async def preview_media(token: str, request: Request) -> Response:
    record = token_store.get(token)
    if record is None:
        raise HTTPException(status_code=404, detail="预览链接已过期，请重新解析原链接")
    if record.download_mode != "direct":
        raise HTTPException(status_code=400, detail="该格式需合并下载后播放，暂不支持直接在线预览")
    return await _stream_direct_record(record, inline=True, range_header=request.headers.get("range"))


@app.get("/api/download/{token}", response_model=None)
async def download_media(token: str, background_tasks: BackgroundTasks) -> Response:
    record = token_store.get(token)
    if record is None:
        raise HTTPException(status_code=404, detail="下载链接已过期，请重新解析原链接")

    if record.download_mode == "direct":
        return await _stream_direct_record(record, inline=False)

    # Server-side processing: FFmpeg GIF conversion OR yt-dlp + FFmpeg merge / audio extraction
    work_dir = Path(tempfile.mkdtemp(prefix="pm_dl_", dir=TEMP_WORK_DIR))
    try:
        if record.download_mode == "ffmpeg_gif":
            out_file = await download_and_convert_gif(
                record.url,
                work_dir,
                backup_urls=record.backup_urls,
                headers=record.headers,
                max_width=record.gif_max_width,
                max_fps=record.gif_fps,
            )
        else:
            out_file = await download_with_ytdlp(
                record.source_url or record.url,
                work_dir,
                format_selector=record.ytdlp_format,
                merge_ext=record.ext if record.ext in ("mp4", "mkv", "webm") else "mp4",
                audio_only=(record.download_mode == "ytdlp_audio"),
                audio_format=record.audio_format or record.ext or "mp3",
                cookie_header=record.cookie,
                browser_cookies=record.browser_cookies,
            )
    except (YtDlpError, GifConvertError) as exc:
        _cleanup_path(work_dir)
        raise HTTPException(status_code=502, detail=f"媒体处理下载失败：{exc}") from exc
    except Exception as exc:
        _cleanup_path(work_dir)
        raise HTTPException(status_code=500, detail=f"媒体处理下载异常：{exc}") from exc

    background_tasks.add_task(_cleanup_path, work_dir)
    actual_ext = out_file.suffix.lstrip(".") or record.ext
    final_name = sanitize_filename(Path(record.filename).stem, actual_ext)
    return FileResponse(
        path=out_file,
        media_type=record.mime_type,
        headers={"Content-Disposition": build_content_disposition(final_name, inline=False)},
    )


@app.post("/api/download-jobs/{token}")
async def create_download_job(token: str, request: Request) -> dict[str, Any]:
    _rate_limiter.check(request)
    record = token_store.get(token)
    if record is None:
        raise HTTPException(status_code=404, detail="下载链接已过期，请重新解析原链接")
    if record.download_mode == "direct":
        return {"direct": True, "download_url": f"/api/download/{token}"}
    max_jobs = get_max_concurrent_jobs()
    if download_job_manager.active_count() >= max_jobs:
        raise HTTPException(status_code=429, detail="当前合成下载任务较多，请稍候几秒再试")

    job_id = secrets.token_urlsafe(14)
    work_dir = Path(tempfile.mkdtemp(prefix="pm_job_", dir=TEMP_WORK_DIR))
    job = download_job_manager.create(
        job_id=job_id,
        token=token,
        work_dir=work_dir,
        mime_type=record.mime_type,
    )

    async def _run_job() -> None:
        try:
            if record.download_mode == "ffmpeg_gif":
                out_file = await download_and_convert_gif(
                    record.url,
                    work_dir,
                    backup_urls=record.backup_urls,
                    headers=record.headers,
                    max_width=record.gif_max_width,
                    max_fps=record.gif_fps,
                    on_progress=job.update_progress,
                )
            else:
                out_file = await download_with_ytdlp(
                    record.source_url or record.url,
                    work_dir,
                    format_selector=record.ytdlp_format,
                    merge_ext=record.ext if record.ext in ("mp4", "mkv", "webm") else "mp4",
                    audio_only=(record.download_mode == "ytdlp_audio"),
                    audio_format=record.audio_format or record.ext or "mp3",
                    cookie_header=record.cookie,
                    browser_cookies=record.browser_cookies,
                    on_progress=job.update_progress,
                )
            actual_ext = out_file.suffix.lstrip(".") or record.ext
            final_name = sanitize_filename(Path(record.filename).stem, actual_ext)
            job.mark_done(out_file, final_name)
        except asyncio.CancelledError:
            if job.status != "cancelled":
                job.mark_cancelled()
            raise
        except (YtDlpError, GifConvertError) as exc:
            job.mark_error(f"媒体处理下载失败：{exc}")
        except Exception as exc:
            job.mark_error(f"媒体处理下载异常：{exc}")

    job.task = asyncio.create_task(_run_job())
    return job.snapshot()


@app.get("/api/download-jobs/{job_id}/events")
async def download_job_events(job_id: str) -> StreamingResponse:
    job = download_job_manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="下载任务不存在或已过期")

    async def _event_gen() -> AsyncIterator[str]:
        snap = job.snapshot()
        if job.status == "done":
            yield _format_sse("done", snap)
            return
        if job.status in ("error", "cancelled"):
            yield _format_sse("error", snap)
            return

        queue = job.subscribe()
        try:
            yield _format_sse("progress", snap)
            while True:
                if job.status == "done":
                    yield _format_sse("done", job.snapshot())
                    break
                if job.status in ("error", "cancelled"):
                    yield _format_sse("error", job.snapshot())
                    break
                try:
                    packet = await asyncio.wait_for(queue.get(), timeout=10.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield _format_sse(packet["event"], packet["data"])
                if packet["event"] in ("done", "error"):
                    break
        finally:
            job.unsubscribe(queue)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/download-jobs/{job_id}/file")
async def download_job_file(job_id: str) -> FileResponse:
    job = download_job_manager.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="下载任务不存在或已过期")
    if job.status != "done" or job.file_path is None or not job.file_path.exists():
        raise HTTPException(status_code=409, detail="文件尚未准备好，请稍候")
    final_name = job.filename or job.file_path.name
    return FileResponse(
        path=job.file_path,
        media_type=job.mime_type,
        headers={"Content-Disposition": build_content_disposition(final_name, inline=False)},
    )


@app.delete("/api/download-jobs/{job_id}")
async def cancel_download_job(job_id: str) -> dict[str, Any]:
    cancelled = download_job_manager.cancel(job_id)
    if not cancelled:
        raise HTTPException(status_code=404, detail="下载任务不存在或已结束")
    return {"ok": True, "job_id": job_id}


@app.post("/api/download-zip")
async def download_zip(req: ZipDownloadRequest, background_tasks: BackgroundTasks) -> FileResponse:
    records: list[TokenRecord] = []
    for tok in req.tokens:
        rec = token_store.get(tok)
        if rec and rec.download_mode in ("direct", "ffmpeg_gif"):
            records.append(rec)
    if not records:
        raise HTTPException(status_code=404, detail="没有找到可打包的有效媒体资源（可能已过期）")

    work_dir = Path(tempfile.mkdtemp(prefix="pm_zip_", dir=TEMP_WORK_DIR))
    zip_path = work_dir / "bundle.zip"
    sem = asyncio.Semaphore(5)

    async def _fetch_to_disk(idx: int, rec: TokenRecord) -> tuple[Path, str] | None:
        async with sem:
            if rec.download_mode == "ffmpeg_gif":
                gif_dir = work_dir / f"gif_{idx:03d}"
                try:
                    gif_path = await download_and_convert_gif(
                        rec.url,
                        gif_dir,
                        backup_urls=rec.backup_urls,
                        headers=rec.headers,
                        max_width=rec.gif_max_width,
                        max_fps=rec.gif_fps,
                    )
                    return gif_path, rec.filename
                except Exception:
                    return None
            try:
                client, resp = await _open_upstream_stream(rec)
            except HTTPException:
                return None
            dest = work_dir / f"item_{idx:03d}.{rec.ext}"
            try:
                with dest.open("wb") as fh:
                    async for chunk in resp.aiter_bytes(chunk_size=65536):
                        fh.write(chunk)
                return dest, rec.filename
            except Exception:
                return None
            finally:
                await resp.aclose()
                await client.aclose()

    fetched = await asyncio.gather(*(_fetch_to_disk(i, r) for i, r in enumerate(records)))
    valid_files = [item for item in fetched if item is not None]
    if not valid_files:
        _cleanup_path(work_dir)
        raise HTTPException(status_code=502, detail="所有媒体资源拉取失败，无法生成压缩包")

    used_names: set[str] = set()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for file_path, desired_name in valid_files:
            arcname = desired_name
            stem = Path(desired_name).stem
            suffix = Path(desired_name).suffix
            counter = 2
            while arcname in used_names:
                arcname = f"{stem}_{counter}{suffix}"
                counter += 1
            used_names.add(arcname)
            zf.write(file_path, arcname=arcname)

    background_tasks.add_task(_cleanup_path, work_dir)
    archive_filename = generate_random_filename("zip")
    return FileResponse(
        path=zip_path,
        media_type="application/zip",
        headers={"Content-Disposition": build_content_disposition(archive_filename, inline=False)},
    )


@app.get("/api/settings", response_model=SettingsResponse)
async def get_settings() -> SettingsResponse:
    mode = get_deploy_mode()
    if mode == "public":
        empty_cookies = {p: False for p in sorted(settings_manager.VALID_COOKIE_PLATFORMS)}
        return SettingsResponse(
            deploy_mode="public",
            configured_cookies=empty_cookies,
            browser_cookies=None,
            prefer_mp4=True,
            allow_third_party_apis=False,
            detected_browsers=[],
            ytdlp_available=bool(find_executable("yt-dlp")),
            ffmpeg_available=bool(find_executable("ffmpeg")),
            ytdlp_version=await get_ytdlp_version(),
        )
    return SettingsResponse(
        deploy_mode="local",
        configured_cookies=settings_manager.configured_summary(),
        browser_cookies=settings_manager.get_browser_cookies(),
        prefer_mp4=settings_manager.prefer_mp4,
        allow_third_party_apis=settings_manager.allow_third_party_apis,
        detected_browsers=detect_installed_browsers(),
        ytdlp_available=bool(find_executable("yt-dlp")),
        ffmpeg_available=bool(find_executable("ffmpeg")),
        ytdlp_version=await get_ytdlp_version(),
    )


@app.post("/api/settings", response_model=SettingsResponse)
async def update_settings(req: SettingsUpdateRequest) -> SettingsResponse:
    if is_public_mode():
        raise HTTPException(
            status_code=403,
            detail="公网多用户模式已禁用服务端全局设置存储，所有设置仅保存在您的本地浏览器中。",
        )
    fields_set = req.model_fields_set
    settings_manager.update(
        cookies=req.cookies,
        browser_cookies=req.browser_cookies,
        browser_cookies_set=("browser_cookies" in fields_set),
        prefer_mp4=req.prefer_mp4,
        allow_third_party_apis=req.allow_third_party_apis,
    )
    return await get_settings()


@app.post("/api/settings/import-browser-cookies", response_model=BrowserCookieImportResponse)
async def import_browser_cookies_endpoint(req: BrowserCookieImportRequest) -> BrowserCookieImportResponse:
    if is_public_mode():
        raise HTTPException(
            status_code=403,
            detail="公网多用户模式已禁用服务端读取本机浏览器 Cookie，请在设置中手动粘贴您自己的 Cookie。",
        )
    try:
        results = await import_cookies_from_local_browser(
            req.browser,
            platforms=req.platforms,
            profile=req.profile,
        )
    except BrowserCookieImportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    to_save = {
        platform: item.cookie_value
        for platform, item in results.items()
        if item.found and item.cookie_value
    }
    if to_save:
        settings_manager.update(cookies=to_save)

    summary = {
        platform: PlatformImportSummary(
            found=item.found,
            count=item.count,
            logged_in_hint=item.logged_in_hint,
        )
        for platform, item in results.items()
    }
    return BrowserCookieImportResponse(
        ok=True,
        browser=req.browser.strip().lower(),
        imported=summary,
        settings=await get_settings(),
    )


@app.middleware("http")
async def _no_cache_frontend_assets(request: Request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response


if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


def _asset_version(filename: str) -> str:
    p = FRONTEND_DIR / filename
    try:
        return str(int(p.stat().st_mtime))
    except OSError:
        return "1"


@app.get("/")
async def index() -> HTMLResponse:
    index_file = FRONTEND_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="前端页面尚未构建")
    html = index_file.read_text(encoding="utf-8")
    css_v = _asset_version("styles.css")
    js_v = _asset_version("app.js")
    html = html.replace('href="/static/styles.css"', f'href="/static/styles.css?v={css_v}"')
    html = html.replace('src="/static/app.js"', f'src="/static/app.js?v={js_v}"')
    return HTMLResponse(
        content=html,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        },
    )
