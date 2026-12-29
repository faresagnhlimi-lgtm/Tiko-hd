from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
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
    music_urls: list[str] = field(default_factory=list)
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
    """Fetch TikTok metadata and direct media URLs from TikWM, retrying rate limits."""
    api_url = "https://www.tikwm.com/api/"
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    params = {"url": url, "hd": "1"}

    async with httpx.AsyncClient(
        timeout=REQUEST_TIMEOUT, follow_redirects=True, headers=headers
    ) as client:
        payload = None
        for attempt in range(2):
            response = await client.post(api_url, data=params)
            if response.status_code == 429 and attempt == 0:
                await asyncio.sleep(1.3)
                continue
            response.raise_for_status()
            payload = response.json()
            msg = str((payload or {}).get("msg") or "")
            if (
                (payload or {}).get("code") != 0
                and attempt == 0
                and ("limit" in msg.lower() or "1 second" in msg.lower())
            ):
                await asyncio.sleep(1.3)
                continue
            break

    if not payload or payload.get("code") != 0 or not payload.get("data"):
        msg = (payload or {}).get("msg") or "Unknown API error"
        raise RuntimeError(f"TikWM API error: {msg}")

    data = payload["data"]
    author_info = data.get("author") or {}
    author = author_info.get("nickname") or author_info.get("unique_id") or ""
    music_info = data.get("music_info") or {}
    images = [_normalize_tikwm_url(img) for img in (data.get("images") or [])]
    images = [img for img in images if img]

    music_urls: list[str] = []
    for raw_audio in (data.get("music"), music_info.get("play")):
        normalized = _normalize_tikwm_url(raw_audio)
        if normalized and normalized not in music_urls:
            music_urls.append(normalized)

    return TikTokMedia(
        source_url=url,
        title=(data.get("title") or "").strip(),
        author=str(author).strip(),
        duration=int(data.get("duration") or 0),
        video_url=_normalize_tikwm_url(data.get("play")),
        hd_video_url=_normalize_tikwm_url(data.get("hdplay")),
        music_url=music_urls[0] if music_urls else None,
        music_urls=music_urls,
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
    include_referer: bool = True,
) -> Path:
    """Stream a remote media file to disk while enforcing a maximum byte limit."""
    headers = {"User-Agent": USER_AGENT}
    if include_referer:
        headers["Referer"] = "https://www.tiktok.com/"

    async with httpx.AsyncClient(
        timeout=REQUEST_TIMEOUT, follow_redirects=True, headers=headers
    ) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            content_type = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in content_type or "application/json" in content_type:
                raise RuntimeError(f"Unexpected content type: {content_type}")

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

    if not dest_path.exists() or dest_path.stat().st_size == 0:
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


def _extract_mp3_with_ffmpeg_sync(video_path: Path, audio_path: Path) -> None:
    """Extract an MP3 audio track from a downloaded video using FFmpeg."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is not installed.")
    cmd = [
        "ffmpeg", "-y", "-i", str(video_path), "-vn",
        "-acodec", "libmp3lame", "-q:a", "2", str(audio_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0 or not audio_path.exists() or audio_path.stat().st_size == 0:
        err = (proc.stderr or "").strip()[-300:]
        raise RuntimeError(f"ffmpeg failed: {err}")


def _download_audio_with_ytdlp_sync(url: str, output_stem: Path) -> tuple[TikTokMedia, Path]:
    """Download/extract audio with yt-dlp as the final fallback."""
    has_ffmpeg = shutil.which("ffmpeg") is not None
    ydl_opts: dict = {
        "outtmpl": f"{output_stem}.%(ext)s",
        "format": "bestaudio[ext=m4a]/bestaudio/best",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": MAX_FILE_SIZE_BYTES,
        "http_headers": {"User-Agent": USER_AGENT},
        "socket_timeout": REQUEST_TIMEOUT,
    }
    if has_ffmpeg:
        ydl_opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)

    candidates = sorted(
        output_stem.parent.glob(f"{output_stem.name}.*"),
        key=lambda p: p.stat().st_size if p.exists() else 0,
        reverse=True,
    )
    if not candidates or candidates[0].stat().st_size == 0:
        raise RuntimeError("yt-dlp did not produce a valid audio file.")

    media = TikTokMedia(
        source_url=url,
        title=(info.get("title") or "").strip(),
        author=(info.get("uploader") or info.get("creator") or "").strip(),
        duration=int(info.get("duration") or 0),
        music_title=(info.get("track") or info.get("title") or "TikTok Audio").strip(),
        provider="yt-dlp",
    )
    return media, candidates[0]


async def download_tiktok_audio(url: str) -> tuple[TikTokMedia, Path]:
    """Download TikTok audio with TikWM, FFmpeg, and yt-dlp fallbacks."""
    dl_dir = _ensure_download_dir()
    file_id = uuid.uuid4().hex
    audio_path = dl_dir / f"{file_id}.mp3"
    temp_video_path = dl_dir / f"{file_id}_src.mp4"

    media: Optional[TikTokMedia] = None
    last_err: Optional[Exception] = None

    # 1) Try each direct TikWM audio URL, with and without Referer.
    try:
        media = await fetch_via_tikwm(url)
        for audio_url in media.music_urls:
            for use_referer in (True, False):
                try:
                    await download_url_to_file(
                        audio_url, audio_path, include_referer=use_referer
                    )
                    logger.info("Downloaded audio directly via TikWM (%s)", url)
                    return media, audio_path
                except Exception as exc:
                    last_err = exc
                    audio_path.unlink(missing_ok=True)
                    logger.warning(
                        "Direct TikWM audio download failed (referer=%s): %s",
                        use_referer, exc,
                    )
    except Exception as exc:
        last_err = exc
        logger.warning("TikWM audio lookup failed (%s): %s", url, exc)

    # 2) Download the TikWM video and extract its audio with FFmpeg.
    video_candidates = (
        [u for u in (media.video_url, media.hd_video_url) if u] if media else []
    )
    if video_candidates and shutil.which("ffmpeg") is not None:
        try:
            for video_url in video_candidates:
                try:
                    await download_url_to_file(video_url, temp_video_path)
                    await asyncio.to_thread(
                        _extract_mp3_with_ffmpeg_sync, temp_video_path, audio_path
                    )
                    logger.info("Extracted MP3 from TikWM video using FFmpeg (%s)", url)
                    return media, audio_path
                except Exception as exc:
                    last_err = exc
                    temp_video_path.unlink(missing_ok=True)
                    audio_path.unlink(missing_ok=True)
                    logger.warning("FFmpeg extraction failed: %s", exc)
        finally:
            cleanup_file(temp_video_path)

    # 3) Last fallback: let yt-dlp resolve and download the audio itself.
    output_stem = dl_dir / f"{file_id}_yt"
    try:
        yt_media, yt_audio_path = await asyncio.to_thread(
            _download_audio_with_ytdlp_sync, url, output_stem
        )
        if media and not yt_media.music_title:
            yt_media.music_title = media.music_title
        logger.info("Downloaded audio via yt-dlp (%s)", url)
        return yt_media, yt_audio_path
    except Exception as exc:
        last_err = exc
        for path in dl_dir.glob(f"{file_id}_yt.*"):
            cleanup_file(path)
        logger.error("yt-dlp audio fallback failed (%s): %s", url, exc)

    raise RuntimeError(f"FAILED_AUDIO_EXTRACTION: {last_err}") from last_err

def cleanup_file(path: Optional[Path]) -> None:
    """Safely remove a temporary downloaded file."""
    if not path:
        return
    try:
        if path.exists():
            os.remove(path)
    except OSError as exc:
        logger.warning("Could not delete temp file %s: %s", path, exc)
