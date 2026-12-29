from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import httpx
import yt_dlp

from config import DOWNLOAD_DIR, MAX_FILE_SIZE_BYTES, REQUEST_TIMEOUT

logger = logging.getLogger(__name__)

TIKTOK_URL_PATTERN = re.compile(
    r"https?://(?:www\.|vm\.|vt\.|m\.)?tiktok\.com/[^\s]+",
    re.IGNORECASE,
)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)


@dataclass
class TikTokMedia:
    """Represents resolved TikTok media metadata and direct download URLs."""

    source_url: str
    title: str = ""
    author: str = ""
    duration: int = 0
    video_url: Optional[str] = None
    hd_video_url: Optional[str] = None
    music_url: Optional[str] = None
    music_title: str = ""
    images: list[str] = field(default_factory=list)
    provider: str = "tikwm"

    @property
    def is_slideshow(self) -> bool:
        return bool(self.images)

    @property
    def best_video_url(self) -> Optional[str]:
        return self.hd_video_url or self.video_url


def extract_tiktok_url(text: str) -> Optional[str]:
    """Extract the first TikTok URL found in a message."""
    if not text:
        return None
    match = TIKTOK_URL_PATTERN.search(text)
    if not match:
        return None
    # Strip common trailing punctuation pasted next to URLs
    return match.group(0).rstrip(").,;!?>]\"'")


def _ensure_download_dir() -> Path:
    path = Path(DOWNLOAD_DIR)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _normalize_tikwm_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return f"https://www.tikwm.com{url}"


async def fetch_via_tikwm(url: str) -> TikTokMedia:
    """Fetch no-watermark HD video/slideshow/audio metadata from TikWM API."""
    api_url = "https://www.tikwm.com/api/"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    params = {"url": url, "hd": "1"}

    async with httpx.AsyncClient(
        timeout=REQUEST_TIMEOUT, follow_redirects=True, headers=headers
    ) as client:
        response = await client.post(api_url, data=params)
        response.raise_for_status()
        payload = response.json()

    if payload.get("code") != 0 or not payload.get("data"):
        msg = payload.get("msg") or "Unknown API error"
        raise RuntimeError(f"TikWM API error: {msg}")

    data = payload["data"]
    author_info = data.get("author") or {}
    author = author_info.get("nickname") or author_info.get("unique_id") or ""
    music_info = data.get("music_info") or {}
    images = [_normalize_tikwm_url(img) for img in (data.get("images") or [])]
    images = [img for img in images if img]

    return TikTokMedia(
        source_url=url,
        title=(data.get("title") or "").strip(),
        author=str(author).strip(),
        duration=int(data.get("duration") or 0),
        video_url=_normalize_tikwm_url(data.get("play")),
        hd_video_url=_normalize_tikwm_url(data.get("hdplay")),
        music_url=_normalize_tikwm_url(data.get("music") or music_info.get("play")),
        music_title=(music_info.get("title") or "").strip(),
        images=images,
        provider="tikwm",
    )


def _download_with_ytdlp_sync(url: str, output_path: Path) -> TikTokMedia:
    """Fallback downloader using yt-dlp (runs in a worker thread)."""
    has_ffmpeg = shutil.which("ffmpeg") is not None
    ydl_opts = {
        "outtmpl": str(output_path),
        "format": (
            "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
            if has_ffmpeg
            else "best[ext=mp4]/best"
        ),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": MAX_FILE_SIZE_BYTES,
        "http_headers": {"User-Agent": USER_AGENT},
        "socket_timeout": REQUEST_TIMEOUT,
    }
    if has_ffmpeg:
        ydl_opts["merge_output_format"] = "mp4"

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)

    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError("yt-dlp did not produce a valid video file.")

    return TikTokMedia(
        source_url=url,
        title=(info.get("title") or "").strip(),
        author=(info.get("uploader") or info.get("creator") or "").strip(),
        duration=int(info.get("duration") or 0),
        provider="yt-dlp",
    )


async def download_url_to_file(
    url: str,
    dest_path: Path,
    max_bytes: int = MAX_FILE_SIZE_BYTES,
) -> Path:
    """Stream a remote media file to disk while enforcing a max byte limit."""
    headers = {
        "User-Agent": USER_AGENT,
        "Referer": "https://www.tiktok.com/",
    }
    async with httpx.AsyncClient(
        timeout=REQUEST_TIMEOUT, follow_redirects=True, headers=headers
    ) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            content_length = resp.headers.get("Content-Length")
            if content_length and content_length.isdigit():
                if int(content_length) > max_bytes:
                    raise ValueError("FILE_TOO_LARGE")

            total = 0
            with open(dest_path, "wb") as fh:
                async for chunk in resp.aiter_bytes(chunk_size=64 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        fh.close()
                        dest_path.unlink(missing_ok=True)
                        raise ValueError("FILE_TOO_LARGE")
                    fh.write(chunk)

    if dest_path.stat().st_size == 0:
        dest_path.unlink(missing_ok=True)
        raise RuntimeError("Downloaded file is empty.")

    return dest_path


async def download_tiktok_video(url: str) -> tuple[TikTokMedia, Optional[Path]]:
    """
    Resolve and download a TikTok post.

    Returns (media_info, local_video_path).
    For photo slideshows, local_video_path is None and media_info.images holds URLs.
    """
    dl_dir = _ensure_download_dir()
    file_id = uuid.uuid4().hex
    target_path = dl_dir / f"{file_id}.mp4"

    # 1) Primary: TikWM API (fast, HD without watermark, supports slideshows & audio)
    try:
        media = await fetch_via_tikwm(url)
        if media.is_slideshow:
            return media, None

        # Try HD URL first; if HD exceeds Telegram limit or fails, fall back to standard no-WM
        candidates = []
        if media.hd_video_url:
            candidates.append(("HD", media.hd_video_url))
        if media.video_url and media.video_url != media.hd_video_url:
            candidates.append(("SD", media.video_url))

        last_err: Optional[Exception] = None
        for quality, video_url in candidates:
            try:
                await download_url_to_file(video_url, target_path)
                logger.info("Downloaded %s video via TikWM (%s)", quality, url)
                return media, target_path
            except ValueError as exc:
                if str(exc) == "FILE_TOO_LARGE":
                    last_err = exc
                    logger.warning(
                        "%s version exceeds Telegram size limit, trying fallback...",
                        quality,
                    )
                    continue
                raise
            except Exception as exc:
                last_err = exc
                logger.warning("Failed downloading %s stream from TikWM: %s", quality, exc)

        if last_err:
            raise last_err
    except Exception as exc:
        logger.warning("TikWM failed for %s: %s — falling back to yt-dlp", url, exc)
        target_path.unlink(missing_ok=True)

    # 2) Fallback: yt-dlp
    try:
        media = await asyncio.to_thread(_download_with_ytdlp_sync, url, target_path)
        logger.info("Downloaded video via yt-dlp (%s)", url)
        return media, target_path
    except Exception as exc:
        target_path.unlink(missing_ok=True)
        logger.error("yt-dlp fallback failed for %s: %s", url, exc)
        raise RuntimeError("FAILED_ALL_PROVIDERS") from exc


async def download_tiktok_audio(url: str) -> tuple[TikTokMedia, Path]:
    """Download the audio track (MP3) of a TikTok video."""
    dl_dir = _ensure_download_dir()
    audio_path = dl_dir / f"{uuid.uuid4().hex}.mp3"

    media = await fetch_via_tikwm(url)
    if not media.music_url:
        raise RuntimeError("No audio URL found for this TikTok.")

    await download_url_to_file(media.music_url, audio_path)
    return media, audio_path


def cleanup_file(path: Optional[Path]) -> None:
    """Safely remove a temporary downloaded file."""
    if not path:
        return
    try:
        if path.exists():
            os.remove(path)
    except OSError as exc:
        logger.warning("Could not delete temp file %s: %s", path, exc)
