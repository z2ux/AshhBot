"""
ASHH BOT — Discord Media Downloader Bot
Single-file production implementation for Render free-tier hosting.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
import html
import json
import logging
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import tempfile
import time
from typing import Any, Callable
from urllib.parse import urlparse

import aiohttp
from aiohttp import web
import discord
from discord import app_commands
from discord.ext import commands
import yt_dlp

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

try:
    import imageio_ffmpeg
except ImportError:
    imageio_ffmpeg = None


# ---------------------------------------------------------------------------
# Logging Configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("ashh_bot")


# ---------------------------------------------------------------------------
# Constants & Settings
# ---------------------------------------------------------------------------
BOT_NAME = "ASHH BOT"
DEFAULT_PORT = 10000
CONFIG_FILE_PATH = Path(os.environ.get("ASHH_CONFIG_PATH", "config.json"))
MAX_CONCURRENT_DOWNLOADS = int(os.environ.get("ASHH_MAX_CONCURRENT", "5"))
DOWNLOAD_TIMEOUT_SECONDS = int(os.environ.get("ASHH_DOWNLOAD_TIMEOUT", "120"))
MAX_LOCAL_FILESIZE_BYTES = 100 * 1024 * 1024  # 100 MB safety cap for Render free tier
DUPLICATE_COOLDOWN_SECONDS = 15
RATE_LIMIT_MAX_REQUESTS = 3
RATE_LIMIT_WINDOW_SECONDS = 20
DEFAULT_DISCORD_UPLOAD_LIMIT = 10 * 1024 * 1024  # 10 MB safe fallback
PROGRESS_UPDATE_INTERVAL = 1.5  # Seconds between Discord progress embed edits

URL_REGEX = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)

VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v"}
AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".opus", ".wav", ".flac", ".aac"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}

# Known platforms mapped by domain suffix
KNOWN_PLATFORMS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("music.youtube.com",), "YouTube Music"),
    (("youtube.com", "youtu.be"), "YouTube"),
    (("tiktok.com",), "TikTok"),
    (("instagram.com", "instagr.am", "ddinstagram.com"), "Instagram"),
    (("douyin.com", "iesdouyin.com"), "Douyin"),
    (("pinterest.com", "pin.it"), "Pinterest"),
    (("pexels.com",), "Pexels"),
    (("open.spotify.com", "spotify.link"), "Spotify"),
    (("twitter.com", "x.com", "fxtwitter.com", "vxtwitter.com"), "X (Twitter)"),
    (("reddit.com", "redd.it"), "Reddit"),
    (("facebook.com", "fb.watch", "fb.com"), "Facebook"),
    (("soundcloud.com", "on.soundcloud.com"), "SoundCloud"),
    (("vimeo.com",), "Vimeo"),
    (("twitch.tv", "clips.twitch.tv"), "Twitch"),
    (("bilibili.com", "b23.tv"), "Bilibili"),
    (("threads.net",), "Threads"),
    (("snapchat.com",), "Snapchat"),
)


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------
@dataclass
class DownloadResult:
    success: bool
    platform: str
    content_type: str = "Media"
    title: str | None = None
    files: list[Path] = field(default_factory=list)
    direct_url: str | None = None
    oversized: bool = False
    oversized_limit_mb: float = 0.0
    file_size_mb: float = 0.0
    note: str | None = None
    error_reason: str | None = None
    thumbnail_url: str | None = None
    temp_dir: Path | None = None

    def cleanup(self) -> None:
        if self.temp_dir and self.temp_dir.exists():
            shutil.rmtree(self.temp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------
def get_ffmpeg_location() -> str | None:
    """Return path to ffmpeg binary from PATH or imageio-ffmpeg."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    if imageio_ffmpeg is not None:
        try:
            exe = imageio_ffmpeg.get_ffmpeg_exe()
            if exe and os.path.exists(exe):
                return exe
        except Exception as exc:
            logger.warning("Failed to locate imageio-ffmpeg binary: %s", exc)
    return None


def extract_urls(text: str) -> list[str]:
    """Extract cleaned HTTP(S) URLs from message text."""
    raw_urls = URL_REGEX.findall(text or "")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in raw_urls:
        url = raw.rstrip(".,;:!?)>]}'\"")
        parsed = urlparse(url)
        if parsed.scheme in {"http", "https"} and parsed.netloc and url not in seen:
            seen.add(url)
            cleaned.append(url)
    return cleaned


def _domain_matches(netloc: str, candidate: str) -> bool:
    host = netloc.lower().split(":")[0]
    if host == candidate or host.endswith(f".{candidate}"):
        return True
    # Handle country-code Pinterest domains like pinterest.co.uk, pinterest.de
    if candidate == "pinterest.com" and (
        host.startswith("pinterest.") or ".pinterest." in host
    ):
        return True
    return False


def identify_platform(url: str) -> tuple[str, bool]:
    """
    Identify platform name and whether the URL is considered a supported media URL.
    Returns (platform_name, is_supported).
    """
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if not host:
        return ("Unknown", False)

    for domains, name in KNOWN_PLATFORMS:
        if any(_domain_matches(host, d) for d in domains):
            return (name, True)

    # Check if yt-dlp has a dedicated non-generic extractor for this URL
    try:
        for extractor in yt_dlp.extractor.gen_extractors():
            ie_name = getattr(extractor, "IE_NAME", "")
            if ie_name in {"generic", "html5"}:
                continue
            if extractor.suitable(url):
                display = ie_name.split(":")[0].replace("_", " ").title()
                return (display, True)
    except Exception:
        pass

    return ("Unknown", False)


def classify_content_type(files: list[Path], fallback: str = "Media") -> str:
    """Classify downloaded media type from file extensions."""
    if not files:
        return fallback
    exts = {f.suffix.lower() for f in files}
    if exts & VIDEO_EXTS:
        return "Video"
    if exts & AUDIO_EXTS:
        return "Audio"
    if exts & IMAGE_EXTS:
        return "Image" if len(files) == 1 else f"Images ({len(files)})"
    return fallback


def build_progress_bar(percent: float, length: int = 12) -> str:
    """Render a sleek unicode progress bar."""
    clamped = max(0.0, min(100.0, percent))
    filled = int(round((clamped / 100.0) * length))
    return "█" * filled + "░" * (length - filled)


def build_progress_embed(
    requester: discord.abc.User,
    platform: str,
    stage: str,
    percent: float = 0.0,
    downloaded_bytes: int = 0,
    total_bytes: int = 0,
    speed_bps: float | None = None,
    eta_seconds: int | None = None,
) -> discord.Embed:
    """Build a live-updating download progress embed."""
    bar = build_progress_bar(percent)
    lines = [f"`[{bar}]` **{percent:.1f}%**"]

    if total_bytes > 0:
        dl_mb = downloaded_bytes / (1024 * 1024)
        tot_mb = total_bytes / (1024 * 1024)
        lines.append(f"📦 **Size:** `{dl_mb:.1f} MB / {tot_mb:.1f} MB`")
    elif downloaded_bytes > 0:
        dl_mb = downloaded_bytes / (1024 * 1024)
        lines.append(f"📦 **Downloaded:** `{dl_mb:.1f} MB`")

    stats: list[str] = []
    if speed_bps and speed_bps > 0:
        speed_mb = speed_bps / (1024 * 1024)
        stats.append(f"⚡ `{speed_mb:.2f} MB/s`")
    if eta_seconds is not None and eta_seconds >= 0:
        stats.append(f"⏳ `ETA {eta_seconds}s`")
    if stats:
        lines.append(" • ".join(stats))

    embed = discord.Embed(
        title=f"{BOT_NAME} — {stage}",
        description="\n".join(lines),
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Requested by", value=requester.mention, inline=True)
    embed.add_field(name="Platform", value=platform, inline=True)
    embed.set_footer(text=f"{BOT_NAME} • Live Download Progress")
    return embed


def format_yt_dlp_error(exc: Exception) -> str:
    """Convert raw yt-dlp exceptions into honest, user-friendly explanations."""
    msg = str(exc).lower()
    if "drm" in msg:
        return "This content is DRM-protected and cannot be downloaded."
    if any(k in msg for k in ("private", "sign in", "login", "cookies", "401", "403")):
        return (
            "This content is private, age-restricted, or requires platform authentication."
        )
    if any(k in msg for k in ("unavailable", "not available", "404", "deleted", "removed")):
        return "This content is unavailable, deleted, or region-restricted."
    if "file is larger than max-filesize" in msg:
        return "The media file exceeds the server's temporary processing size limit."
    if "timed out" in msg or "timeout" in msg:
        return "The download timed out while fetching media from the source."
    return "Unable to extract media from this link. The platform may have blocked or changed access."


# ---------------------------------------------------------------------------
# Persistent Configuration Store
# ---------------------------------------------------------------------------
class ConfigStore:
    """Thread/async-safe JSON configuration store for guild downloader channels."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = asyncio.Lock()
        self._channels: dict[str, int] = {}
        self._load_initial()

    def _load_initial(self) -> None:
        # 1. Load from local JSON file if present
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for gid, cid in data.get("channels", data).items():
                        if str(gid).isdigit() and str(cid).isdigit():
                            self._channels[str(gid)] = int(cid)
                logger.info(
                    "Loaded %d configured guild channel(s) from %s.",
                    len(self._channels),
                    self.path,
                )
            except Exception as exc:
                logger.error("Failed to read config file %s: %s", self.path, exc)

        # 2. Overlay optional environment variable (helps persist across Render redeploys)
        env_map = os.environ.get("ASHH_CHANNEL_CONFIG", "").strip()
        if env_map:
            try:
                parsed = json.loads(env_map)
                if isinstance(parsed, dict):
                    for gid, cid in parsed.items():
                        if str(gid).isdigit() and str(cid).isdigit():
                            self._channels[str(gid)] = int(cid)
                    logger.info("Applied ASHH_CHANNEL_CONFIG environment overrides.")
            except Exception as exc:
                logger.warning("Invalid ASHH_CHANNEL_CONFIG JSON: %s", exc)

    async def set_channel(self, guild_id: int, channel_id: int) -> None:
        async with self._lock:
            self._channels[str(guild_id)] = int(channel_id)
            await asyncio.to_thread(self._write_atomic)

    def get_channel(self, guild_id: int) -> int | None:
        return self._channels.get(str(guild_id))

    def _write_atomic(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(".tmp")
        payload = {"channels": self._channels}
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.path)


# ---------------------------------------------------------------------------
# Media Extraction Backend
# ---------------------------------------------------------------------------
class MediaDownloader:
    """Handles genuine media extraction via yt-dlp, gallery-dl, and aiohttp."""

    def __init__(self, http_session: aiohttp.ClientSession) -> None:
        self.http_session = http_session
        self.ffmpeg_path = get_ffmpeg_location()
        if self.ffmpeg_path:
            logger.info("FFmpeg detected at: %s", self.ffmpeg_path)
        else:
            logger.warning("FFmpeg not found; some merged high-res streams may fall back.")

    async def download(
        self,
        url: str,
        platform: str,
        upload_limit_bytes: int,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> DownloadResult:
        temp_dir = Path(tempfile.mkdtemp(prefix="ashh_"))
        try:
            if platform == "Spotify":
                result = await self._handle_spotify(url, temp_dir, upload_limit_bytes)
                result.temp_dir = temp_dir
                return result

            # Primary extraction with yt-dlp (single-pass for maximum speed)
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    self._download_with_ytdlp,
                    url,
                    platform,
                    temp_dir,
                    upload_limit_bytes,
                    progress_callback,
                ),
                timeout=DOWNLOAD_TIMEOUT_SECONDS,
            )
            result.temp_dir = temp_dir

            if result.success or result.oversized:
                return result

            # Fallback to gallery-dl for image posts, carousels, Pinterest, Pexels, etc.
            if platform in {"Instagram", "Pinterest", "Pexels", "TikTok", "X (Twitter)", "Reddit"} or (
                result.error_reason and "unsupported" in result.error_reason.lower()
            ):
                if progress_callback:
                    progress_callback({"stage": "Extracting Gallery..."})
                gdl_result = await self._download_with_gallery_dl(
                    url, platform, temp_dir, upload_limit_bytes
                )
                gdl_result.temp_dir = temp_dir
                if gdl_result.success or gdl_result.oversized:
                    return gdl_result
                if gdl_result.error_reason and not result.error_reason:
                    return gdl_result

            return result
        except asyncio.TimeoutError:
            shutil.rmtree(temp_dir, ignore_errors=True)
            return DownloadResult(
                success=False,
                platform=platform,
                error_reason=f"Download timed out after {DOWNLOAD_TIMEOUT_SECONDS} seconds.",
            )
        except Exception as exc:
            logger.exception("Unexpected download failure for %s", url)
            shutil.rmtree(temp_dir, ignore_errors=True)
            return DownloadResult(
                success=False,
                platform=platform,
                error_reason=f"Unexpected extraction error: {exc}",
            )

    def _download_with_ytdlp(
        self,
        url: str,
        platform: str,
        temp_dir: Path,
        upload_limit_bytes: int,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> DownloadResult:
        outtmpl = str(temp_dir / "%(id).60s.%(ext)s")
        is_audio_platform = platform == "YouTube Music"

        def _hook(d: dict[str, Any]) -> None:
            if not progress_callback:
                return
            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                percent = (downloaded / total * 100.0) if total > 0 else 0.0
                progress_callback(
                    {
                        "stage": "Downloading Media...",
                        "percent": percent,
                        "downloaded": downloaded,
                        "total": total,
                        "speed": d.get("speed"),
                        "eta": d.get("eta"),
                    }
                )
            elif status == "finished":
                progress_callback(
                    {
                        "stage": "Finalizing & Merging...",
                        "percent": 100.0,
                        "downloaded": d.get("total_bytes") or 0,
                        "total": d.get("total_bytes") or 0,
                    }
                )

        ydl_opts: dict[str, Any] = {
            "outtmpl": outtmpl,
            "noplaylist": True,
            "max_filesize": MAX_LOCAL_FILESIZE_BYTES,
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 15,
            "retries": 2,
            "concurrent_fragment_downloads": 4,
            "http_chunk_size": 10485760,
            "cachedir": False,
            "restrictfilenames": True,
            "nocheckcertificate": False,
            "progress_hooks": [_hook],
        }

        if self.ffmpeg_path:
            ydl_opts["ffmpeg_location"] = self.ffmpeg_path

        if is_audio_platform:
            ydl_opts["format"] = "bestaudio/best"
            if self.ffmpeg_path:
                ydl_opts["postprocessors"] = [
                    {
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": "mp3",
                        "preferredquality": "192",
                    }
                ]
        else:
            if self.ffmpeg_path:
                ydl_opts["format"] = (
                    "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
                )
                ydl_opts["merge_output_format"] = "mp4"
            else:
                ydl_opts["format"] = "best[ext=mp4]/best"

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if info is None:
                    return DownloadResult(
                        success=False,
                        platform=platform,
                        error_reason="No media metadata was returned by the source.",
                    )

                if "entries" in info and info["entries"]:
                    entries = [e for e in info["entries"] if e]
                    if not entries:
                        return DownloadResult(
                            success=False,
                            platform=platform,
                            error_reason="The playlist or collection is empty or unavailable.",
                        )
                    info = entries[0]

                title = info.get("title")
                direct_url = self._pick_direct_url(info)
                files = self._collect_files(temp_dir)
                if not files:
                    return DownloadResult(
                        success=False,
                        platform=platform,
                        title=title,
                        error_reason="Media extraction completed but no downloadable file was produced.",
                    )

                total_bytes = sum(f.stat().st_size for f in files)
                content_type = classify_content_type(
                    files, "Audio" if is_audio_platform else "Video"
                )

                if total_bytes > upload_limit_bytes:
                    return DownloadResult(
                        success=False,
                        platform=platform,
                        content_type=content_type,
                        title=title,
                        direct_url=direct_url,
                        oversized=True,
                        oversized_limit_mb=upload_limit_bytes / (1024 * 1024),
                        file_size_mb=total_bytes / (1024 * 1024),
                    )

                return DownloadResult(
                    success=True,
                    platform=platform,
                    content_type=content_type,
                    title=title,
                    files=files,
                    direct_url=direct_url,
                )
        except yt_dlp.utils.DownloadError as exc:
            err_msg = str(exc)
            if "unsupported url" in err_msg.lower() or "no video formats" in err_msg.lower():
                return DownloadResult(
                    success=False,
                    platform=platform,
                    error_reason="Unsupported URL or image-only post.",
                )
            return DownloadResult(
                success=False,
                platform=platform,
                error_reason=format_yt_dlp_error(exc),
            )

    async def _download_with_gallery_dl(
        self,
        url: str,
        platform: str,
        temp_dir: Path,
        upload_limit_bytes: int,
    ) -> DownloadResult:
        """Run gallery-dl in a subprocess for image galleries, Pinterest, Pexels, etc."""
        cmd = [
            sys.executable,
            "-m",
            "gallery_dl",
            "--dest",
            str(temp_dir),
            "--range",
            "1-5",
            "--no-mtime",
            "--quiet",
            url,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr_bytes = await asyncio.wait_for(
                    proc.communicate(), timeout=DOWNLOAD_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return DownloadResult(
                    success=False,
                    platform=platform,
                    error_reason="Gallery download timed out.",
                )

            files = self._collect_files(temp_dir)
            if not files:
                stderr_text = stderr_bytes.decode("utf-8", errors="ignore").strip()
                reason = (
                    "This post may be private, require login, or contain no downloadable media."
                )
                if "404" in stderr_text:
                    reason = "The requested post was not found or has been deleted."
                elif "403" in stderr_text or "401" in stderr_text:
                    reason = "Access denied by the platform (private or login-required)."
                return DownloadResult(
                    success=False,
                    platform=platform,
                    error_reason=reason,
                )

            # Respect Discord max 10 attachments & upload size limit
            selected_files: list[Path] = []
            running_size = 0
            for f in files[:10]:
                sz = f.stat().st_size
                if running_size + sz <= upload_limit_bytes:
                    selected_files.append(f)
                    running_size += sz

            if not selected_files:
                total_mb = sum(f.stat().st_size for f in files) / (1024 * 1024)
                return DownloadResult(
                    success=False,
                    platform=platform,
                    content_type=classify_content_type(files),
                    oversized=True,
                    oversized_limit_mb=upload_limit_bytes / (1024 * 1024),
                    file_size_mb=total_mb,
                )

            return DownloadResult(
                success=True,
                platform=platform,
                content_type=classify_content_type(selected_files),
                files=selected_files,
            )
        except Exception as exc:
            logger.warning("gallery-dl execution error for %s: %s", url, exc)
            return DownloadResult(
                success=False,
                platform=platform,
                error_reason="Failed to extract media from this link.",
            )

    async def _handle_spotify(
        self, url: str, temp_dir: Path, upload_limit_bytes: int
    ) -> DownloadResult:
        """
        Legally & honestly handle Spotify links:
        Fetch public metadata via oEmbed/OpenGraph and download 30s preview audio if provided.
        Never attempt DRM bypass.
        """
        title: str | None = None
        thumbnail_url: str | None = None
        preview_url: str | None = None

        try:
            oembed_url = f"https://open.spotify.com/oembed?url={url}"
            async with self.http_session.get(
                oembed_url, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    title = data.get("title")
                    thumbnail_url = data.get("thumbnail_url")
        except Exception as exc:
            logger.debug("Spotify oEmbed fetch failed: %s", exc)

        # Check public page OpenGraph tags for an official 30s preview URL
        try:
            headers = {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                )
            }
            async with self.http_session.get(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status == 200:
                    page = await resp.text(errors="ignore")
                    og_audio = re.search(
                        r'<meta[^>]+property=["\']og:audio["\'][^>]+content=["\']([^"\']+)["\']',
                        page,
                        re.IGNORECASE,
                    )
                    if og_audio:
                        preview_url = html.unescape(og_audio.group(1))
                    if not title:
                        og_title = re.search(
                            r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
                            page,
                            re.IGNORECASE,
                        )
                        if og_title:
                            title = html.unescape(og_title.group(1))
        except Exception as exc:
            logger.debug("Spotify page metadata fetch failed: %s", exc)

        if preview_url:
            try:
                preview_path = temp_dir / "spotify_preview.mp3"
                async with self.http_session.get(
                    preview_url, timeout=aiohttp.ClientTimeout(total=20)
                ) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        if 0 < len(data) <= upload_limit_bytes:
                            preview_path.write_bytes(data)
                            return DownloadResult(
                                success=True,
                                platform="Spotify",
                                content_type="Audio (30s Official Preview)",
                                title=title,
                                files=[preview_path],
                                thumbnail_url=thumbnail_url,
                                note=(
                                    "Full Spotify streams are DRM-protected and cannot be downloaded. "
                                    "Attached is the official 30-second public preview."
                                ),
                            )
            except Exception as exc:
                logger.debug("Spotify preview download failed: %s", exc)

        if title:
            return DownloadResult(
                success=False,
                platform="Spotify",
                title=title,
                thumbnail_url=thumbnail_url,
                error_reason=(
                    f"Spotify track **{title}** is DRM-protected, and no public preview audio "
                    "is available for this link. ASHH BOT does not bypass DRM."
                ),
            )

        return DownloadResult(
            success=False,
            platform="Spotify",
            error_reason=(
                "Full Spotify tracks and playlists are DRM-protected and cannot be downloaded. "
                "ASHH BOT does not bypass DRM or access restrictions."
            ),
        )

    @staticmethod
    def _pick_direct_url(info: dict[str, Any] | None) -> str | None:
        if not info:
            return None
        if info.get("url") and str(info["url"]).startswith("http"):
            return str(info["url"])
        formats = info.get("formats") or []
        for fmt in reversed(formats):
            f_url = fmt.get("url")
            if f_url and str(f_url).startswith("http"):
                return str(f_url)
        return None

    @staticmethod
    def _collect_files(directory: Path) -> list[Path]:
        if not directory.exists():
            return []
        files = [
            p
            for p in directory.rglob("*")
            if p.is_file()
            and not p.name.endswith((".part", ".ytdl", ".tmp", ".json"))
            and p.stat().st_size > 0
        ]
        files.sort(key=lambda p: p.name)
        return files


# ---------------------------------------------------------------------------
# Discord UI Views
# ---------------------------------------------------------------------------
class SetupChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, author_id: int, config_store: ConfigStore) -> None:
        super().__init__(
            placeholder="Select the official downloader text channel...",
            min_values=1,
            max_values=1,
            channel_types=[discord.ChannelType.text],
        )
        self.author_id = author_id
        self.config_store = config_store

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Only the administrator who ran `/setup` can use this selector.",
                ephemeral=True,
            )
            return

        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "This action can only be performed inside a server.",
                ephemeral=True,
            )
            return

        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(
                "Administrator permissions are required to complete setup.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        selected = self.values[0]
        channel = interaction.guild.get_channel(selected.id)
        await self.config_store.set_channel(interaction.guild.id, selected.id)

        # Verify bot permissions in the selected channel
        missing_perms: list[str] = []
        if isinstance(channel, discord.TextChannel) and interaction.guild.me:
            perms = channel.permissions_for(interaction.guild.me)
            checks = {
                "View Channel": perms.view_channel,
                "Send Messages": perms.send_messages,
                "Manage Messages": perms.manage_messages,
                "Attach Files": perms.attach_files,
                "Embed Links": perms.embed_links,
                "Read Message History": perms.read_message_history,
            }
            missing_perms = [name for name, ok in checks.items() if not ok]

        embed = discord.Embed(
            title=f"{BOT_NAME} — Setup Complete",
            description=(
                f"The official downloader channel has been set to {selected.mention}.\n\n"
                "Members can now post supported media links in that channel. "
                "Non-URL messages from regular members will be automatically removed to keep the channel clean."
            ),
            color=discord.Color.green(),
        )
        embed.add_field(name="Configured Channel", value=selected.mention, inline=True)
        embed.add_field(name="Configured By", value=interaction.user.mention, inline=True)

        if missing_perms:
            embed.add_field(
                name="⚠️ Missing Bot Permissions",
                value=(
                    "Please grant the following permissions in that channel:\n"
                    + ", ".join(f"`{p}`" for p in missing_perms)
                ),
                inline=False,
            )

        embed.set_footer(text=f"{BOT_NAME} • Configuration Saved")

        if self.view:
            for item in self.view.children:
                if isinstance(item, (discord.ui.ChannelSelect, discord.ui.Button)):
                    item.disabled = True
            self.view.stop()

        await interaction.edit_original_response(embed=embed, view=self.view)


class SetupView(discord.ui.View):
    def __init__(self, author_id: int, config_store: ConfigStore) -> None:
        super().__init__(timeout=120)
        self.message: discord.Message | None = None
        self.add_item(SetupChannelSelect(author_id, config_store))

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.ChannelSelect, discord.ui.Button)):
                item.disabled = True
        if self.message:
            try:
                embed = discord.Embed(
                    title=f"{BOT_NAME} — Setup Timed Out",
                    description="No channel was selected within 2 minutes. Run `/setup` again when ready.",
                    color=discord.Color.orange(),
                )
                await self.message.edit(embed=embed, view=self)
            except discord.HTTPException:
                pass


# ---------------------------------------------------------------------------
# Bot Core
# ---------------------------------------------------------------------------
class AshhBot(commands.Bot):
    def __init__(
        self, config_store: ConfigStore, *, message_content_intent: bool = True
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = message_content_intent
        intents.guilds = True
        intents.messages = True

        super().__init__(command_prefix="!", intents=intents, help_command=None)
        self.config_store = config_store
        self.http_session: aiohttp.ClientSession | None = None
        self.downloader: MediaDownloader | None = None
        self.download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
        self.start_time = time.monotonic()

        # Duplicate & rate-limit tracking
        self._active_urls: set[tuple[int, str]] = set()
        self._recent_urls: dict[tuple[int, str], float] = {}
        self._user_requests: dict[int, list[float]] = defaultdict(list)
        self._commands_synced = False

    async def setup_hook(self) -> None:
        self.http_session = aiohttp.ClientSession()
        self.downloader = MediaDownloader(self.http_session)
        self._register_commands()
        if not self._commands_synced:
            synced = await self.tree.sync()
            self._commands_synced = True
            logger.info("Synced %d slash command(s).", len(synced))

    async def close(self) -> None:
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()

    async def on_ready(self) -> None:
        if self.user:
            logger.info("Logged in as %s (ID: %s)", self.user, self.user.id)
        await self.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching, name="for media links | /help"
            )
        )

    def _register_commands(self) -> None:
        @self.tree.error
        async def on_app_command_error(
            interaction: discord.Interaction, error: app_commands.AppCommandError
        ) -> None:
            logger.exception("Slash command error: %s", error)
            msg = "An unexpected error occurred while running this command."
            if isinstance(error, app_commands.MissingPermissions):
                msg = "You do not have permission to run this command."
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(msg, ephemeral=True)
                else:
                    await interaction.response.send_message(msg, ephemeral=True)
            except discord.HTTPException:
                pass

        @self.tree.command(
            name="setup",
            description="Configure the official ASHH BOT downloader channel (Admin only).",
        )
        @app_commands.guild_only()
        @app_commands.default_permissions(administrator=True)
        async def setup_command(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            if not interaction.guild or not isinstance(interaction.user, discord.Member):
                await interaction.followup.send(
                    "This command can only be used inside a Discord server.",
                    ephemeral=True,
                )
                return

            if not interaction.user.guild_permissions.administrator:
                embed = discord.Embed(
                    title=f"{BOT_NAME} — Permission Denied",
                    description="Only server **Administrators** can run `/setup`.",
                    color=discord.Color.red(),
                )
                await interaction.followup.send(embed=embed, ephemeral=True)
                return

            current_cid = self.config_store.get_channel(interaction.guild.id)
            current_text = f"<#{current_cid}>" if current_cid else "Not configured yet"

            embed = discord.Embed(
                title=f"{BOT_NAME} — Downloader Channel Setup",
                description=(
                    "Select a text channel below to designate it as the official **ASHH BOT** downloader channel.\n\n"
                    f"**Current Channel:** {current_text}\n\n"
                    "Once selected, ASHH BOT will monitor that channel, download supported media links, "
                    "and automatically keep the channel clean."
                ),
                color=discord.Color.blurple(),
            )
            embed.set_footer(text=f"{BOT_NAME} • Admin Configuration")
            if not self.intents.message_content:
                embed.add_field(
                    name="⚠️ Action Required: Enable Message Content Intent",
                    value=(
                        "Your bot is currently running in **fallback mode** because **Message Content Intent** "
                        "is disabled in the Discord Developer Portal.\n"
                        "Go to **Discord Developer Portal → Bot → Privileged Gateway Intents → Enable `Message Content Intent` → Save Changes**, "
                        "then restart the service on Render so the bot can read links automatically without `@mention`."
                    ),
                    inline=False,
                )

            view = SetupView(interaction.user.id, self.config_store)
            msg = await interaction.followup.send(embed=embed, view=view, ephemeral=True, wait=True)
            view.message = msg

        @self.tree.command(
            name="help",
            description="Learn how ASHH BOT works, supported platforms, and usage guidelines.",
        )
        async def help_command(interaction: discord.Interaction) -> None:
            await interaction.response.defer(ephemeral=True)
            embed = discord.Embed(
                title=f"{BOT_NAME} — Help & Documentation",
                description=(
                    "ASHH BOT is an automated Discord media downloader that extracts and delivers "
                    "videos, images, and audio directly inside your designated downloader channel."
                ),
                color=discord.Color.blurple(),
            )
            embed.add_field(
                name="⚙️ Setup Instructions",
                value=(
                    "1. A server **Administrator** runs `/setup`.\n"
                    "2. Select the dedicated text channel from the dropdown.\n"
                    "3. Ensure ASHH BOT has `View Channel`, `Send Messages`, `Manage Messages`, "
                    "`Attach Files`, and `Embed Links` permissions in that channel."
                ),
                inline=False,
            )
            embed.add_field(
                name="📥 How to Use",
                value=(
                    "• Paste a supported media URL into the configured downloader channel.\n"
                    "• ASHH BOT detects the link, downloads the media, uploads it, mentions you, "
                    "and removes your original link message.\n"
                    "• Regular chat messages without supported URLs are automatically deleted to keep the channel clean."
                ),
                inline=False,
            )
            embed.add_field(
                name="🌐 Supported Platforms",
                value=(
                    "TikTok • YouTube • YouTube Music • Instagram • Douyin • Pinterest • Pexels • "
                    "Spotify (metadata & 30s public previews) • X/Twitter • Reddit • SoundCloud • and other open-source supported sites."
                ),
                inline=False,
            )
            embed.add_field(
                name="⚠️ Important Limitations",
                value=(
                    "• **File Size:** Files exceeding Discord's server upload limit cannot be attached; "
                    "a direct download link will be provided when available.\n"
                    "• **DRM & Private Content:** Private, login-gated, deleted, or DRM-protected content "
                    "(such as full Spotify streams) cannot be downloaded.\n"
                    "• **Platform Changes:** Extraction relies on open-source tools and may vary if a platform updates its protections."
                ),
                inline=False,
            )
            embed.set_footer(text=f"{BOT_NAME} • Slash Commands: /setup, /help")
            await interaction.followup.send(embed=embed, ephemeral=True)

    def _is_rate_limited(self, user_id: int) -> bool:
        now = time.monotonic()
        timestamps = [
            t for t in self._user_requests[user_id] if now - t < RATE_LIMIT_WINDOW_SECONDS
        ]
        self._user_requests[user_id] = timestamps
        if len(timestamps) >= RATE_LIMIT_MAX_REQUESTS:
            return True
        timestamps.append(now)
        return False

    def _is_duplicate_url(self, channel_id: int, url: str) -> bool:
        key = (channel_id, url)
        now = time.monotonic()
        # Clean expired entries
        expired = [
            k for k, ts in self._recent_urls.items() if now - ts > DUPLICATE_COOLDOWN_SECONDS
        ]
        for k in expired:
            self._recent_urls.pop(k, None)

        if key in self._active_urls or key in self._recent_urls:
            return True
        return False

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return

        configured_channel_id = self.config_store.get_channel(message.guild.id)
        if not configured_channel_id or message.channel.id != configured_channel_id:
            return

        is_admin = (
            isinstance(message.author, discord.Member)
            and message.author.guild_permissions.administrator
        )

        # If Message Content Intent is disabled, Discord sends empty content unless @mentioned
        if not self.intents.message_content and not message.content:
            return

        urls = extract_urls(message.content)
        supported_items: list[tuple[str, str]] = []
        for url in urls:
            platform, is_supported = identify_platform(url)
            if is_supported:
                supported_items.append((url, platform))

        # No supported URL found
        if not supported_items:
            if not is_admin:
                await self._safe_delete(message)
            return

        # Process the first supported URL in the message
        target_url, platform = supported_items[0]

        if self._is_duplicate_url(message.channel.id, target_url):
            await self._safe_delete(message)
            return

        if not is_admin and self._is_rate_limited(message.author.id):
            await self._safe_delete(message)
            try:
                warn_embed = discord.Embed(
                    title=f"{BOT_NAME} — Slow Down",
                    description=(
                        f"{message.author.mention}, you are sending links too quickly. "
                        "Please wait a few seconds before submitting another request."
                    ),
                    color=discord.Color.orange(),
                )
                await message.channel.send(embed=warn_embed, delete_after=8)
            except discord.HTTPException:
                pass
            return

        # Mark active immediately and launch concurrent task
        key = (message.channel.id, target_url)
        self._active_urls.add(key)
        asyncio.create_task(self._process_download_task(message, target_url, platform, key))

    async def _process_download_task(
        self,
        message: discord.Message,
        url: str,
        platform: str,
        dedup_key: tuple[int, str],
    ) -> None:
        result: DownloadResult | None = None
        progress_msg: discord.Message | None = None
        loop = asyncio.get_running_loop()
        last_update = 0.0

        try:
            init_embed = build_progress_embed(
                message.author, platform, stage="Extracting Media...", percent=0.0
            )
            try:
                progress_msg = await message.channel.send(embed=init_embed)
            except discord.HTTPException:
                progress_msg = None

            def _on_progress(data: dict[str, Any]) -> None:
                nonlocal last_update
                if not progress_msg:
                    return
                now = time.monotonic()
                stage = data.get("stage", "Downloading Media...")
                is_stage_change = stage != "Downloading Media..."
                if not is_stage_change and (now - last_update) < PROGRESS_UPDATE_INTERVAL:
                    return
                last_update = now

                embed = build_progress_embed(
                    requester=message.author,
                    platform=platform,
                    stage=stage,
                    percent=float(data.get("percent", 0.0)),
                    downloaded_bytes=int(data.get("downloaded", 0)),
                    total_bytes=int(data.get("total", 0)),
                    speed_bps=data.get("speed"),
                    eta_seconds=data.get("eta"),
                )

                async def _edit() -> None:
                    try:
                        await progress_msg.edit(embed=embed)
                    except discord.HTTPException:
                        pass

                asyncio.run_coroutine_threadsafe(_edit(), loop)

            async with self.download_semaphore:
                if not self.downloader:
                    return
                upload_limit = (
                    message.guild.filesize_limit
                    if message.guild
                    else DEFAULT_DISCORD_UPLOAD_LIMIT
                )
                result = await self.downloader.download(
                    url, platform, upload_limit, progress_callback=_on_progress
                )

            if progress_msg and result.success:
                try:
                    up_embed = build_progress_embed(
                        message.author,
                        platform,
                        stage="Uploading to Discord...",
                        percent=100.0,
                    )
                    await progress_msg.edit(embed=up_embed)
                except discord.HTTPException:
                    pass

            await self._send_result_message(message, result)
        except Exception as exc:
            logger.exception("Error processing download task for %s: %s", url, exc)
            await self._send_error_embed(
                message,
                platform,
                "An unexpected internal error occurred while processing your link.",
            )
        finally:
            self._active_urls.discard(dedup_key)
            self._recent_urls[dedup_key] = time.monotonic()
            if progress_msg:
                await self._safe_delete(progress_msg)
            await self._safe_delete(message)
            if result:
                result.cleanup()

    async def _send_result_message(
        self, message: discord.Message, result: DownloadResult
    ) -> None:
        if result.success and result.files:
            embed = discord.Embed(
                title=f"{BOT_NAME} — Download Complete",
                description=result.note or "Here is the content from your submitted link.",
                color=discord.Color.green(),
            )
            embed.add_field(
                name="Requested by", value=message.author.mention, inline=True
            )
            embed.add_field(name="Platform", value=result.platform, inline=True)
            embed.add_field(
                name="Status", value="Successfully Downloaded", inline=True
            )
            embed.add_field(name="Content", value=result.content_type, inline=True)
            if result.title:
                embed.add_field(
                    name="Title",
                    value=result.title[:256],
                    inline=False,
                )
            if result.thumbnail_url:
                embed.set_thumbnail(url=result.thumbnail_url)
            embed.set_footer(text=f"{BOT_NAME} • Automated Media Delivery")

            discord_files = [discord.File(str(p), filename=p.name) for p in result.files]
            try:
                await message.channel.send(
                    content=message.author.mention,
                    embed=embed,
                    files=discord_files,
                )
            except discord.HTTPException as exc:
                logger.warning("Discord upload failed: %s", exc)
                await self._send_error_embed(
                    message,
                    result.platform,
                    "Discord rejected the file upload (it may exceed the server's attachment limit).",
                    direct_url=result.direct_url,
                )
            return

        if result.oversized:
            embed = discord.Embed(
                title=f"{BOT_NAME} — File Too Large for Discord",
                description=(
                    f"The extracted **{result.content_type.lower()}** is approximately "
                    f"**{result.file_size_mb:.1f} MB**, which exceeds this server's "
                    f"**{result.oversized_limit_mb:.1f} MB** upload limit."
                ),
                color=discord.Color.orange(),
            )
            embed.add_field(
                name="Requested by", value=message.author.mention, inline=True
            )
            embed.add_field(name="Platform", value=result.platform, inline=True)
            embed.add_field(name="Status", value="File Too Large", inline=True)
            if result.direct_url:
                embed.add_field(
                    name="Direct Download Link",
                    value=f"[Click here to download directly]({result.direct_url})",
                    inline=False,
                )
            else:
                embed.add_field(
                    name="Direct Link Unavailable",
                    value="No standalone direct download URL was provided by the source.",
                    inline=False,
                )
            embed.set_footer(text=f"{BOT_NAME} • Upload Limit Protection")
            await message.channel.send(content=message.author.mention, embed=embed)
            return

        await self._send_error_embed(
            message,
            result.platform,
            result.error_reason or "Failed to download media from the submitted link.",
            thumbnail_url=result.thumbnail_url,
        )

    async def _send_error_embed(
        self,
        message: discord.Message,
        platform: str,
        reason: str,
        direct_url: str | None = None,
        thumbnail_url: str | None = None,
    ) -> None:
        embed = discord.Embed(
            title=f"{BOT_NAME} — Download Failed",
            description=reason,
            color=discord.Color.red(),
        )
        embed.add_field(name="Requested by", value=message.author.mention, inline=True)
        embed.add_field(name="Platform", value=platform, inline=True)
        embed.add_field(name="Status", value="Failed", inline=True)
        if direct_url:
            embed.add_field(
                name="Direct Link",
                value=f"[Open Source Media]({direct_url})",
                inline=False,
            )
        if thumbnail_url:
            embed.set_thumbnail(url=thumbnail_url)
        embed.set_footer(text=f"{BOT_NAME} • Error Report")
        try:
            await message.channel.send(content=message.author.mention, embed=embed)
        except discord.HTTPException as exc:
            logger.warning("Failed to send error embed: %s", exc)

    @staticmethod
    async def _safe_delete(message: discord.Message) -> None:
        try:
            await message.delete()
        except (discord.NotFound, discord.Forbidden):
            pass
        except discord.HTTPException as exc:
            logger.debug("Could not delete message %s: %s", message.id, exc)


# ---------------------------------------------------------------------------
# Lightweight HTTP Health-Check Server (Render + UptimeRobot)
# ---------------------------------------------------------------------------
async def start_health_server(bot: AshhBot) -> web.AppRunner:
    async def health_handler(_: web.Request) -> web.Response:
        uptime = int(time.monotonic() - bot.start_time)
        payload = {
            "status": "ok",
            "service": BOT_NAME,
            "discord_ready": bot.is_ready(),
            "uptime_seconds": uptime,
        }
        return web.json_response(payload, status=200)

    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()

    port = int(os.environ.get("PORT", DEFAULT_PORT))
    site = web.TCPSite(runner, host="0.0.0.0", port=port)
    await site.start()
    logger.info("Health-check HTTP server listening on 0.0.0.0:%d", port)
    return runner


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
async def async_main() -> None:
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        logger.critical(
            "DISCORD_TOKEN environment variable is missing. "
            "Set DISCORD_TOKEN before starting ASHH BOT."
        )
        raise SystemExit(1)

    config_store = ConfigStore(CONFIG_FILE_PATH)
    bot = AshhBot(config_store)
    health_runner = await start_health_server(bot)

    stop_event = asyncio.Event()

    def _signal_handler() -> None:
        logger.info("Shutdown signal received.")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except NotImplementedError:
            # Windows event loops do not support add_signal_handler
            pass

    try:
        synced_once = False
        use_message_content = True
        while not stop_event.is_set():
            bot._commands_synced = synced_once
            try:
                async with bot:
                    bot_task = asyncio.create_task(bot.start(token, reconnect=True))
                    stop_task = asyncio.create_task(stop_event.wait())
                    done, pending = await asyncio.wait(
                        {bot_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in pending:
                        task.cancel()
                    for task in done:
                        if task is bot_task and not task.cancelled():
                            exc = task.exception()
                            if exc:
                                raise exc
                break
            except discord.PrivilegedIntentsRequired:
                synced_once = True
                if use_message_content:
                    use_message_content = False
                    logger.critical(
                        "MESSAGE CONTENT INTENT IS DISABLED in Discord Developer Portal! "
                        "Starting in fallback mode so /setup and /help work immediately. "
                        "To enable automatic URL detection without @mentioning the bot: "
                        "Discord Developer Portal -> Bot -> Privileged Gateway Intents -> "
                        "Enable 'Message Content Intent' -> Save Changes, then restart Render."
                    )
                    bot = AshhBot(config_store, message_content_intent=False)
                    continue
                raise
    finally:
        logger.info("Shutting down HTTP health server...")
        await health_runner.cleanup()
        logger.info("ASHH BOT shutdown complete.")


if __name__ == "__main__":
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        logger.info("ASHH BOT stopped by user.")
