import asyncio
import base64
import binascii
import ipaddress
import json
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from configuration import load_config
from metadata import tmdb_lookup
from providers import known_provider_ids, provider_source_config

log = logging.getLogger(__name__)

# Advertising and tracking domains to block
ADS_AND_TRACKING_DOMAINS = [
    "aliexpress", "histats", "adexchangerapid", "pubtrk", "alicdn",
    "google", "aidcgroup", "alilog", "gstatic", "googleapis", "click"
]


def is_tracking_request(url: str) -> bool:
    """Return whether the URL belongs to an advertising or tracking domain."""
    return any(domain in url for domain in ADS_AND_TRACKING_DOMAINS)


def _safe_component(value: str, fallback: str) -> str:
    """Convert an external title into a safe folder/file name."""
    component = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return component or fallback


def _detect_quality_hint(*sources: str) -> str | None:
    haystack = " ".join(s.lower() for s in sources if isinstance(s, str))
    if re.search(r"2160p|\b4k\b|\buhd\b", haystack):
        return "4K"
    for quality in ("1080p", "720p", "480p"):
        if quality in haystack:
            return quality
    height = re.search(r"(\d{3,4})p", haystack)
    if height:
        value = int(height.group(1))
        return "4K" if value >= 2160 else f"{value}p"
    return None

async def _is_hls_playlist_response(response) -> bool:
    """Return whether a network response is an HLS playlist (.m3u8)."""
    resource_type = response.request.resource_type
    headers = response.headers
    content_type = headers.get("content-type", "").lower()
    raw_content_length = headers.get("content-length", "")
    try:
        content_length = int(raw_content_length)
    except ValueError:
        content_length = None

    path = response.url.lower().split("?", 1)[0]
    if path.endswith((".m3u8", ".m3u")) or "m3u8" in path.rsplit("/", 1)[-1]:
        return True

    if "mpegurl" in content_type:
        return True

    # Last resort: inspect generic responses, such as XHRs with no extension.
    if resource_type not in ("xhr", "fetch", "media", "other"):
        return False
    if content_type and not content_type.startswith(
        ("text/plain", "application/octet-stream")
    ):
        return False
    if content_length is not None and content_length > 2_000_000:
        return False
    try:
        body = await response.body()
    except PlaywrightError:
        return False

    return body.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U")


def _hls_embedded_headers(url: str) -> dict[str, str]:
    """Extract the headers (origin/referer) encoded in Atlantic's `q` parameter
    (base64url JSON, `h` key). Segment CDNs require these values and return 403 otherwise."""
    try:
        q = parse_qs(urlsplit(url).query).get("q", [""])[0]
        if not q:
            return {}
        payload = json.loads(base64.urlsafe_b64decode(q + "=" * (-len(q) % 4)))
        headers = payload.get("h", {}) if isinstance(payload, dict) else {}
        return {
            k.lower(): v for k, v in headers.items()
            if isinstance(k, str) and isinstance(v, str) and v
        }
    except (AttributeError, TypeError, ValueError, binascii.Error):
        return {}


def hls_header_sets(url: str, provider: str) -> list[tuple[str | None, str | None]]:
    """Build ordered Referer/Origin combinations for HLS requests.

    Some CDNs require the provider site's origin; others reject foreign
    Referer headers. Embedded headers are tried alongside these fallbacks."""
    source = provider_source_config(provider)
    provider_base_url = source.base_url
    sets: list[tuple[str | None, str | None]] = [
        (provider_base_url, provider_base_url.rstrip("/"))
    ]
    embedded = _hls_embedded_headers(url)
    referer = embedded.get("referer")
    origin = embedded.get("origin")
    if referer or origin:
        candidate = (
            referer or (origin or "") + "/",
            origin or (referer or "").rstrip("/"),
        )
        if candidate not in sets:
            sets.append(candidate)

    # A request without Referer/Origin is also a valid option. The source
    # setting controls whether it is tried before or after site headers.
    if source.hls_referer:
        sets.append((None, None))
    else:
        sets.insert(0, (None, None))
    return sets


_HLS_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _parse_hls_attrs(line: str) -> dict[str, str]:
    return {k: v.strip('"') for k, v in _HLS_ATTR_RE.findall(line.split(":", 1)[1])}


def hls_master_variants(
    master_text: str, master_url: str, max_height: int = 1080
) -> list[dict]:
    """List master HLS variants (height, bandwidth, codecs, url, audio_url),
    sorted by preference: 1080p first, then descending lower qualities,
    then any higher qualities, then unknown height."""
    lines = [l.strip() for l in master_text.splitlines() if l.strip()]

    audio_groups: dict[str, dict[str, str | None]] = {}
    for line in lines:
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = _parse_hls_attrs(line)
            if attrs.get("TYPE") != "AUDIO":
                continue
            group = attrs.get("GROUP-ID", "")
            audio_info = {
                "url": urljoin(master_url, attrs["URI"]) if attrs.get("URI") else None,
                "name": attrs.get("NAME"),
                "channels": attrs.get("CHANNELS"),
                "language": attrs.get("LANGUAGE"),
                "characteristics": attrs.get("CHARACTERISTICS"),
                "default": attrs.get("DEFAULT"),
                "autoselect": attrs.get("AUTOSELECT"),
            }
            current = audio_groups.get(group)
            if current is None or (
                audio_info["default"] == "YES" and current["default"] != "YES"
            ):
                audio_groups[group] = audio_info

    variants: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        uri = next((l for l in lines[index + 1:] if not l.startswith("#")), None)
        if not uri:
            continue
        url = urljoin(master_url, uri)
        attrs = _parse_hls_attrs(line)
        audio_group = attrs.get("AUDIO", "")
        identity = (url, audio_group)
        if identity in seen:
            continue
        seen.add(identity)

        label = re.search(r"(\d{3,4})p", f"{attrs.get('NAME', '')} {uri}".lower())
        height: int | None = int(label.group(1)) if label else None
        resolution = re.fullmatch(r"(\d+)x(\d+)", attrs.get("RESOLUTION", ""))
        width = int(resolution.group(1)) if resolution else None
        pixel_height = int(resolution.group(2)) if resolution else None
        if height is None and resolution:
            # Widescreen movies (1920x804) remain "1080p".
            height = max(pixel_height, round(width * 9 / 16))
        bandwidth_raw = attrs.get("BANDWIDTH", "")
        bandwidth = int(bandwidth_raw) if bandwidth_raw.isdigit() else 0
        audio_info = audio_groups.get(audio_group, {})
        variants.append({
            "height": height,
            "width": width,
            "pixel_height": pixel_height,
            "resolution": attrs.get("RESOLUTION") or None,
            "bandwidth": bandwidth,
            "codecs": attrs.get("CODECS", ""),
            "url": url,
            "audio_group": audio_group or None,
            "audio_url": audio_info.get("url"),
            "audio_name": audio_info.get("name"),
            "audio_channels": audio_info.get("channels"),
            "audio_language": audio_info.get("language"),
            "audio_characteristics": audio_info.get("characteristics"),
            "audio_default": audio_info.get("default"),
            "audio_autoselect": audio_info.get("autoselect"),
        })

    def preference(item: dict):
        height, bandwidth = item["height"], item["bandwidth"]
        if height is None:
            return (2, 0, -bandwidth)
        if height <= max_height:
            return (0, -height, -bandwidth)
        return (1, height, -bandwidth)

    variants.sort(key=preference)
    return variants


def _hls_variant_candidates(
    master_text: str, master_url: str, max_height: int = 1080
) -> list[tuple[int | None, str, str | None, str | None]]:
    """Return variants as (height, url, audio_url, audio_group), in priority order."""
    return [
        (v["height"], v["url"], v["audio_url"], v["audio_group"])
        for v in hls_master_variants(master_text, master_url, max_height)
        if is_safe_hls_url(v["url"])
    ]


def _is_valid_hls_text(content: str) -> bool:
    return content.lstrip("\ufeff \t\r\n").startswith("#EXTM3U")


def is_hls_media_playlist(content: str) -> bool:
    return _is_valid_hls_text(content) and any(
        marker in content
        for marker in ("#EXTINF:", "#EXT-X-TARGETDURATION:", "#EXT-X-PART:")
    )


def _hls_playlist_duration(content: str) -> int | None:
    durations = re.findall(r"#EXTINF:(\d+(?:\.\d+)?)", content)
    return int(sum(map(float, durations))) if durations else None


def _safe_url_label(url: str) -> str:
    """Return a resource label for logs without path tokens or query parameters."""
    parsed = urlsplit(url)
    basename = parsed.path.rstrip("/").rsplit("/", 1)[-1].lower()
    resource = "playlist" if basename.endswith((".m3u8", ".m3u")) else "resource"
    return f"{parsed.hostname or 'unknown'}/{resource}"


def _redact_urls(text: str) -> str:
    return re.sub(
        r"""https?://[^\s"'<>]+""",
        lambda match: _safe_url_label(match.group(0)),
        text,
    )


def is_safe_hls_url(url: str) -> bool:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return False
    host = parsed.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return False
    try:
        if not ipaddress.ip_address(host).is_global:
            return False
    except ValueError:
        pass
    return True


def _quality_for_height(height: int | None) -> str | None:
    if height is None:
        return None
    return "4K" if height >= 2160 else f"{height}p"


async def _fetch_hls_playlist(
    client: httpx.AsyncClient,
    url: str,
    header_sets: list[tuple[str | None, str | None]],
    provider: str = "unknown",
) -> httpx.Response:
    """Fetch a playlist, rotating headers on 403 and retrying transient failures once."""
    response: httpx.Response | None = None
    attempts = 0
    for referer, origin in header_sets:
        for attempt in range(2):
            attempts += 1
            try:
                response = await client.get(
                    url,
                    headers={
                        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0",
                        "Accept": "*/*",
                        **({"Referer": referer} if referer else {}),
                        **({"Origin": origin} if origin else {}),
                    },
                    follow_redirects=True,
                )
            except httpx.HTTPError as exc:
                if attempt == 0:
                    await asyncio.sleep(0.2)
                    continue
                log.warning(
                    "HLS playlist request failed provider=%s resource=%s attempts=%d error_type=%s",
                    provider,
                    _safe_url_label(url),
                    attempts,
                    type(exc).__name__,
                )
                raise

            if response.status_code == 403:
                break
            if response.status_code in (502, 503, 504) and attempt == 0:
                await asyncio.sleep(0.2)
                continue
            level = logging.WARNING if response.status_code >= 400 else logging.INFO
            log.log(
                level,
                "HLS playlist response provider=%s status=%d attempts=%d resource=%s",
                provider,
                response.status_code,
                attempts,
                _safe_url_label(str(getattr(response, "url", url))),
            )
            return response
        if response is not None and response.status_code != 403:
            level = logging.WARNING if response.status_code >= 400 else logging.INFO
            log.log(
                level,
                "HLS playlist response provider=%s status=%d attempts=%d resource=%s",
                provider,
                response.status_code,
                attempts,
                _safe_url_label(str(getattr(response, "url", url))),
            )
            return response
    assert response is not None
    log.warning(
        "HLS playlist response provider=%s status=%d attempts=%d resource=%s",
        provider,
        response.status_code,
        attempts,
        _safe_url_label(str(getattr(response, "url", url))),
    )
    return response


async def _validate_hls_candidate(
    client: httpx.AsyncClient, candidate: dict[str, str], provider: str
) -> dict[str, Any] | None:
    """Return a usable master or media playlist for one captured candidate."""
    url = candidate["url"]
    if not is_safe_hls_url(url):
        return None

    content = candidate["content"]
    if not _is_valid_hls_text(content):
        return None

    variants = hls_master_variants(content, url)
    if not variants:
        try:
            response = await _fetch_hls_playlist(
                client, url, hls_header_sets(url, provider), provider
            )
        except httpx.HTTPError:
            return None
        if response.is_success and is_hls_media_playlist(response.text):
            return {
                "playlist_url": url,
                "content": response.text,
                "quality": _detect_quality_hint(url, response.text),
            }
        return None

    working_variants: list[tuple[dict, str]] = []
    header_sets = hls_header_sets(url, provider)
    for variant in variants:
        if not is_safe_hls_url(variant["url"]):
            continue
        try:
            response = await _fetch_hls_playlist(
                client, variant["url"], header_sets, provider
            )
        except httpx.HTTPError:
            continue
        if response.is_success and is_hls_media_playlist(response.text):
            working_variants.append((variant, response.text))

    if not working_variants:
        return None

    quality_options = [
        {
            "url": variant["url"],
            "quality": _quality_for_height(variant["height"])
            or _detect_quality_hint(variant["url"])
            or "Auto",
            "height": variant["height"],
            "width": variant["width"],
            "pixel_height": variant["pixel_height"],
            "resolution": variant["resolution"],
            "bandwidth": variant["bandwidth"],
            "codecs": variant["codecs"],
            "audio_group": variant["audio_group"],
            "audio_url": variant["audio_url"],
            "audio_name": variant["audio_name"],
            "audio_channels": variant["audio_channels"],
            "audio_language": variant["audio_language"],
            "audio_characteristics": variant["audio_characteristics"],
            "audio_default": variant["audio_default"],
            "audio_autoselect": variant["audio_autoselect"],
            "duration": _hls_playlist_duration(media_text),
        }
        for variant, media_text in working_variants
    ]
    return {
        "playlist_url": url,
        "content": content,
        "quality": quality_options[0]["quality"],
        "variants": quality_options,
    }


async def _select_playable_hls_candidate(
    candidates: list[dict[str, str]], provider: str
) -> dict[str, Any]:
    """Select the first captured playlist with at least one working rendition."""
    log.info(
        "Validating captured HLS playlists provider=%s candidates=%d",
        provider,
        len(candidates),
    )
    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
        for candidate in candidates:
            selected = await _validate_hls_candidate(client, candidate, provider)
            if selected is not None:
                return selected
    raise RuntimeError("Captured HLS playlists, but none had a reachable media rendition.")


async def _run_ffmpeg(
    target: str, audio_target: str | None, output_path: Path, request_headers: str
) -> None:
    # `-extension_picky 0`: Atlantic segments have no extension
    # (`.../s?data=...`) and FFmpeg >= 5.1 rejects them otherwise ("Invalid data found").
    input_options = [
        "-extension_picky", "0",
        "-user_agent", "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0",
        *(["-headers", request_headers] if request_headers else []),
    ]
    inputs = [*input_options, "-i", target]
    maps = ["-map", "0:v:0", "-map", "0:a?"]
    if audio_target:
        inputs += [*input_options, "-i", audio_target]
        maps = ["-map", "0:v:0", "-map", "1:a:0"]

    # Do not force `-bsf:a aac_adtstoasc`: it makes FFmpeg fail when audio is
    # not AAC ADTS (mp3, opus...). The MP4 muxer adds it automatically if needed.
    # `-map` avoids including tracks (WebVTT subtitles...) incompatible with MP4.
    ffmpeg_arguments = [
        "ffmpeg",
        "-y",
        *inputs,
        *maps,
        "-c", "copy",
        "-movflags", "+faststart",
        str(output_path)
    ]

    ffmpeg_process = await asyncio.create_subprocess_exec(
        *ffmpeg_arguments,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )

    # Keep the tail of FFmpeg diagnostics for actionable errors without flooding logs.
    assert ffmpeg_process.stderr is not None
    last_lines: list[str] = []
    while True:
        line = await ffmpeg_process.stderr.readline()
        if not line:
            break

        output_text = _redact_urls(line.decode('utf-8', errors='replace').strip())
        if output_text:
            last_lines = (last_lines + [output_text])[-8:]

    await ffmpeg_process.wait()

    if ffmpeg_process.returncode != 0:
        details = " | ".join(last_lines)
        raise RuntimeError(
            f"Download failed (FFmpeg exit code: {ffmpeg_process.returncode}). {details}"
        )
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise RuntimeError(f"FFmpeg did not create a valid video file: {output_path}")



async def _download_from_stream(
    target: str,
    output_path: Path,
    provider: str,
    master_content: str | None = None,
    requested_quality: str | None = None,
    requested_audio_group: str | None = None,
) -> str | None:
    """Download the requested quality exactly, or use automatic fallback when unset.
    Return the downloaded quality (e.g. "1080p") when known."""
    header_blobs = [
        (f"Referer: {ref}\r\n" if ref else "") + (f"Origin: {org}\r\n" if org else "")
        for ref, org in hls_header_sets(target, provider)
    ]

    candidates: list[tuple[int | None, str, str | None, str | None]] = []
    if master_content and "#EXT-X-STREAM-INF" in master_content:
        candidates = _hls_variant_candidates(master_content, target)
    if requested_quality:
        candidates = [
            candidate
            for candidate in candidates
            if (
                _quality_for_height(candidate[0])
                or _detect_quality_hint(candidate[1])
                or "Auto"
            )
            == requested_quality
            and (
                requested_audio_group is None
                or candidate[3] == requested_audio_group
            )
        ][:1]
        if not candidates:
            raise RuntimeError(
                f"Selected quality {requested_quality} is not available in the HLS master."
            )
    else:
        # Last resort: let FFmpeg choose from the master playlist.
        candidates.append((None, target, None, None))

    last_error: RuntimeError | None = None
    for height, url, audio_url, _audio_group in candidates:
        label = _quality_for_height(height) or _detect_quality_hint(url) or "automatic quality"
        log.info("Download attempt provider=%s quality=%s", provider, label)
        for request_headers in header_blobs:
            try:
                await _run_ffmpeg(url, audio_url, output_path, request_headers)
                return _quality_for_height(height) or _detect_quality_hint(url)
            except RuntimeError as exc:
                last_error = exc
                log.warning(
                    "Download attempt failed provider=%s quality=%s error=%s",
                    provider,
                    label,
                    _redact_urls(str(exc)),
                )
                output_path.unlink(missing_ok=True)

    assert last_error is not None
    raise last_error

async def extract_video_stream(
    provider: str,
    tmdb_id: str,
    content_type: str = "movie",
    season: int | None = None,
    episode: int | None = None,
    output_dir: str | Path | None = None,
    stream_only: bool = False,
    quality: str | None = None,
    audio_group: str | None = None,
) -> Path | str | dict:
    target_playlist_url: str | None = None
    playlist_candidates: list[dict[str, str]] = []
    seen_playlist_urls: set[str] = set()
    upstream_failures: set[tuple[str, int]] = set()
    first_candidate_at: float | None = None

    content_type = "tv" if content_type in ("tv", "series", "show") else "movie"
    is_tv = content_type == "tv"

    if provider not in known_provider_ids():
        raise ValueError(f"Unsupported provider: {provider}")
    source = provider_source_config(provider)

    cfg = load_config()
    tmdb_data = await tmdb_lookup(tmdb_id, content_type, cfg['tmdb_api_key'], cfg['tmdb_language'])

    if source.tmdb_supported:
        db_id = tmdb_id
    else:
        db_id = tmdb_data['imdb_id']

    # 1. Validate and build URLs based on the content type
    if is_tv:
        if season is None or episode is None:
            raise ValueError("Season and episode are required for a series.")
        video_player_url = source.tv_url.format(db_id, season, episode)
        default_filename = f"{tmdb_data['title']} S{season:02d} E{episode:02d}.mp4"
    else:
        video_player_url = source.movie_url.format(db_id)
        default_filename = f"{tmdb_data['title']}.mp4"

    # Title/filename come from the TMDB lookup; quality is refined later
    # from the intercepted HLS playlist / download.
    output_filename = default_filename
    if quality and not stream_only:
        stem = Path(default_filename).stem
        suffix = Path(default_filename).suffix or ".mp4"
        output_filename = _safe_component(f"{stem} [{quality}]{suffix}", default_filename)
    media_title = tmdb_data['title']
    quality_hint = None

    download_root = Path(output_dir) if output_dir is not None else Path(__file__).resolve().parent / "downloads"

    log.info("Starting provider capture provider=%s media_type=%s", provider, content_type)

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        browser_context = await browser.new_context(
            viewport={"width": 1280, "height": 720},
            locale="fr-FR"
        )

        dl_output_path: Path | None = None
        if not stream_only:
            media_folder = _safe_component(media_title, db_id)
            if is_tv:
                destination_dir = download_root / "TV Shows" / media_folder / f"Season {season:02d}" / provider
            else:
                destination_dir = download_root / "Movies" / media_folder / provider
            destination_dir.mkdir(parents=True, exist_ok=True)
            dl_output_path = destination_dir / _safe_component(output_filename, default_filename)

        # 3. Bypass anti-debugging protections
        async def bypass_anti_debugging(route):
            await route.fulfill(status=200, content_type="application/javascript", body="/* neutralised */")

        await browser_context.route(re.compile(r".*disable-devtool.*\.js.*"), bypass_anti_debugging)

        # 4. Intercept network requests to capture the video stream
        marker_config = source.url_markers
        markers = (marker_config,) if isinstance(marker_config, str) else marker_config

        async def intercept_network_response(response):
            nonlocal first_candidate_at
            if is_tracking_request(response.url):
                return

            marker_match = all(marker in response.url for marker in markers)
            if markers and not marker_match:
                return

            try:
                if response.status >= 500:
                    label = _safe_url_label(response.url)
                    key = (label, response.status)
                    if key not in upstream_failures and len(upstream_failures) < 20:
                        upstream_failures.add(key)
                        log.warning(
                            "Provider HLS response provider=%s status=%d resource=%s",
                            provider,
                            response.status,
                            label,
                        )
                    return
                if response.status != 200:
                    return
                if len(playlist_candidates) >= 20:
                    return
                if not await _is_hls_playlist_response(response):
                    return

                content = await response.text()
                if not _is_valid_hls_text(content):
                    return
                if response.url in seen_playlist_urls:
                    return

                seen_playlist_urls.add(response.url)
                playlist_candidates.append({"url": response.url, "content": content})
                if first_candidate_at is None:
                    first_candidate_at = time.monotonic()

                kind = "master" if "#EXT-X-STREAM-INF" in content else "media"
                log.info(
                    "Provider HLS playlist captured provider=%s status=%d kind=%s resource=%s",
                    provider,
                    response.status,
                    kind,
                    _safe_url_label(response.url),
                )
            except PlaywrightError as exc:
                log.warning(
                    "Unable to inspect provider response provider=%s error=%s",
                    provider,
                    _redact_urls(str(exc)),
                )

        browser_context.on("response", intercept_network_response)

        page = await browser_context.new_page()
        # 5. Automatically close popup windows (advertising pop-ups)
        async def close_popup_tabs(new_page):
            try:
                await new_page.close()
            except PlaywrightError as exc:
                log.warning(
                    "Unable to close provider popup provider=%s error=%s",
                    provider,
                    _redact_urls(str(exc)),
                )

        browser_context.on("page", close_popup_tabs)

        player_response = await page.goto(
            video_player_url, wait_until="domcontentloaded"
        )
        if player_response is not None:
            log.info(
                "Provider page response provider=%s status=%d resource=%s",
                provider,
                player_response.status,
                _safe_url_label(video_player_url),
            )
        await asyncio.sleep(2)
        try:
            await page.mouse.click(640, 360)
        except PlaywrightError as exc:
            log.warning(
                "Provider player initialization failed provider=%s error=%s",
                provider,
                _redact_urls(str(exc)),
            )

        # Keep the page alive briefly after the first playlist so the site's
        # player can request an alternate master after its own CDN failures.
        try:
            wait_started = time.monotonic()
            grace_seconds = max(
                0.0, min(float(cfg.get("hls_candidate_grace_seconds", 6)), 30.0)
            )
            while time.monotonic() - wait_started < 120:
                if (
                    first_candidate_at is not None
                    and time.monotonic() - first_candidate_at >= grace_seconds
                ):
                    break
                await asyncio.sleep(0.2)
        finally:
            await browser_context.close()
            await browser.close()

    if not playlist_candidates:
        raise RuntimeError("Unable to retrieve the video stream link (M3U8).")

    selected_source: dict[str, Any] | None = None
    if stream_only:
        selected_source = await _select_playable_hls_candidate(playlist_candidates, provider)
        target_playlist_url = selected_source["playlist_url"]
        log.info(
            "Provider HLS probe complete provider=%s variants=%d selected_quality=%s",
            provider,
            len(selected_source.get("variants", [])),
            selected_source.get("quality") or "unknown",
        )
        quality_hint = selected_source["quality"] or quality_hint
    else:
        assert dl_output_path is not None
        log.info("Starting download provider=%s output=%s", provider, dl_output_path)
        last_error: RuntimeError | None = None
        for candidate in playlist_candidates:
            if not is_safe_hls_url(candidate["url"]):
                continue
            try:
                downloaded_quality = await _download_from_stream(
                    candidate["url"],
                    dl_output_path,
                    provider=provider,
                    master_content=candidate["content"],
                    requested_quality=quality,
                    requested_audio_group=audio_group,
                )
                target_playlist_url = candidate["url"]
                quality_hint = downloaded_quality or _detect_quality_hint(
                    candidate["url"], candidate["content"]
                ) or quality_hint
                break
            except RuntimeError as exc:
                last_error = exc
                dl_output_path.unlink(missing_ok=True)
        if target_playlist_url is None:
            if last_error is not None:
                raise last_error
            raise RuntimeError("No captured HLS playlist could be downloaded.")

    assert target_playlist_url is not None
    result = {
        "playlist_url": target_playlist_url,
        "provider": provider.upper(),
        "filename": _safe_component(output_filename, default_filename),
        "title": media_title,
        "quality": quality_hint,
        "variants": selected_source.get("variants", []) if selected_source else [],
    }
    if dl_output_path is not None:
        result["dl_output_path"] = dl_output_path
    return result
