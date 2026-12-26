#!/usr/bin/env python3
"""PureMedia CLI — 从命令行直接提取并下载无水印原始媒体资源。"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx

from backend.config import token_store
from backend.extractors import extract_media
from backend.utils.gif_converter import download_and_convert_gif
from backend.utils.ytdlp_runner import download_with_ytdlp


async def _download_token(token: str, out_dir: Path) -> Path:
    rec = token_store.get(token)
    if rec is None:
        raise RuntimeError("内部媒体令牌丢失")
    out_dir.mkdir(parents=True, exist_ok=True)
    if rec.download_mode == "ffmpeg_gif":
        import shutil
        import tempfile

        tmp_dir = Path(tempfile.mkdtemp(prefix="pm_cli_gif_"))
        try:
            gif_path = await download_and_convert_gif(
                rec.url,
                tmp_dir,
                backup_urls=rec.backup_urls,
                headers=rec.headers,
                max_width=rec.gif_max_width,
                max_fps=rec.gif_fps,
            )
            target = out_dir / rec.filename
            shutil.move(str(gif_path), str(target))
            return target
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    if rec.download_mode != "direct":
        file_path = await download_with_ytdlp(
            rec.source_url or rec.url,
            out_dir,
            format_selector=rec.ytdlp_format,
            merge_ext=rec.ext if rec.ext in ("mp4", "mkv", "webm") else "mp4",
            audio_only=(rec.download_mode == "ytdlp_audio"),
            audio_format=rec.audio_format or rec.ext or "mp3",
            cookie_header=rec.cookie,
            browser_cookies=rec.browser_cookies,
        )
        target = out_dir / rec.filename
        if file_path != target:
            file_path.replace(target)
        return target

    dest = out_dir / rec.filename
    for cand in [rec.url, *rec.backup_urls]:
        try:
            async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
                async with client.stream("GET", cand, headers=rec.headers) as resp:
                    if resp.status_code not in (200, 206):
                        continue
                    with dest.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            fh.write(chunk)
                    return dest
        except Exception:
            continue
    raise RuntimeError(f"下载失败：{rec.filename}")


async def _main() -> int:
    parser = argparse.ArgumentParser(
        description="PureMedia — 全平台无水印多媒体提取 CLI (YouTube / X / TikTok / 抖音 / 小红书)"
    )
    parser.add_argument("input", help="视频/图片链接或完整分享文案")
    parser.add_argument("-o", "--output", default="./downloads", help="下载保存目录（默认 ./downloads）")
    parser.add_argument("--info-only", action="store_true", help="仅解析并打印 JSON 元数据，不下载文件")
    parser.add_argument("--browser-cookies", default=None, help="自动读取浏览器 Cookie（如 chrome, safari, firefox）")
    parser.add_argument(
        "--allow-third-party",
        action="store_true",
        default=None,
        help="允许回退使用第三方公开解析 API（FxTwitter/VxTwitter/TikWM，默认关闭）",
    )
    args = parser.parse_args()

    result = await extract_media(
        args.input,
        browser_cookies_override=args.browser_cookies,
        allow_third_party_apis_override=args.allow_third_party,
    )
    if args.info_only:
        print(json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0

    print(f"[{result.platform_name}] {result.title}")
    if result.author and result.author.name:
        print(f"作者: {result.author.name}")
    print(f"解析器: {result.extractor_used} | 共识别 {len(result.media_items)} 个媒体项")

    out_dir = Path(args.output)
    for item in result.media_items:
        if not item.variants:
            continue
        best = next((v for v in item.variants if v.is_default), item.variants[0])
        print(f"  ↓ 正在下载 [{item.type.value}] {best.label} ...")
        saved = await _download_token(best.token, out_dir)
        print(f"  ✓ 已保存: {saved}")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(_main()))
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(1)
