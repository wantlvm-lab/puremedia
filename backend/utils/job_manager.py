from __future__ import annotations

import asyncio
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal


def _cleanup_dir(path: Path) -> None:
    try:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.exists():
            path.unlink(missing_ok=True)
    except OSError:
        pass


@dataclass
class DownloadJob:
    job_id: str
    token: str
    work_dir: Path
    mime_type: str
    status: Literal["queued", "running", "done", "error", "cancelled"] = "queued"
    stage: str = "init"
    percent: float = 0.0
    message: str = "正在准备下载任务…"
    detail: str = ""
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    speed: float | None = None
    eta: float | None = None
    file_path: Path | None = None
    filename: str | None = None
    filesize: int | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    task: asyncio.Task[Any] | None = None
    _subscribers: list[asyncio.Queue[dict[str, Any]]] = field(default_factory=list, repr=False)

    def snapshot(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "status": self.status,
            "stage": self.stage,
            "percent": round(min(max(self.percent, 0.0), 100.0), 1),
            "message": self.message,
            "detail": self.detail,
        }
        if self.downloaded_bytes is not None:
            payload["downloaded_bytes"] = self.downloaded_bytes
        if self.total_bytes is not None:
            payload["total_bytes"] = self.total_bytes
        if self.speed is not None:
            payload["speed"] = self.speed
        if self.eta is not None:
            payload["eta"] = self.eta
        if self.status == "done":
            payload["download_url"] = f"/api/download-jobs/{self.job_id}/file"
            payload["filename"] = self.filename
            payload["filesize"] = self.filesize
        if self.status == "error" and self.error:
            payload["error"] = self.error
        return payload

    def publish(self, event_type: str | None = None) -> None:
        event = event_type or (
            "done"
            if self.status == "done"
            else ("error" if self.status in ("error", "cancelled") else "progress")
        )
        data = self.snapshot()
        packet = {"event": event, "data": data}
        for q in list(self._subscribers):
            try:
                q.put_nowait(packet)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(packet)
                except Exception:
                    pass

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        try:
            self._subscribers.remove(q)
        except ValueError:
            pass

    def update_progress(self, update: dict[str, Any]) -> None:
        if self.status in ("done", "error", "cancelled"):
            return
        self.status = "running"
        if "stage" in update and update["stage"]:
            self.stage = str(update["stage"])
        if "percent" in update and update["percent"] is not None:
            try:
                val = float(update["percent"])
                self.percent = max(self.percent, min(val, 99.0))
            except (TypeError, ValueError):
                pass
        if "message" in update and update["message"]:
            self.message = str(update["message"])
        if "detail" in update and update["detail"] is not None:
            self.detail = str(update["detail"])
        if "downloaded_bytes" in update:
            self.downloaded_bytes = update["downloaded_bytes"]
        if "total_bytes" in update:
            self.total_bytes = update["total_bytes"]
        if "speed" in update:
            self.speed = update["speed"]
        if "eta" in update:
            self.eta = update["eta"]
        self.publish("progress")

    def mark_done(self, file_path: Path, filename: str) -> None:
        self.status = "done"
        self.stage = "done"
        self.percent = 100.0
        self.message = "处理完成，正在保存文件"
        self.file_path = file_path
        self.filename = filename
        try:
            self.filesize = file_path.stat().st_size
        except OSError:
            self.filesize = None
        self.finished_at = time.time()
        self.publish("done")

    def mark_error(self, message: str) -> None:
        if self.status == "cancelled":
            return
        self.status = "error"
        self.stage = "error"
        self.error = message
        self.message = message
        self.finished_at = time.time()
        _cleanup_dir(self.work_dir)
        self.publish("error")

    def mark_cancelled(self) -> None:
        self.status = "cancelled"
        self.stage = "cancelled"
        self.error = "已取消下载"
        self.message = "已取消下载"
        self.finished_at = time.time()
        if self.task and not self.task.done():
            self.task.cancel()
        _cleanup_dir(self.work_dir)
        self.publish("error")


class DownloadJobManager:
    """In-memory registry for long-running yt-dlp + FFmpeg download/merge jobs."""

    def __init__(self, ttl_seconds: int = 600, max_jobs: int = 100) -> None:
        self._ttl = ttl_seconds
        self._max_jobs = max_jobs
        self._jobs: dict[str, DownloadJob] = {}

    def active_count(self) -> int:
        self.prune()
        return sum(1 for j in self._jobs.values() if j.status in ("queued", "running"))

    def create(self, *, job_id: str, token: str, work_dir: Path, mime_type: str) -> DownloadJob:
        self.prune()
        job = DownloadJob(job_id=job_id, token=token, work_dir=work_dir, mime_type=mime_type)
        self._jobs[job_id] = job
        return job

    def get(self, job_id: str) -> DownloadJob | None:
        self.prune()
        return self._jobs.get(job_id)

    def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        job.mark_cancelled()
        return True

    def prune(self) -> None:
        now = time.time()
        expired_ids: list[str] = []
        for jid, job in self._jobs.items():
            ref_time = job.finished_at or job.created_at
            if job.status in ("done", "error", "cancelled") and now - ref_time > self._ttl:
                expired_ids.append(jid)
            elif now - job.created_at > max(self._ttl * 3, 1800):
                expired_ids.append(jid)
        for jid in expired_ids:
            job = self._jobs.pop(jid, None)
            if job:
                if job.task and not job.task.done():
                    job.task.cancel()
                _cleanup_dir(job.work_dir)

        if len(self._jobs) > self._max_jobs:
            completed = sorted(
                (j for j in self._jobs.values() if j.status in ("done", "error", "cancelled")),
                key=lambda j: j.finished_at or j.created_at,
            )
            for job in completed[: max(0, len(self._jobs) - self._max_jobs)]:
                self._jobs.pop(job.job_id, None)
                _cleanup_dir(job.work_dir)

    def shutdown(self) -> None:
        for job in list(self._jobs.values()):
            if job.task and not job.task.done():
                job.task.cancel()
            _cleanup_dir(job.work_dir)
        self._jobs.clear()


download_job_manager = DownloadJobManager()
