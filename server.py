#!/usr/bin/env python3
"""
Nuvio Local Provider — API server

Role:
 1. Receives requests from the Nuvio provider (TMDB ID, movie or series, season/episode)
 2. Passes the TMDB ID to the downloader, which resolves the source
 3. Immediately publishes the captured HLS stream, or downloads a file when
    direct mode is disabled
 4. Proxies HLS playlists/segments and serves mp4/mkv files over HTTP
    (Range supported, so seeking works)
 5. Serves /manifest.json and /providers/localserver.js generated from config.json

Run:  python server.py
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import importlib
import json
import logging
import os
import re
import socket
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlsplit

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

import addon as addon_module
from configuration import (
    BASE_DIR,
    LIBRARY_PATH,
    PROVIDER_PLUGIN_TEMPLATE,
    PROVIDER_TEMPLATE,
    load_config,
)
from downloader import (
    hls_header_sets,
    hls_master_variants,
    is_hls_media_playlist,
    is_safe_hls_url,
)
from metadata import tmdb_lookup, tmdb_lookup_by_imdb
from providers import build_providers, known_provider_ids, provider_name
from providers.base import ResolvedContent

cfg = load_config()

os.chdir(BASE_DIR)  # Relative paths start from the project directory

DOWNLOAD_DIR = (BASE_DIR / cfg["download_dir"]).resolve()
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
VIDEO_EXTS = {e.lower() for e in cfg["video_extensions"]}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Avoid recording expiring CDN signatures in routine HTTP logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("nuvio-local")


def _safe_access_path(raw_path: str) -> str:
    parts = urlsplit(raw_path)
    path = parts.path
    segments = path.split("/")
    if len(segments) >= 4 and segments[1] == "hls":
        path = f"/hls/{segments[2]}/<resource>"
    elif len(segments) >= 5 and segments[1] == "play" and segments[2] in ("hls", "download"):
        path = f"/play/{segments[2]}/{segments[3]}/<token>"
    # These routes can contain signed playback tokens, opaque upstream URLs,
    # or API keys. Keep the fact that a query exists, but never its values.
    return f"{path}?query=<redacted>" if parts.query else path


class SensitiveAccessLogFilter(logging.Filter):
    """Hide signed playback and encoded upstream resource URLs in Uvicorn logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "uvicorn.access" or not isinstance(record.args, tuple):
            return True
        args = list(record.args)
        changed = False
        for index, value in enumerate(args):
            if not isinstance(value, str):
                continue
            if value.startswith(("/hls/", "/play/")):
                args[index] = _safe_access_path(value)
                changed = True
                continue
            request_line = re.fullmatch(r"(\S+) (\S+) (HTTP/\S+)", value)
            if request_line and request_line.group(2).startswith(("/hls/", "/play/")):
                args[index] = (
                    f"{request_line.group(1)} "
                    f"{_safe_access_path(request_line.group(2))} "
                    f"{request_line.group(3)}"
                )
                changed = True
        if changed:
            record.args = tuple(args)
        return True


def _safe_upstream_label(url: str) -> str:
    parsed = urlsplit(url)
    basename = parsed.path.rstrip("/").rsplit("/", 1)[-1].lower()
    if basename.endswith((".m3u8", ".m3u")):
        resource = "playlist"
    elif basename == "mp4-proxy":
        resource = basename
    else:
        resource = "resource"
    return f"{parsed.hostname or 'unknown'}/{resource}"


def _safe_error_message(error: Exception) -> str:
    return re.sub(
        r"https?://\S+",
        lambda match: _safe_upstream_label(match.group(0)),
        str(error),
    )


def _safe_content_type(value: str) -> str:
    media_type = value.split(";", 1)[0].strip().lower()
    if re.fullmatch(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+", media_type):
        return media_type
    return "unknown"


def _jpeg_eoi_offset(content: bytes) -> int | None:
    """Return the offset after JPEG EOI, parsing marker lengths to skip metadata."""
    if not content.startswith(b"\xff\xd8"):
        return None

    position = 2
    in_scan = False
    while position < len(content):
        if in_scan:
            marker_start = content.find(b"\xff", position)
            if marker_start < 0:
                return None
            marker_position = marker_start + 1
            while marker_position < len(content) and content[marker_position] == 0xFF:
                marker_position += 1
            if marker_position >= len(content):
                return None
            marker = content[marker_position]
            if marker == 0x00 or marker == 0x01 or 0xD0 <= marker <= 0xD7:
                position = marker_position + 1
                continue
            if marker == 0xD9:
                return marker_position + 1
            position = marker_start
            in_scan = False

        if content[position] != 0xFF:
            return None
        while position < len(content) and content[position] == 0xFF:
            position += 1
        if position >= len(content):
            return None
        marker = content[position]
        position += 1
        if marker == 0xD9:
            return position
        if marker == 0xD8 or marker == 0x00:
            return None
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if position + 2 > len(content):
            return None
        segment_length = int.from_bytes(content[position : position + 2], "big")
        if segment_length < 2:
            return None
        segment_end = position + segment_length
        if segment_end > len(content):
            return None
        position = segment_end
        if marker == 0xDA:
            in_scan = True
    return None


def _extract_jpeg_prefixed_mpeg_ts(content: bytes) -> bytes | None:
    """Strip a valid JPEG prefix only when the remainder is aligned MPEG-TS."""
    eoi_offset = _jpeg_eoi_offset(content)
    if eoi_offset is None:
        return None
    transport_stream = content[eoi_offset:]
    packet_size = 188
    if len(transport_stream) < packet_size * 3 or len(transport_stream) % packet_size:
        return None
    for offset in range(0, len(transport_stream), packet_size):
        packet = transport_stream[offset : offset + packet_size]
        if packet[0] != 0x47 or (packet[3] & 0x30) == 0:
            return None
    return transport_stream


def _hls_payload_kind(content: bytes) -> str:
    if not content:
        return "empty"
    if content.startswith(b"\xff\xd8"):
        return (
            "jpeg-prefixed-mpeg-ts"
            if _extract_jpeg_prefixed_mpeg_ts(content) is not None
            else "jpeg"
        )
    sample = content[:512].lstrip().lower()
    if sample.startswith(b"#extm3u"):
        return "hls-playlist"
    if sample.startswith((b"<!doctype html", b"<html")):
        return "html"
    if sample.startswith((b"{", b"[")):
        return "json"
    if any(marker in content[:64] for marker in (b"ftyp", b"styp", b"moof")):
        return "fragmented-mp4"
    if content.startswith(b"ID3"):
        return "mpeg-ts-id3"
    if (
        len(content) >= 188
        and content[0] == 0x47
        and (len(content) < 376 or content[188] == 0x47)
        and (len(content) < 564 or content[376] == 0x47)
    ):
        return "mpeg-ts"
    return "other"


# --------------------------------------------------------------------------- #
# Library (persistent key -> file index)
# --------------------------------------------------------------------------- #


class Library:
    def __init__(self, path: Path):
        self.path = path
        self.items: dict[str, dict] = {}
        if path.exists():
            try:
                self.items = json.loads(path.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                log.warning("Unable to read library.json (%s); starting from scratch", e)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.items, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def get(self, key: str) -> dict | None:
        entry = self.items.get(key)
        if entry and not Path(entry["path"]).is_file():
            log.info("Missing file removed from library: %s", entry["path"])
            del self.items[key]
            self._save()
            return None
        return entry

    def by_id(self, file_id: str) -> dict | None:
        for entry in self.items.values():
            if entry["id"] == file_id and Path(entry["path"]).is_file():
                return entry
        return None

    def put(self, key: str, path: Path, title: str) -> dict:
        entry = {
            "id": hashlib.sha1(key.encode()).hexdigest()[:16],
            "key": key,
            "path": str(path),
            "title": title,
            "size": path.stat().st_size,
            "added": int(time.time()),
        }
        self.items[key] = entry
        self._save()
        return entry

    def update(self, key: str, **fields: Any) -> None:
        entry = self.items.get(key)
        if entry:
            entry.update(fields)
            self._save()


library = Library(LIBRARY_PATH)


# --------------------------------------------------------------------------- #
# Bridge to your extract_video_stream() function or equivalent
# --------------------------------------------------------------------------- #


def _load_downloader():
    sys.path.insert(0, str(BASE_DIR))
    module = importlib.import_module(cfg["downloader"]["module"])
    return getattr(module, cfg["downloader"]["function"])


def _run_download(
    tmdb_id: str,
    ctype: str,
    season: int | None,
    episode: int | None,
    *,
    stream_only: bool,
    provider: str | None = None,
    quality: str | None = None,
    audio_group: str | None = None,
) -> Any:
    """Run in a dedicated thread with its own asyncio loop,
    exactly like asyncio.run(extract_video_stream(...))."""
    fn = _load_downloader()
    kwargs: dict[str, Any] = {
        "provider": provider or cfg.get("stream_provider", "atlantic"),
        "tmdb_id": tmdb_id,
        "content_type": ctype,
        "season": season,
        "episode": episode,
        "output_dir": DOWNLOAD_DIR,
        "stream_only": stream_only,
    }

    if quality is not None:
        kwargs["quality"] = quality
        kwargs["audio_group"] = audio_group
    result = fn(**kwargs)
    if asyncio.iscoroutine(result):
        result = asyncio.run(result)
    return result


def _is_video(p: Path) -> bool:
    return p.suffix.lower() in VIDEO_EXTS


def snapshot_downloads() -> dict[str, tuple[int, float]]:
    snap: dict[str, tuple[int, float]] = {}
    for p in DOWNLOAD_DIR.rglob("*"):
        if p.is_file() and _is_video(p):
            st = p.stat()
            snap[str(p)] = (st.st_size, st.st_mtime)
    return snap


def _paths_from_result(result: Any) -> list[Path]:
    """Extract any file paths returned by the downloader."""
    if isinstance(result, (str, Path)):
        return [Path(result)]
    if isinstance(result, dict):
        return [p for v in result.values() for p in _paths_from_result(v)]
    if isinstance(result, (list, tuple, set)):
        return [p for v in result for p in _paths_from_result(v)]
    return []


def locate_file(result: Any, before: dict, started: float) -> Path | None:
    # 1) The function returns the path (or a dict/tuple containing it)
    for p in _paths_from_result(result):
        try:
            if p.is_file() and _is_video(p):
                return p.resolve()
        except OSError:
            continue

    # 2) Otherwise: the largest new/modified video file in download_dir
    candidates = []
    for path_str, (size, mtime) in snapshot_downloads().items():
        if size > 0 and (path_str not in before or before[path_str] != (size, mtime)) and mtime >= started - 2:
            candidates.append((size, Path(path_str)))
    if candidates:
        return max(candidates)[1].resolve()
    return None


# --------------------------------------------------------------------------- #
# Download job management
# --------------------------------------------------------------------------- #


class Job:
    def __init__(
        self,
        job_key: str,
        content_key: str,
        mode: str,
        provider: str | None = None,
        *,
        requested_quality: str | None = None,
        variant_selection: bool = False,
        audio_group: str | None = None,
        library_key: str | None = None,
    ):
        self.job_key = job_key
        self.content_key = content_key
        self.mode = mode  # "hls" | "download"
        self.provider = provider or cfg.get("stream_provider", "atlantic")
        self.requested_quality = requested_quality
        self.variant_selection = variant_selection
        self.audio_group = audio_group
        self.library_key = library_key or content_key
        self.status = "queued"  # queued | downloading | ready | failed
        self.error: str | None = None
        self.source_url: str | None = None
        self.quality: str | None = None
        self.media: dict[str, Any] = {}
        self.filename: str | None = None
        self.entry: dict | None = None
        self.created = time.time()
        self.finished: float | None = None
        self.event = asyncio.Event()
        self.task: asyncio.Task | None = None


jobs: dict[str, Job] = {}
_semaphore: asyncio.Semaphore | None = None
hls_sessions: dict[str, dict[str, Any]] = {}


def _extract_playlist_url(result: Any) -> str | None:
    if isinstance(result, str) and result.startswith(("http://", "https://")):
        return result
    if isinstance(result, dict):
        for key in ("hls_url", "playlist_url", "url", "source_url"):
            value = result.get(key)
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                return value
        for value in result.values():
            found = _extract_playlist_url(value)
            if found:
                return found
    if isinstance(result, (list, tuple, set)):
        for value in result:
            found = _extract_playlist_url(value)
            if found:
                return found
    return None


_HLS_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0"


def _hls_request_headers(
    referer: str | None,
    origin: str | None,
    range_header: str | None = None,
) -> dict[str, str]:
    headers = {"User-Agent": _HLS_USER_AGENT, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    if origin:
        headers["Origin"] = origin
    if range_header:
        headers["Range"] = range_header
    return headers


def _hls_response_headers(upstream: httpx.Response) -> dict[str, str]:
    headers = {"Cache-Control": "no-store"}
    for name in ("accept-ranges", "content-range", "etag", "last-modified"):
        if value := upstream.headers.get(name):
            headers[name] = value
    return headers



def _same_site(host_a: str, host_b: str) -> bool:
    """Return whether two hosts share their domain (e.g. iad-01.x.cfd / iad-02.x.cfd)."""
    return host_a.split(".")[-2:] == host_b.split(".")[-2:]


async def _fetch_hls_playlist(
    client: httpx.AsyncClient,
    url: str,
    header_sets: list[tuple[str | None, str | None]],
    provider: str = "unknown",
) -> httpx.Response:
    """GET with successive referer/origin sets while the server returns 403.
    Follow redirects (the m3u8 proxy may return 307)."""
    response: httpx.Response | None = None
    attempts = 0
    for referer, origin in header_sets:
        attempts += 1
        response = await client.get(
            url, headers=_hls_request_headers(referer, origin), follow_redirects=True
        )
        if response.status_code != 403:
            break
    assert response is not None
    level = logging.WARNING if response.status_code >= 400 else logging.INFO
    log.log(
        level,
        "HLS probe response provider=%s status=%d attempts=%d resource=%s",
        provider,
        response.status_code,
        attempts,
        _safe_upstream_label(str(getattr(response, "url", url))),
    )
    return response


def _hls_codec_labels(codecs: str) -> tuple[str | None, list[str]]:
    """Convert an HLS CODECS attribute ("avc1.640028,mp4a.40.2") into readable labels."""
    video: str | None = None
    audio: list[str] = []
    for codec in (c.strip().lower() for c in codecs.split(",") if c.strip()):
        if codec.startswith("avc"):
            video = "H.264"
        elif codec.startswith(("hvc1", "hev1")):
            video = "H.265"
        elif codec.startswith("av01"):
            video = "AV1"
        elif codec.startswith("vp09"):
            video = "VP9"
        elif codec.startswith("mp4a"):
            audio.append("AAC")
        elif codec.startswith("ac-3"):
            audio.append("AC3")
        elif codec.startswith("ec-3"):
            audio.append("E-AC3")
        elif codec.startswith("opus"):
            audio.append("Opus")
        elif codec.startswith("mp3"):
            audio.append("MP3")
    return video, list(dict.fromkeys(audio))


async def _probe_hls(
    playlist_url: str,
    provider: str | None = None,
    *,
    captured_variants: list[dict[str, Any]] | None = None,
    selected_quality: str | None = None,
    selected_audio_group: str | None = None,
) -> dict[str, Any]:
    """Summarize validated HLS variants, fetching them only for legacy callers."""
    info: dict[str, Any] = {
        "quality": detect_hls_quality(playlist_url),
        "_source_url": playlist_url,
        "variants": [],
    }
    provider_id = provider or cfg.get("stream_provider", "atlantic")
    header_sets = hls_header_sets(playlist_url, provider_id)
    selected_variant: dict[str, Any] | None = None
    media_text = ""

    quality_variants: list[dict[str, Any]] = []
    for variant in captured_variants or []:
        if not isinstance(variant, dict):
            continue
        url = variant.get("url")
        if not isinstance(url, str) or not is_safe_hls_url(url):
            continue
        height = variant.get("height")
        quality = variant.get("quality")
        if not isinstance(quality, str) or not quality:
            quality = (
                "4K" if isinstance(height, int) and height >= 2160 else f"{height}p"
                if isinstance(height, int) and height > 0
                else detect_hls_quality(url) or "Auto"
            )
        quality_variants.append({**variant, "quality": quality})

    if quality_variants:
        quality_variants.sort(
            key=lambda item: (
                item.get("height") or 0,
                item.get("bandwidth") or 0,
            ),
            reverse=True,
        )
        info["variants"] = quality_variants
        info["qualities"] = list(dict.fromkeys(
            item["quality"] for item in quality_variants
        ))
        selected_variant = next(
            (
                item
                for item in quality_variants
                if item["quality"] == selected_quality
                and (
                    selected_audio_group is None
                    or item.get("audio_group") == selected_audio_group
                )
            ),
            None,
        )
        if selected_variant is None and selected_quality:
            selected_variant = next(
                (item for item in quality_variants if item["quality"] == selected_quality),
                None,
            )
        selected_variant = selected_variant or quality_variants[0]
        info["quality"] = selected_variant["quality"]
        video, audio = _hls_codec_labels(
            selected_variant.get("codecs")
            if isinstance(selected_variant.get("codecs"), str)
            else ""
        )
        info["video_codec"] = video
        info["audio"] = audio
        bandwidth = selected_variant.get("bandwidth")
        if isinstance(bandwidth, (int, float)) and bandwidth > 0:
            info["bitrate"] = f"{bandwidth / 1_000_000:.1f} Mb/s"
        duration = selected_variant.get("duration")
        if isinstance(duration, (int, float)) and duration > 0:
            info["duration"] = int(duration)

    if selected_variant is None:
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
                master = await _fetch_hls_playlist(
                    client, playlist_url, header_sets, provider_id
                )
                if not master.is_success or not master.text.lstrip("\ufeff \t\r\n").startswith("#EXTM3U"):
                    raise RuntimeError(
                        f"HLS master is not available (HTTP {master.status_code})."
                    )
                text = master.text
                info["quality"] = detect_hls_quality(playlist_url, text)
                variants = hls_master_variants(text, playlist_url)

                if variants:
                    working_variants: list[tuple[dict[str, Any], str]] = []
                    for variant in variants:
                        if not is_safe_hls_url(variant["url"]):
                            continue
                        try:
                            media = await _fetch_hls_playlist(
                                client, variant["url"], header_sets, provider_id
                            )
                        except httpx.HTTPError:
                            continue
                        if media.is_success and is_hls_media_playlist(media.text):
                            working_variants.append((variant, media.text))

                    if not working_variants:
                        raise RuntimeError("HLS master has no reachable media variants.")

                    selected_variant, media_text = max(
                        working_variants,
                        key=lambda item: (
                            item[0]["height"] or 0,
                            item[0]["bandwidth"] or 0,
                        ),
                    )
                    quality_variants = []
                    for variant, rendition_text in working_variants:
                        height = variant["height"]
                        quality = (
                            "4K" if height >= 2160 else f"{height}p"
                        ) if height else detect_hls_quality(variant["url"])
                        quality_variants.append({
                            **variant,
                            "quality": quality or "Auto",
                            "duration": int(sum(
                                float(value)
                                for value in re.findall(
                                    r"#EXTINF:([\d.]+)", rendition_text
                                )
                            )) or None,
                        })
                    info["variants"] = quality_variants
                    info["qualities"] = list(dict.fromkeys(
                        item["quality"]
                        for item in sorted(
                            quality_variants,
                            key=lambda item: item["height"] or 0,
                            reverse=True,
                        )
                    ))
                    info["quality"] = next(
                        (
                            item["quality"]
                            for item in quality_variants
                            if item["url"] == selected_variant["url"]
                            and item["audio_group"] == selected_variant["audio_group"]
                        ),
                        info["quality"],
                    )
                    video, audio = _hls_codec_labels(selected_variant["codecs"])
                    info["video_codec"] = video
                    info["audio"] = audio
                    if selected_variant["bandwidth"]:
                        info["bitrate"] = f"{selected_variant['bandwidth'] / 1_000_000:.1f} Mb/s"
                elif is_hls_media_playlist(text):
                    media_text = text
                else:
                    raise RuntimeError(
                        "HLS playlist contains neither media segments nor variants."
                    )

                durations = re.findall(r"#EXTINF:([\d.]+)", media_text)
                if durations:
                    info["duration"] = int(sum(float(duration) for duration in durations))
        except httpx.HTTPError:
            raise RuntimeError("HLS playlist could not be reached during validation.") from None

    if not info.get("video_codec") and selected_variant:
        for referer, origin in header_sets:
            blob = (f"Referer: {referer}\r\n" if referer else "") + (
                f"Origin: {origin}\r\n" if origin else ""
            )
            probed = await asyncio.to_thread(
                probe_media,
                selected_variant["url"],
                [
                    "-extension_picky", "0",
                    "-user_agent", _HLS_USER_AGENT,
                    *( ["-headers", blob] if blob else []),
                ],
            )
            if probed:
                info["video_codec"] = probed.get("video_codec")
                info["audio"] = probed.get("audio", [])
                info["duration"] = info.get("duration") or probed.get("duration")
                break
    return info


async def _run_job(
    job: Job,
    tmdb_id: str,
    ctype: str,
    season: int | None,
    episode: int | None,
    title: str,
):
    assert _semaphore is not None
    async with _semaphore:
        job.status = "downloading"
        started = time.time()
        before = await asyncio.to_thread(snapshot_downloads)
        log.info(
            "Job started mode=%s provider=%s content=%s",
            job.mode,
            job.provider,
            job.content_key,
        )
        try:
            result = await asyncio.to_thread(
                _run_download,
                tmdb_id,
                ctype,
                season,
                episode,
                stream_only=(job.mode == "hls"),
                provider=job.provider,
                quality=job.requested_quality if job.variant_selection else None,
                audio_group=job.audio_group if job.variant_selection else None,
            )

            if job.mode == "hls":
                playlist_url = _extract_playlist_url(result)
                if not playlist_url:
                    raise RuntimeError("HLS capture finished without a playlist URL")
                result_quality = result.get("quality") if isinstance(result, dict) else None
                raw_variants = result.get("variants") if isinstance(result, dict) else None
                captured_variants = (
                    [variant for variant in raw_variants if isinstance(variant, dict)]
                    if isinstance(raw_variants, list)
                    else None
                )
                job.media = await _probe_hls(
                    playlist_url,
                    provider=job.provider,
                    captured_variants=captured_variants,
                    selected_quality=(
                        job.requested_quality if job.variant_selection else None
                    ),
                    selected_audio_group=(
                        job.audio_group if job.variant_selection else None
                    ),
                )
                job.source_url = job.media.pop("_source_url", playlist_url)
                probed_quality = job.media.get("quality")
                job.quality = (
                    job.requested_quality
                    if job.variant_selection
                    else (
                        result_quality
                        if result_quality and probed_quality in (None, "Auto", "Unknown")
                        else probed_quality or result_quality
                    )
                )
                if isinstance(result, dict) and isinstance(result.get("filename"), str):
                    filename = result["filename"].strip()
                    if filename:
                        job.filename = filename
                if not job.filename:
                    job.filename = _stream_filename(title, ".m3u8")
                job.status = "ready"
                log.info(
                    "HLS stream ready provider=%s content=%s quality=%s",
                    job.provider,
                    job.content_key,
                    job.quality or "unknown",
                )
                return

            path = await asyncio.to_thread(locate_file, result, before, started)
            if path is None:
                raise RuntimeError(
                    "Download finished but no mp4/mkv file was found. "
                    "Check 'download_dir' in config.json or return the path from your function."
                )
            job.entry = library.put(job.library_key, path, title)
            await ensure_entry_media(job.entry)
            result_quality = result.get("quality") if isinstance(result, dict) else None
            result_filename = result.get("filename") if isinstance(result, dict) else None
            job.filename = result_filename if isinstance(result_filename, str) and result_filename.strip() else path.name
            job.quality = result_quality or detect_quality(path.name)
            job.status = "ready"
            log.info(
                "Download ready provider=%s content=%s file=%s",
                job.provider,
                job.content_key,
                path.name,
            )
        except Exception as exc:  # noqa: BLE001 - isolate background job failures
            job.status = "failed"
            job.error = f"{type(exc).__name__}: {_safe_error_message(exc)}"
            log.error(
                "Job failed mode=%s provider=%s content=%s error_type=%s",
                job.mode,
                job.provider,
                job.content_key,
                type(exc).__name__,
            )
        finally:
            job.finished = time.time()
            job.event.set()


def _variant_cache_key(
    content_key: str,
    provider: str,
    quality: str | None,
    audio_group: str | None,
) -> str:
    return (
        f"{content_key}:provider:{provider}:quality:{addon_module.slug_quality(quality)}"
        f":audio:{addon_module.slug_quality(audio_group)}"
    )


def ensure_job(
    content_key: str,
    mode: str,
    tmdb_id: str,
    ctype: str,
    season: int | None,
    episode: int | None,
    title: str,
    provider: str | None = None,
    *,
    quality: str | None = None,
    variant_selection: bool = False,
    audio_group: str | None = None,
) -> Job:
    provider = provider or cfg.get("stream_provider", "atlantic")
    selection_suffix = ""
    library_key = content_key
    if variant_selection:
        quality_slug = addon_module.slug_quality(quality)
        audio_slug = addon_module.slug_quality(audio_group)
        selection_suffix = f":variant:{quality_slug}:{audio_slug}"
        if mode == "download":
            library_key = _variant_cache_key(content_key, provider, quality, audio_group)
    job_key = f"{mode}:{provider}:{content_key}{selection_suffix}"
    job = jobs.get(job_key)
    if job:
        if job.status in ("queued", "downloading"):
            return job
        if job.status == "failed" and time.time() - (job.finished or 0) < cfg["retry_cooldown_seconds"]:
            return job
    job = Job(
        job_key=job_key,
        content_key=content_key,
        mode=mode,
        provider=provider,
        requested_quality=quality if variant_selection else None,
        variant_selection=variant_selection,
        audio_group=audio_group if variant_selection else None,
        library_key=library_key,
    )
    jobs[job_key] = job
    job.task = asyncio.create_task(_run_job(job, tmdb_id, ctype, season, episode, title))
    return job


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def check_key(request: Request) -> None:
    expected = cfg["api_key"]
    if not expected:
        return
    given = request.headers.get("x-api-key") or request.query_params.get("key") or ""
    if not hmac.compare_digest(given, expected):
        raise HTTPException(401, "Invalid API key")


def base_url(request: Request) -> str:
    return (cfg["public_url"] or str(request.base_url)).rstrip("/")


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{n} B"


def detect_quality(filename: str) -> str:
    n = filename.lower()
    if re.search(r"2160p|\b4k\b|\buhd\b", n):
        return "4K"
    for q in ("1080p", "720p", "480p"):
        if q in n:
            return q
    return "Unknown"


def detect_hls_quality(url: str, playlist: str = "") -> str:
    source = f"{url}\n{playlist}".lower()
    resolutions = [int(height) for width, height in re.findall(
        r"(?:resolution=)?(\d{3,4})x(\d{3,4})", source
    ) if int(width) >= 320 and int(height) >= 240]
    if resolutions:
        height = max(resolutions)
        if height >= 2160:
            return "4K"
        return f"{height}p"
    if re.search(r"2160p|4k|uhd", source):
        return "4K"
    for quality in ("1080p", "720p", "480p"):
        if quality in source:
            return quality
    return "Auto"


_VIDEO_CODEC_NAMES = {
    "h264": "H.264", "hevc": "H.265", "av1": "AV1", "vp9": "VP9", "mpeg4": "MPEG-4",
}
_AUDIO_CODEC_NAMES = {
    "aac": "AAC", "ac3": "AC3", "eac3": "E-AC3", "opus": "Opus", "mp3": "MP3",
    "flac": "FLAC", "dts": "DTS", "truehd": "TrueHD",
}
_CHANNEL_LAYOUTS = {1: "1.0", 2: "2.0", 6: "5.1", 8: "7.1"}


def probe_media(target: Path | str, input_args: list[str] | None = None) -> dict[str, Any]:
    """Analyze a file or URL with ffprobe (resolution, codecs, duration).
    Return {} on failure."""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", *(input_args or []), "-print_format", "json",
             "-show_streams", "-show_format", str(target)],
            capture_output=True, text=True, timeout=60, check=True,
        )
        data = json.loads(proc.stdout)
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "Media probe failed resource=%s error_type=%s",
            _safe_upstream_label(str(target))
            if str(target).startswith(("http://", "https://"))
            else Path(target).name,
            type(exc).__name__,
        )
        return {}

    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    info: dict[str, Any] = {}
    if video:
        width, height = int(video.get("width") or 0), int(video.get("height") or 0)
        # Widescreen movies (1920x804) remain "1080p".
        effective = max(height, round(width * 9 / 16))
        info["width"], info["height"] = width, height
        info["quality"] = "4K" if effective >= 2000 else f"{effective}p" if effective else None
        codec = video.get("codec_name", "")
        info["video_codec"] = _VIDEO_CODEC_NAMES.get(codec, codec.upper())
    audio = []
    for s in streams:
        if s.get("codec_type") != "audio":
            continue
        codec = s.get("codec_name", "")
        label = _AUDIO_CODEC_NAMES.get(codec, codec.upper())
        layout = _CHANNEL_LAYOUTS.get(int(s.get("channels") or 0))
        label = f"{label} {layout}" if layout else label
        if label and label not in audio:
            audio.append(label)
    info["audio"] = audio
    try:
        info["duration"] = int(float(data.get("format", {}).get("duration", 0)))
    except (TypeError, ValueError):
        info["duration"] = 0
    return info


async def ensure_entry_media(entry: dict) -> None:
    """Analyze the file once and cache the result in the library."""
    if "media" in entry:
        return
    info = await asyncio.to_thread(probe_media, Path(entry["path"]))
    if info:
        entry["media"] = info
        library.update(entry["key"], media=info)


def human_duration(seconds: int) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes = rest // 60
    return f"{hours}h{minutes:02d}" if hours else f"{minutes} min"


def build_download_stream(entry: dict, request: Request) -> list[dict]:
    path = Path(entry["path"])
    media = entry.get("media") or {}
    quality = media.get("quality") or detect_quality(path.name)
    size = human_size(entry["size"])
    url = f"{base_url(request)}/media/{entry['id']}/{quote(path.name)}"
    if cfg["api_key"]:
        url += f"?key={quote(cfg['api_key'])}"

    audio = " + ".join(media.get("audio") or [])
    codecs = " / ".join(p for p in (media.get("video_codec"), audio) if p)
    duration = human_duration(media["duration"]) if media.get("duration") else ""
    fmt = path.suffix.lstrip(".").upper()
    details = [quality, codecs, duration]
    return [
        {
            "name": cfg["provider"]["name"],
            "title": " • ".join(p for p in [entry["title"], *details, size, fmt] if p),
            "url": url,
            "quality": " • ".join(p for p in [path.name, *details] if p),
            "size": size,
            "filename": path.name,
            "format": path.suffix.lstrip(".").lower(),
            "resolution": quality,
            "video_codec": media.get("video_codec"),
            "audio": media.get("audio"),
            "duration": media.get("duration"),
        }
    ]


def _encode_hls_resource(url: str) -> str:
    return base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


def _stream_filename(title: str, extension: str = ".mp4") -> str:
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .")
    return f"{filename or 'video'}{extension}"


def _hls_tag_attribute(line: str, name: str) -> str | None:
    match = re.search(rf'(?:^|[:,]){re.escape(name)}=(?:"([^"]*)"|([^,]*))', line)
    if not match:
        return None
    return (match.group(1) if match.group(1) is not None else match.group(2)).strip()


def _hls_variant_quality(variant: dict[str, Any] | None) -> str:
    if not isinstance(variant, dict):
        return "Auto"
    quality = variant.get("quality")
    if isinstance(quality, str) and quality:
        return quality
    height = variant.get("height")
    if isinstance(height, int) and height > 0:
        return "4K" if height >= 2160 else f"{height}p"
    url = variant.get("url")
    match = re.search(r"(\d{3,4})p", url.lower()) if isinstance(url, str) else None
    if match:
        value = int(match.group(1))
        return "4K" if value >= 2160 else f"{value}p"
    return "Auto"


def _variant_quality_filter(
    variants: list[dict[str, Any]] | None,
    selected_variant: dict[str, Any] | None,
) -> set[tuple[str, str | None]]:
    candidates = [selected_variant] if selected_variant is not None else (variants or [])
    return {
        (_hls_variant_quality(variant), variant.get("audio_group"))
        for variant in candidates
        if isinstance(variant, dict)
        and (
            variant.get("audio_group") is None
            or isinstance(variant.get("audio_group"), str)
        )
    }


def _filter_hls_master(
    text: str,
    master_url: str,
    allowed_variants: set[tuple[str, str | None]],
    allowed_qualities: set[tuple[str, str | None]] | None = None,
    *,
    selected_quality: str | None = None,
    selected_audio_group: str | None = None,
) -> str:
    """Filter validated variants, tolerating refreshed CDN signatures."""
    lines = text.splitlines(keepends=True)
    allowed_qualities = allowed_qualities or set()
    variants_by_identity = {
        (variant["url"], variant["audio_group"]): variant
        for variant in hls_master_variants(text, master_url)
    }
    allowed_audio_groups = {
        group
        for _, group in (allowed_qualities or allowed_variants)
        if group
    }
    output: list[str] = []
    matched: set[tuple[str, str | None]] = set()
    selected_matched = False
    index = 0

    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if stripped.startswith("#EXT-X-MEDIA:") and _hls_tag_attribute(stripped, "TYPE") == "AUDIO":
            group = _hls_tag_attribute(stripped, "GROUP-ID")
            if allowed_audio_groups and group not in allowed_audio_groups:
                index += 1
                continue

        if not stripped.startswith("#EXT-X-STREAM-INF:"):
            output.append(line)
            index += 1
            continue

        uri_index = index + 1
        while uri_index < len(lines) and (
            not lines[uri_index].strip() or lines[uri_index].lstrip().startswith("#")
        ):
            uri_index += 1
        if uri_index >= len(lines):
            output.append(line)
            index += 1
            continue

        uri = lines[uri_index].strip()
        group = _hls_tag_attribute(stripped, "AUDIO") or None
        identity = (urljoin(master_url, uri), group)
        variant = variants_by_identity.get(identity)
        quality = _hls_variant_quality(variant)
        if selected_quality is not None:
            keep = (
                not selected_matched
                and quality == selected_quality
                and group == selected_audio_group
            )
        else:
            keep = identity in allowed_variants or (quality, group) in allowed_qualities
        if keep:
            output.extend(lines[index : uri_index + 1])
            matched.add(identity)
            selected_matched = selected_matched or selected_quality is not None
        index = uri_index + 1

    if not matched:
        available = sorted(
            {
                (_hls_variant_quality(variant), variant.get("audio_group"))
                for variant in variants_by_identity.values()
            },
            key=lambda item: (item[0], item[1] or ""),
        )
        log.warning(
            "HLS master variant filter found no match: selected_quality=%s audio_group=%s available=%s",
            selected_quality,
            selected_audio_group,
            available,
        )
        raise HTTPException(502, "No validated HLS variant remains in the master playlist.")
    return "".join(output)


def _variant_filter(
    variants: list[dict[str, Any]] | None,
    selected_variant: dict[str, Any] | None,
) -> set[tuple[str, str | None]]:
    candidates = [selected_variant] if selected_variant is not None else (variants or [])
    result = set()
    for variant in candidates:
        if not isinstance(variant, dict):
            continue
        url = variant.get("url")
        audio_group = variant.get("audio_group")
        if (
            isinstance(url, str)
            and is_safe_hls_url(url)
            and (audio_group is None or isinstance(audio_group, str))
        ):
            result.add((url, audio_group))
    return result


def _find_hls_variant(
    variants: list[dict[str, Any]] | None,
    quality: str,
    audio_group: str | None,
) -> dict[str, Any] | None:
    for variant in variants or []:
        if not isinstance(variant, dict) or variant.get("quality") != quality:
            continue
        if variant.get("audio_group") == audio_group:
            return variant
    return None


def register_hls_session(
    playlist_url: str,
    provider: str,
    request: Request,
    *,
    variants: list[dict[str, Any]] | None = None,
    selected_variant: dict[str, Any] | None = None,
) -> str:
    """Register a proxied HLS session and return its /hls/... URL."""
    variant_filter = _variant_filter(variants, selected_variant)
    quality_filter = _variant_quality_filter(variants, selected_variant)
    if selected_variant is not None and (not variant_filter or not quality_filter):
        raise HTTPException(502, "Selected HLS quality is not safely playable")
    selected_quality = (
        _hls_variant_quality(selected_variant)
        if selected_variant is not None
        else None
    )
    selected_audio_group = (
        selected_variant.get("audio_group")
        if selected_variant is not None
        else None
    )
    selection_key = "|".join(
        f"{url}::{group or ''}"
        for url, group in sorted(variant_filter, key=lambda item: (item[0], item[1] or ""))
    )
    session_id = hashlib.sha256(
        f"{provider}:{playlist_url}:{selection_key}".encode()
    ).hexdigest()[:24]
    hls_sessions[session_id] = {
        "url": playlist_url,
        "created": time.time(),
        "last_access": time.time(),
        "allowed_hosts": {urlsplit(playlist_url).hostname},
        "variant_filter": variant_filter or None,
        "variant_quality_filter": quality_filter or None,
        "selected_quality": selected_quality,
        "selected_audio_group": selected_audio_group,
        # Header sets (referer, origin) to try; the successful one is cached per host.
        "header_sets": hls_header_sets(playlist_url, provider),
        "host_header_index": {},
    }
    url = f"{base_url(request)}/hls/{session_id}/{_encode_hls_resource(playlist_url)}"
    if cfg["api_key"]:
        url += f"?key={quote(cfg['api_key'])}"
    return url


def build_hls_stream(job: Job, request: Request, title: str, provider: str | None = None) -> list[dict]:
    if not job.source_url:
        return []
    url = register_hls_session(
        job.source_url,
        provider or job.provider,
        request,
        variants=job.media.get("variants"),
    )
    media = job.media or {}
    filename = job.filename or _stream_filename(title, ".m3u8")
    quality = job.quality or detect_hls_quality(job.source_url)
    audio = " + ".join(media.get("audio") or [])
    codecs = " / ".join(p for p in (media.get("video_codec"), audio) if p)
    duration = human_duration(media["duration"]) if media.get("duration") else ""
    details = [quality, codecs, media.get("bitrate", ""), duration]
    available = media.get("qualities") or []
    return [{
        "name": cfg["provider"]["name"],
        "title": " • ".join(p for p in [title, *details, "HLS"] if p),
        "url": url,
        "quality": " • ".join(p for p in [filename, *details] if p),
        "filename": filename,
        "format": "hls",
        "resolution": quality,
        "video_codec": media.get("video_codec"),
        "audio": media.get("audio"),
        "bitrate": media.get("bitrate"),
        "duration": media.get("duration"),
        "available_qualities": available,
    }]


def _cleanup_hls_sessions() -> None:
    now = time.time()
    ttl = max(60, int(cfg["hls_session_ttl_seconds"]))
    for session_id, session in list(hls_sessions.items()):
        if now - session["last_access"] > ttl:
            del hls_sessions[session_id]


def _decode_hls_resource(resource: str) -> str:
    padded = resource + "=" * (-len(resource) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode()).decode()
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(400, "Invalid HLS resource") from exc


def _hls_proxy_url(request: Request, session_id: str, upstream_url: str) -> str:
    url = f"{base_url(request)}/hls/{session_id}/{_encode_hls_resource(upstream_url)}"
    if cfg["api_key"]:
        url += f"?key={quote(cfg['api_key'])}"
    return url


def local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "localhost"


def make_key(imdb_id: str, ctype: str, season: int | None, episode: int | None) -> str:
    if ctype == "tv":
        return f"tv:{imdb_id}:s{season:02d}e{episode:02d}"
    return f"movie:{imdb_id}"


# --------------------------------------------------------------------------- #
# Application FastAPI
# --------------------------------------------------------------------------- #


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _semaphore
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, SensitiveAccessLogFilter) for item in access_logger.filters):
        access_logger.addFilter(SensitiveAccessLogFilter())
    _semaphore = asyncio.Semaphore(max(1, int(cfg["max_concurrent_downloads"])))
    yield


app = FastAPI(title="Nuvio Local Provider", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cfg["cors_origins"],
    allow_credentials=False,
    allow_methods=["GET", "HEAD", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["Accept-Ranges", "Content-Length", "Content-Range"],
)


@app.get("/", response_class=PlainTextResponse)
async def root(request: Request):
    b = base_url(request)
    return (
        "Nuvio Local Provider is online.\n\n"
        f"Manifest URL to add to Nuvio: {b}/manifest.json\n"
        f"Plugin manifest (per provider): {b}/plugin/manifest.json\n"
        f"Library: {b}/api/library\n"
        f"Jobs: {b}/api/jobs\n"
    )


@app.get("/health")
async def health():
    return {"ok": True}


# ---- Manifest + provider generated from config.json ----------------------- #


@app.get("/manifest.json")
async def manifest(request: Request):
    return JSONResponse(addon_module.build_manifest(cfg))


@app.get("/plugin/manifest.json")
async def plugin_manifest(request: Request):
    """Nuvio plugin (scrapers) manifest: one entry per enabled provider.

    Each entry points at a generated /providers/{provider_id}.js file.
    The legacy single localserver entry is no longer listed here; its
    /providers/localserver.js file is still served for existing installs.
    """
    p = cfg["provider"]
    version = (cfg.get("addon") or {}).get("version") or p["version"]
    scrapers = [
        {
            "id": f"oxarus-{provider.id}",
            "name": f"Oxarus — {provider.name}",
            "description": (
                f"{provider.name} streams via the Oxarus local server: "
                "availability is checked first, playback starts only "
                "after you select a stream."
            ),
            "version": str(version),
            "author": p["author"],
            "supportedTypes": ["movie", "tv"],
            "filename": f"providers/{provider.id}.js",
            "enabled": True,
            "logo": "",
            "contentLanguage": p["content_language"],
            "formats": [e.lstrip(".") for e in cfg["video_extensions"]],
            "limited": False,
            "disabledPlatforms": [],
            "supportsExternalPlayer": True,
        }
        for provider in build_providers(cfg)
    ]
    body: Any = {"name": p["name"], "version": str(version), "scrapers": scrapers}
    return JSONResponse(body)


@app.get("/providers/localserver.js")
async def provider_js(request: Request):
    code = PROVIDER_TEMPLATE.read_text(encoding="utf-8")
    p = cfg["provider"]
    streams_endpoint = "/api/streams/download" if cfg.get("download_file_before", False) else "/api/streams/hls"
    replacements = {
        "__BASE_URL__": json.dumps(base_url(request)),
        "__API_KEY__": json.dumps(cfg["api_key"]),
        "__STREAMS_ENDPOINT__": json.dumps(streams_endpoint),
        "__MAX_WAIT_MS__": str(int(p["wait_seconds"]) * 1000),
        "__POLL_SECONDS__": str(int(p["poll_seconds"])),
    }
    for k, v in replacements.items():
        code = code.replace(k, v)
    return Response(code, media_type="application/javascript; charset=utf-8")


def _configured_provider_name(provider_id: str) -> str:
    raw_providers = cfg.get("providers")
    if isinstance(raw_providers, list):
        for entry in raw_providers:
            if not isinstance(entry, dict) or entry.get("id") != provider_id:
                continue
            name = entry.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
    return provider_name(provider_id) or provider_id


def _render_provider_plugin(request: Request, provider_id: str) -> Response:
    """Generated per-provider Nuvio plugin (availability check only).

    The plugin calls /api/providers/{provider_id}/availability and returns
    the pending stream it gets back; nothing is captured or downloaded
    until the user selects that stream (see /play/...).
    """
    if provider_id not in known_provider_ids():
        raise HTTPException(404, "Unknown provider")
    names = {p.id: p.name for p in build_providers(cfg)}
    name = names.get(provider_id) or _configured_provider_name(provider_id)
    code = PROVIDER_PLUGIN_TEMPLATE.read_text(encoding="utf-8")
    replacements = {
        "__BASE_URL__": json.dumps(base_url(request)),
        "__API_KEY__": json.dumps(cfg["api_key"]),
        "__PROVIDER_ID__": json.dumps(provider_id),
        "__PROVIDER_NAME__": json.dumps(name),
        "__AVAILABILITY_ENDPOINT__": json.dumps(
            f"/api/providers/{provider_id}/availability"
        ),
    }
    for k, v in replacements.items():
        code = code.replace(k, v)
    return Response(code, media_type="application/javascript; charset=utf-8")


@app.get("/providers/{provider_id}.js")
async def provider_plugin_js(request: Request, provider_id: str):
    return _render_provider_plugin(request, provider_id)


@app.get("/plugin/providers/{provider_id}.js")
async def plugin_provider_js(request: Request, provider_id: str):
    """Alias of /providers/{provider_id}.js.

    Nuvio resolves the manifest's relative `filename` ("providers/{id}.js")
    against the manifest URL, i.e. /plugin/manifest.json ->
    /plugin/providers/{id}.js, so that path must serve the plugin too.
    """
    return _render_provider_plugin(request, provider_id)


# ---- Nuvio HTTP addon (multi-provider, probe then select) ------------------- #

_addon_cfg = cfg.get("addon") or {}
probe_cache = addon_module.ProbeCache(
    ttl_seconds=float(_addon_cfg.get("probe_ttl_seconds", 600) or 600),
    failure_ttl_seconds=float(_addon_cfg.get("probe_failure_ttl_seconds", 300) or 300),
)


def _provider_options() -> list[dict[str, Any]]:
    known_ids = set(known_provider_ids())
    raw = cfg.get("providers")
    entries: list[dict[str, Any]] = []
    if isinstance(raw, list) and raw:
        entries = [
            entry
            for entry in raw
            if isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and entry["id"] in known_ids
        ]
    if not entries:
        fallback = cfg.get("stream_provider", "atlantic")
        if isinstance(fallback, str) and fallback in known_ids:
            entries = [{"id": fallback, "enabled": True}]
    return [
        {
            "id": entry["id"],
            "name": _configured_provider_name(entry["id"]),
            "enabled": bool(entry.get("enabled", True)),
        }
        for entry in entries
    ]


async def resolve_content(raw_id: str, media_type: str, season: int | None = None, episode: int | None = None) -> ResolvedContent | None:
    if media_type in ("tv", "series", "show"):
        normalized = "series"
    elif media_type == "movie":
        normalized = "movie"
    else:
        return None
    if normalized == "series" and (season is None or episode is None):
        return None
    parsed = addon_module.parse_content_id(unquote(raw_id))
    if parsed is None:
        return None
    if not cfg.get("tmdb_api_key"):
        log.warning("TMDB lookup unavailable: TMDB_API_KEY is not configured")
        return None
    kind, value = parsed
    try:
        if kind == "imdb":
            meta = await tmdb_lookup_by_imdb(value, normalized, cfg["tmdb_api_key"], cfg["tmdb_language"])
            return ResolvedContent(tmdb_id=meta["tmdb_id"], imdb_id=value, title=meta.get("title", value), media_type=normalized, season=season, episode=episode)
        meta = await tmdb_lookup(value, "tv" if normalized == "series" else "movie", cfg["tmdb_api_key"], cfg["tmdb_language"])
        return ResolvedContent(tmdb_id=value, imdb_id=meta.get("imdb_id", ""), title=meta.get("title", value), media_type=normalized, season=season, episode=episode)
    except Exception as exc:  # noqa: BLE001 - invalid IDs and TMDB failures return no streams
        log.warning(
            "Content resolution failed media_type=%s content_id=%s error_type=%s",
            normalized,
            value,
            type(exc).__name__,
        )
        return None


def _parse_addon_request(media_type: str, raw: str) -> tuple[str, int | None, int | None] | None:
    raw = unquote(raw)
    if not raw.endswith(".json"):
        return None
    parts = raw[: -len(".json")].split(":")
    if media_type == "movie":
        if len(parts) != 1 or not parts[0]:
            return None
        return parts[0], None, None
    if media_type == "series":
        if len(parts) != 3:
            return None
        try:
            season, episode = int(parts[1]), int(parts[2])
        except ValueError:
            return None
        if season < 1 or episode < 1:
            return None
        return parts[0], season, episode
    return None


async def _serve_addon_streams(request: Request, media_type: str, raw: str, *, config_token: str | None = None) -> JSONResponse:
    parsed = _parse_addon_request(media_type, raw)
    if parsed is None:
        return JSONResponse({"streams": []})
    content_id, season, episode = parsed
    if config_token is not None:
        settings = addon_module.decode_config(config_token, addon_module.signing_secret(cfg), known_provider_ids=known_provider_ids())
        if settings is None:
            return JSONResponse({"streams": []})
        all_providers = build_providers(cfg)
        selected = set(settings["providers"])
        providers = [p for p in all_providers if p.id in selected]
        mode = "download" if settings.get("download_file_before") else "hls"
    else:
        providers = build_providers(cfg)
        mode = "download" if cfg.get("download_file_before", False) else "hls"
    content = await resolve_content(content_id, media_type, season, episode)
    if content is None:
        return JSONResponse({"streams": []})
    streams = await addon_module.collect_streams(
        providers, content, cache=probe_cache, base_url=base_url(request), mode=mode,
        secret=addon_module.signing_secret(cfg), api_key=cfg.get("api_key", ""),
    )
    return JSONResponse({"streams": streams})


@app.get("/api/providers/{provider_id}/availability")
async def provider_availability(
    request: Request,
    provider_id: str,
    tmdb_id: str | None = None,
    media_type: str = Query("movie", alias="type"),
    season: int | None = None,
    episode: int | None = None,
    mode: str | None = None,
):
    """Check availability for ONE provider only (used by per-provider plugins).

    Probes that provider (HLS capture only, cached) and returns pending
    streams pointing at /play/{mode}/{provider}/{token}. Selecting a stream
    is what starts capturing/downloading from the provider — this endpoint
    never downloads a file. Unknown provider -> 404; a disabled provider
    or an unresolvable title -> available=False with no streams.
    """
    check_key(request)
    if provider_id not in known_provider_ids():
        raise HTTPException(404, "Unknown provider")
    if not tmdb_id:
        raise HTTPException(400, "tmdb_id is required")
    if media_type in ("tv", "series", "show"):
        normalized = "series"
        if season is None or episode is None:
            raise HTTPException(400, "season and episode are required for type=tv")
    elif media_type == "movie":
        normalized = "movie"
    else:
        raise HTTPException(400, "type must be movie or tv")
    if mode is not None and mode not in ("hls", "download"):
        raise HTTPException(400, "mode must be hls or download")
    provider = next((p for p in build_providers(cfg) if p.id == provider_id), None)
    if provider is None:
        return {"provider": provider_id, "available": False, "streams": []}
    content = await resolve_content(tmdb_id, normalized, season, episode)
    if content is None:
        return {"provider": provider_id, "name": provider.name, "available": False, "streams": []}
    streams = await addon_module.collect_streams(
        [provider],
        content,
        cache=probe_cache,
        base_url=base_url(request),
        mode=mode or ("download" if cfg.get("download_file_before", False) else "hls"),
        secret=addon_module.signing_secret(cfg),
        api_key=cfg.get("api_key", ""),
    )
    return {
        "provider": provider_id,
        "name": provider.name,
        "available": bool(streams),
        "streams": streams,
    }


@app.get("/configure")
async def configure_page(request: Request):
    return HTMLResponse(addon_module.render_configure_page(cfg, _provider_options()))


@app.post("/configure")
async def configure_submit(request: Request):
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(400, "Invalid JSON body") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "Expected a JSON object")
    try:
        token = addon_module.encode_config(
            {"providers": body.get("providers"), "download_file_before": bool(body.get("download_file_before", False))},
            addon_module.signing_secret(cfg), known_provider_ids=known_provider_ids(),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"install_url": f"{base_url(request)}/{token}/manifest.json", "config": token}


@app.get("/stream/{media_type}/{content_id}")
async def addon_stream(request: Request, media_type: str, content_id: str):
    return await _serve_addon_streams(request, media_type, content_id)


@app.get("/{config}/manifest.json")
async def addon_config_manifest(request: Request, config: str):
    if addon_module.decode_config(config, addon_module.signing_secret(cfg), known_provider_ids=known_provider_ids()) is None:
        raise HTTPException(404, "Unknown configuration")
    return JSONResponse(addon_module.build_manifest(cfg))


@app.get("/{config}/stream/{media_type}/{content_id}")
async def addon_config_stream(request: Request, config: str, media_type: str, content_id: str):
    return await _serve_addon_streams(request, media_type, content_id, config_token=config)


async def _await_play_job(job: Job) -> None:
    if job.status in ("queued", "downloading"):
        try:
            await asyncio.wait_for(job.event.wait(), timeout=float(_addon_cfg.get("play_timeout_seconds", 300) or 300))
        except TimeoutError:
            log.warning("Play job %s timed out", job.job_key)


async def _serve_play(request: Request, provider: str, token: str, expected_mode: str):
    check_key(request)
    payload = addon_module.decode_play_token(token, addon_module.signing_secret(cfg))
    if payload is None or payload.get("provider") != provider or payload.get("mode") != expected_mode:
        raise HTTPException(400, "Invalid play token")
    content = ResolvedContent(
        tmdb_id=payload["tmdb_id"], imdb_id=payload.get("imdb_id", ""), title=payload.get("title", payload["tmdb_id"]),
        media_type=payload["media_type"], season=payload.get("season"), episode=payload.get("episode"),
    )
    ctype = "tv" if content.media_type == "series" else "movie"
    display_title = content.title
    if ctype == "tv" and content.season is not None and content.episode is not None:
        display_title = f"{content.title} S{content.season:02d}E{content.episode:02d}"
    content_key = make_key(content.imdb_id or content.tmdb_id, ctype, content.season, content.episode)
    variant_selection = payload.get("variant_selection", False)
    quality = payload.get("quality") if variant_selection else None
    audio_group = payload.get("audio_group") if variant_selection else None
    if variant_selection and not quality:
        raise HTTPException(400, "Selected video quality is missing")

    if expected_mode == "hls":
        probe = probe_cache.get(addon_module.probe_cache_key(provider, content))
        if probe is not None and getattr(probe, "available", False) and getattr(probe, "playlist_url", None):
            variants = getattr(probe, "variants", [])
            selected_variant = (
                _find_hls_variant(variants, quality, audio_group)
                if variant_selection
                else None
            )
            if variant_selection and selected_variant is None:
                raise HTTPException(502, f"Selected quality {quality} is no longer available")
            return RedirectResponse(
                register_hls_session(
                    probe.playlist_url,
                    provider,
                    request,
                    variants=variants,
                    selected_variant=selected_variant,
                ),
                status_code=307,
            )
        job = ensure_job(
            content_key,
            "hls",
            content.tmdb_id,
            ctype,
            content.season,
            content.episode,
            display_title,
            provider=provider,
            quality=quality,
            variant_selection=variant_selection,
            audio_group=audio_group,
        )
        await _await_play_job(job)
        if job.status != "ready" or not job.source_url:
            raise HTTPException(502, job.error or "HLS capture failed")
        variants = job.media.get("variants", [])
        selected_variant = (
            _find_hls_variant(variants, quality, audio_group)
            if variant_selection
            else None
        )
        if variant_selection and selected_variant is None:
            raise HTTPException(502, f"Selected quality {quality} is no longer available")
        return RedirectResponse(
            register_hls_session(
                job.source_url,
                provider,
                request,
                variants=variants,
                selected_variant=selected_variant,
            ),
            status_code=307,
        )

    library_key = (
        _variant_cache_key(content_key, provider, quality, audio_group)
        if variant_selection
        else content_key
    )
    entry = library.get(library_key) if variant_selection else None
    if entry:
        path = Path(entry["path"])
        url = f"{base_url(request)}/media/{entry['id']}/{quote(path.name)}"
        if cfg["api_key"]:
            url += f"?key={quote(cfg['api_key'])}"
        return RedirectResponse(url, status_code=307)

    job = ensure_job(
        content_key,
        "download",
        content.tmdb_id,
        ctype,
        content.season,
        content.episode,
        display_title,
        provider=provider,
        quality=quality,
        variant_selection=variant_selection,
        audio_group=audio_group,
    )
    await _await_play_job(job)
    entry = job.entry or (library.get(job.library_key) if job.status == "ready" else None)
    if job.status != "ready" or not entry:
        raise HTTPException(502, job.error or "Download failed")
    path = Path(entry["path"])
    url = f"{base_url(request)}/media/{entry['id']}/{quote(path.name)}"
    if cfg["api_key"]:
        url += f"?key={quote(cfg['api_key'])}"
    return RedirectResponse(url, status_code=307)


@app.get("/play/hls/{provider}/{token}")
async def play_hls(request: Request, provider: str, token: str):
    return await _serve_play(request, provider, token, "hls")


@app.get("/play/download/{provider}/{token}")
async def play_download(request: Request, provider: str, token: str):
    return await _serve_play(request, provider, token, "download")


# ---- Main API -------------------------------------------------------------- #


async def _resolve_stream_request(
    tmdb_id: str | None,
    imdb_id: str | None,
    media_type: str,
    season: int | None,
    episode: int | None,
) -> tuple[str, int | None, int | None, str, str, str]:
    ctype = "tv" if media_type in ("tv", "series", "show") else "movie"
    if ctype == "tv" and (season is None or episode is None):
        raise HTTPException(400, "season and episode are required for type=tv")

    if imdb_id:
        meta = {"imdb_id": imdb_id, "title": imdb_id}
    elif tmdb_id and tmdb_id.startswith("tt"):
        meta = {"imdb_id": tmdb_id, "title": tmdb_id}
    elif tmdb_id:
        meta = await tmdb_lookup(tmdb_id, ctype, cfg["tmdb_api_key"], cfg["tmdb_language"])
    else:
        raise HTTPException(400, "tmdb_id or imdb_id is required")

    source_id = tmdb_id or imdb_id
    if source_id is None:
        raise HTTPException(400, "tmdb_id is required for the downloader")

    title = meta["title"]
    if ctype == "tv":
        title = f"{title} S{season:02d}E{episode:02d}"
    content_key = make_key(meta["imdb_id"], ctype, season, episode)
    return ctype, season, episode, title, content_key, source_id


async def _await_job(job: Job, wait: int) -> None:
    if job.status in ("queued", "downloading") and wait > 0:
        try:
            await asyncio.wait_for(job.event.wait(), timeout=min(wait, 120))
        except TimeoutError:
            pass


def _stream_response(
    *,
    mode: str,
    status: str,
    content_key: str,
    title: str,
    request: Request,
    error: str | None = None,
    entry: dict | None = None,
    job: Job | None = None,
) -> dict[str, Any]:
    streams: list[dict] = []
    if mode == "download" and entry:
        streams = build_download_stream(entry, request)
    elif mode == "hls" and job and job.source_url:
        streams = build_hls_stream(job, request, title)
    return {
        "mode": mode,
        "status": status,
        "key": content_key,
        "title": title,
        "error": error,
        "streams": streams,
    }


@app.get("/api/streams/hls")
async def streams_hls(
    request: Request,
    tmdb_id: str | None = None,
    imdb_id: str | None = None,
    media_type: str = Query("movie", alias="type"),
    season: int | None = None,
    episode: int | None = None,
    wait: int = 0,
):
    check_key(request)
    ctype, season, episode, title, content_key, source_id = await _resolve_stream_request(
        tmdb_id, imdb_id, media_type, season, episode
    )

    job = ensure_job(content_key, "hls", source_id, ctype, season, episode, title)
    await _await_job(job, wait)

    if job.status == "failed":
        return _stream_response(
            mode="hls",
            status="failed",
            content_key=content_key,
            title=title,
            request=request,
            error=job.error,
            job=job,
        )
    return _stream_response(
        mode="hls",
        status=job.status,
        content_key=content_key,
        title=title,
        request=request,
        job=job,
    )


@app.get("/api/streams/download")
async def streams_download(
    request: Request,
    tmdb_id: str | None = None,
    imdb_id: str | None = None,
    media_type: str = Query("movie", alias="type"),
    season: int | None = None,
    episode: int | None = None,
    wait: int = 0,
):
    check_key(request)
    ctype, season, episode, title, content_key, source_id = await _resolve_stream_request(
        tmdb_id, imdb_id, media_type, season, episode
    )

    entry = library.get(content_key)
    if entry:
        await ensure_entry_media(entry)
        return _stream_response(
            mode="download",
            status="ready",
            content_key=content_key,
            title=title,
            request=request,
            entry=entry,
        )

    job = ensure_job(content_key, "download", source_id, ctype, season, episode, title)
    await _await_job(job, wait)

    entry = library.get(content_key)
    if entry:
        await ensure_entry_media(entry)
        return _stream_response(
            mode="download",
            status="ready",
            content_key=content_key,
            title=title,
            request=request,
            entry=entry,
            job=job,
        )
    if job.status == "failed":
        return _stream_response(
            mode="download",
            status="failed",
            content_key=content_key,
            title=title,
            request=request,
            error=job.error,
            job=job,
        )
    return _stream_response(
        mode="download",
        status=job.status,
        content_key=content_key,
        title=title,
        request=request,
        job=job,
    )


@app.get("/api/streams")
async def streams_default(
    request: Request,
    tmdb_id: str | None = None,
    imdb_id: str | None = None,
    media_type: str = Query("movie", alias="type"),
    season: int | None = None,
    episode: int | None = None,
    wait: int = 0,
):
    if cfg.get("download_file_before", False):
        return await streams_download(request, tmdb_id, imdb_id, media_type, season, episode, wait)
    return await streams_hls(request, tmdb_id, imdb_id, media_type, season, episode, wait)


@app.get("/api/library")
async def api_library(request: Request):
    check_key(request)
    return list(library.items.values())


@app.get("/api/jobs")
async def api_jobs(request: Request):
    check_key(request)
    return [
        {
            "job_key": j.job_key,
            "key": j.content_key,
            "mode": j.mode,
            "status": j.status,
            "error": j.error,
            "created": int(j.created),
        }
        for j in jobs.values()
    ]


# ---- HLS proxy (playlist + segments) -------------------------------------- #


@app.get("/hls/{session_id}/{resource}")
async def hls(
    session_id: str,
    resource: str,
    request: Request,
):
    check_key(request)
    _cleanup_hls_sessions()
    session = hls_sessions.get(session_id)
    if not session:
        raise HTTPException(404, "HLS session expired")

    upstream_url = _decode_hls_resource(resource)
    parsed = urlsplit(upstream_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise HTTPException(400, "Invalid HLS destination")
    if parsed.hostname not in session["allowed_hosts"]:
        raise HTTPException(403, "HLS destination not authorized")

    session["last_access"] = time.time()
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=10.0),
            follow_redirects=False,
        ) as client:
            header_sets = session["header_sets"]
            host_index = session["host_header_index"]
            first = host_index.get(parsed.hostname, 0)
            order = [first] + [i for i in range(len(header_sets)) if i != first]
            upstream = None
            range_header = request.headers.get("range")
            for index in order:
                referer, origin = header_sets[index]
                upstream = await client.get(
                    upstream_url,
                    headers=_hls_request_headers(referer, origin, range_header),
                )
                if upstream.status_code != 403:
                    host_index[parsed.hostname] = index
                    break

            # m3u8 proxies sometimes return a 307 to a neighboring node on the
            # same domain; follow it (up to 3 hops, same-site hosts only).
            for _ in range(3):
                location = upstream.headers.get("location")
                if not (300 <= upstream.status_code < 400 and location):
                    break
                target = urljoin(upstream_url, location)
                target_parts = urlsplit(target)
                if (
                    target_parts.scheme != "https"
                    or not target_parts.hostname
                    or not (
                        target_parts.hostname in session["allowed_hosts"]
                        or _same_site(target_parts.hostname, parsed.hostname)
                    )
                ):
                    break
                session["allowed_hosts"].add(target_parts.hostname)
                upstream_url, parsed = target, target_parts
                referer, origin = header_sets[host_index.get(parsed.hostname, order[0])]
                upstream = await client.get(
                    upstream_url,
                    headers=_hls_request_headers(referer, origin, range_header),
                )
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"HLS source unreachable: {exc}") from exc

    content_type = upstream.headers.get("content-type", "")
    is_mp4_proxy = parsed.path.rstrip("/").rsplit("/", 1)[-1].lower() == "mp4-proxy"
    decoded_transport_stream = None
    if (
        upstream.status_code == 200
        and not upstream.headers.get("content-range")
        and is_mp4_proxy
    ):
        decoded_transport_stream = _extract_jpeg_prefixed_mpeg_ts(upstream.content)

    if cfg.get("hls_debug", False):
        origin = request.headers.get("origin", "-")
        if origin != "-":
            origin_parts = urlsplit(origin)
            scheme = origin_parts.scheme if origin_parts.scheme in {"http", "https"} else "unknown"
            origin = f"{scheme}://{origin_parts.hostname or 'unknown'}"
        range_header = request.headers.get("range", "-")
        if not re.fullmatch(r"bytes=\d*-\d*(?:,\d*-\d*)*", range_header):
            range_header = "invalid" if range_header != "-" else "-"
        safe_content_type = _safe_content_type(content_type)
        payload_kind = (
            "jpeg-prefixed-mpeg-ts"
            if decoded_transport_stream is not None
            else _hls_payload_kind(upstream.content)
        )
        log.info(
            "HLS proxy response upstream=%s status=%d type=%s bytes=%d payload=%s origin=%s range=%s",
            _safe_upstream_label(upstream_url),
            upstream.status_code,
            safe_content_type,
            len(upstream.content),
            payload_kind,
            origin,
            range_header,
        )
        if (
            upstream.status_code < 400
            and (
                payload_kind in {"html", "json"}
                or safe_content_type == "text/html"
                or safe_content_type == "application/json"
                or safe_content_type.endswith("+json")
            )
        ):
            log.warning(
                "HLS proxy received a non-media-looking response from %s: type=%s payload=%s bytes=%d",
                _safe_upstream_label(upstream_url),
                safe_content_type,
                payload_kind,
                len(upstream.content),
            )

    if upstream.status_code >= 400:
        return Response(
            upstream.content,
            status_code=upstream.status_code,
            headers=_hls_response_headers(upstream),
        )
    if 300 <= upstream.status_code < 400:
        raise HTTPException(502, "HLS redirect rejected")


    is_playlist = (
        parsed.path.lower().endswith((".m3u8", ".m3u"))
        or "mpegurl" in content_type.lower()
        or upstream.content.startswith(b"#EXTM3U")
    )
    if not is_playlist:
        response_content = upstream.content
        response_type = content_type or "application/octet-stream"
        response_headers = _hls_response_headers(upstream)
        if decoded_transport_stream is not None:
            response_content = decoded_transport_stream
            response_type = "video/mp2t"
            response_headers.pop("accept-ranges", None)
            response_headers.pop("etag", None)
            if cfg.get("hls_debug", False):
                log.info(
                    "HLS proxy decoded upstream=%s wrapper_bytes=%d media_bytes=%d type=video/mp2t",
                    _safe_upstream_label(upstream_url),
                    len(upstream.content) - len(decoded_transport_stream),
                    len(decoded_transport_stream),
                )
        return Response(
            response_content,
            status_code=upstream.status_code,
            media_type=response_type,
            headers=response_headers,
        )

    text = upstream.content.decode("utf-8", errors="replace")
    variant_filter = session.get("variant_filter")
    if variant_filter and "#EXT-X-STREAM-INF:" in text:
        text = _filter_hls_master(
            text,
            upstream_url,
            variant_filter,
            session.get("variant_quality_filter"),
            selected_quality=session.get("selected_quality"),
            selected_audio_group=session.get("selected_audio_group"),
        )

    # Atlantic uses several CDNs/domains for child playlists and segments.
    # They become authorized only after appearing in a playlist from an
    # already-authorized domain.
    playlist_uris = re.findall(r'URI="([^"]+)"', text)
    playlist_uris.extend(
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    playlist_hosts = set()
    for uri in playlist_uris:
        target = urlsplit(urljoin(upstream_url, uri))
        if target.scheme == "https" and target.hostname:
            playlist_hosts.add(target.hostname)
    session["allowed_hosts"].update(playlist_hosts)

    # URI= attributes cover keys/maps, while plain URI lines cover segments
    # and child playlists.
    def rewrite_uri_attribute(match: re.Match[str]) -> str:
        target = urljoin(upstream_url, match.group(2))
        target_parts = urlsplit(target)
        if (
            target_parts.hostname not in session["allowed_hosts"]
            or target_parts.scheme != "https"
        ):
            raise HTTPException(403, "External HLS URI not authorized")
        return f"{match.group(1)}{_hls_proxy_url(request, session_id, target)}{match.group(3)}"

    text = re.sub(r'(URI=")([^"]+)(")', rewrite_uri_attribute, text)
    lines = []
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            target = urljoin(upstream_url, stripped)
            target_parts = urlsplit(target)
            if (
                target_parts.hostname not in session["allowed_hosts"]
                or target_parts.scheme != "https"
            ):
                raise HTTPException(403, "External HLS URI not authorized")
            line = line.replace(stripped, _hls_proxy_url(request, session_id, target), 1)
        lines.append(line)
    return Response(
        "".join(lines),
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store"},
    )


# ---- File streaming (HTTP Range) ------------------------------------------- #


def _iter_file(path: Path, start: int, length: int, chunk: int = 1024 * 1024):
    with open(path, "rb") as f:
        f.seek(start)
        remaining = length
        while remaining > 0:
            data = f.read(min(chunk, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


@app.api_route("/media/{file_id}/{filename:path}", methods=["GET", "HEAD"])
async def media(file_id: str, filename: str, request: Request):
    check_key(request)
    entry = library.by_id(file_id)
    if not entry:
        raise HTTPException(404, "Unknown file")

    path = Path(entry["path"])
    size = path.stat().st_size
    ctype = "video/mp4" if path.suffix.lower() == ".mp4" else "video/x-matroska"

    start, end, status = 0, size - 1, 200
    headers = {"Accept-Ranges": "bytes"}

    range_header = request.headers.get("range")
    if range_header:
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
        if not m or (m.group(1) == "" and m.group(2) == ""):
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        s, e = m.groups()
        if s == "":  # Suffix: the last N bytes
            start = max(size - int(e), 0)
        else:
            start = int(s)
            if e:
                end = min(int(e), size - 1)
        if start >= size or start > end:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    length = end - start + 1
    headers["Content-Length"] = str(length)

    if request.method == "HEAD":
        return Response(status_code=status, headers=headers, media_type=ctype)

    return StreamingResponse(
        _iter_file(path, start, length), status_code=status, headers=headers, media_type=ctype
    )


# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    ip = local_ip()
    shown = (cfg["public_url"] or f"http://{ip}:{cfg['port']}").rstrip("/")
    log.info("Server listening at %s (bind=%s:%s)", shown, cfg["host"], cfg["port"])
    log.info("Nuvio plugin manifest: %s/plugin/manifest.json", shown)
    log.info("Download directory: %s", DOWNLOAD_DIR)
    uvicorn.run(app, host=cfg["host"], port=int(cfg["port"]), log_level="info")
