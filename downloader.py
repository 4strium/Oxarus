import asyncio
import base64
import binascii
import hashlib
import ipaddress
import json
import logging
import re
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlsplit, urlunsplit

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


def hls_header_sets(
    url: str, provider: str, referer_url: str | None = None
) -> list[tuple[str | None, str | None]]:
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

    if referer_url:
        parts = urlsplit(referer_url)
        if parts.scheme == "https" and parts.hostname:
            origin = f"{parts.scheme}://{parts.netloc}"
            candidate = (referer_url.rstrip("/") + "/", origin)
            if candidate in sets:
                sets.remove(candidate)
            sets.insert(0, candidate)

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


def _inline_playlist_candidate(
    content: str,
    source_url: str,
    capture_source: str,
    candidate_id: str | None = None,
) -> dict[str, Any] | None:
    """Wrap a validated inline media playlist in a safe internal HTTPS URL."""
    if not isinstance(content, str) or len(content.encode("utf-8")) > 2_000_000:
        return None
    if not is_hls_media_playlist(content):
        return None
    try:
        source_parts = urlsplit(source_url)
    except ValueError:
        return None
    origin = urlunsplit((source_parts.scheme, source_parts.netloc, "/", "", ""))
    if source_parts.scheme != "https" or not is_safe_hls_url(origin):
        return None

    identifier = candidate_id or hashlib.sha256(content.encode()).hexdigest()[:24]
    virtual_url = urlunsplit(
        (
            "https",
            source_parts.netloc,
            f"/__oxarus_blob__/{quote(identifier, safe='')}.m3u8",
            "",
            "",
        )
    )
    return {
        "url": virtual_url,
        "content": content,
        "base_url": origin,
        "inline": True,
        "capture_source": capture_source,
    }


def _blob_playlist_candidate(blob_url: str, content: str) -> dict[str, Any] | None:
    """Turn a browser-local HLS Blob into a safe, stable internal playlist URL."""
    if not isinstance(blob_url, str) or not blob_url.startswith("blob:"):
        return None
    try:
        blob_parts = urlsplit(blob_url[5:])
    except ValueError:
        return None
    blob_id = blob_parts.path.rstrip("/").rsplit("/", 1)[-1]
    return _inline_playlist_candidate(
        content,
        urlunsplit((blob_parts.scheme, blob_parts.netloc, "/", "", "")),
        "blob",
        blob_id or None,
    )


def _extract_hls_manifests_from_json(payload: str) -> list[str]:
    """Find media playlists embedded in a provider/player JSON response."""
    if not isinstance(payload, str) or len(payload.encode("utf-8")) > 2_000_000:
        return []
    try:
        data = json.loads(payload)
    except (json.JSONDecodeError, RecursionError):
        return []

    manifests: list[str] = []
    seen: set[str] = set()
    pending = [data]
    while pending and len(manifests) < 20:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif (
            isinstance(value, str)
            and len(value.encode("utf-8")) <= 2_000_000
            and is_hls_media_playlist(value)
            and value not in seen
        ):
            seen.add(value)
            manifests.append(value)
    return manifests


def _inline_playlist_links_safe(content: str, base_url: str) -> bool:
    """Reject inline manifests with non-HTTPS or non-public segment/key URLs."""
    if not is_hls_media_playlist(content):
        return False
    uris = re.findall(r'URI="([^"]+)"', content)
    uris.extend(
        line.strip()
        for line in content.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    return bool(uris) and all(
        is_safe_hls_url(urljoin(base_url, uri)) for uri in uris
    )


def _absolute_inline_playlist(content: str, base_url: str) -> str:
    """Resolve relative HLS segment and key references before FFmpeg reads a file."""
    content = re.sub(
        r'(URI=")([^"]+)(")',
        lambda match: f"{match.group(1)}{urljoin(base_url, match.group(2))}{match.group(3)}",
        content,
    )
    lines = []
    for line in content.splitlines(keepends=True):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            line = line.replace(stripped, urljoin(base_url, stripped), 1)
        lines.append(line)
    return "".join(lines)


def _blob_capture_init_script(block_popups: bool) -> str:
    """Capture small HLS Blobs created in the page or player iframe."""
    block_popup_script = (
        "window.__oxarusPopupAttempts = 0; "
        "window.open = function () { "
        "window.__oxarusPopupAttempts += 1; return { "
        "closed: false, focus() {}, blur() {}, close() {}, postMessage() {}, "
        "location: {}, document: { write() {}, close() {} } }; };"
        if block_popups
        else ""
    )
    return f"""(() => {{
      if (!window.__oxarusBlobPlaylists) {{
        Object.defineProperty(window, "__oxarusBlobPlaylists", {{ value: [] }});
        const createObjectURL = URL.createObjectURL.bind(URL);
        URL.createObjectURL = function (object) {{
          const objectUrl = createObjectURL(object);
          if (object instanceof Blob && object.size <= 2000000) {{
            object.text().then((text) => {{
              if (text.trimStart().startsWith("#EXTM3U")) {{
                window.__oxarusBlobPlaylists.push({{ url: objectUrl, content: text }});
              }}
            }}).catch(() => {{}});
          }}
          return objectUrl;
        }};
      }}
      window.__oxarusBlobHookInstalled = true;
      {block_popup_script}
      {"window.__oxarusPopupHookInstalled = true;" if block_popups else ""}
    }})();"""


_ANTI_DEVTOOLS_SCRIPT_RE = re.compile(
    r"disable-devtool|devtools?-detect", re.IGNORECASE
)
_DEBUGGER_STATEMENT_RE = re.compile(r"(?<![.\w$])debugger(?![\w$])(?!\s*:)")
_NONTO_AD_DOMAINS = frozenset(
    {"intelligenceadx.com", "adsco.re", "rowdymudwort.com", "llvpn.com", "histats.com"}
)


def _is_nontongo_ad_url(url: str) -> bool:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    if not host:
        return False
    host = host.lower().rstrip(".")
    return any(host == domain or host.endswith(f".{domain}") for domain in _NONTO_AD_DOMAINS)


def _nontongo_launch_options() -> dict[str, Any]:
    return {
        "headless": True,
        "channel": "chromium",
        "args": ["--disable-blink-features=AutomationControlled"],
        "ignore_default_args": ["--enable-automation"],
    }


def _nontongo_headless_context_options(user_agent: str) -> dict[str, Any]:
    return {
        "user_agent": user_agent.replace("HeadlessChrome", "Chrome"),
        "viewport": {"width": 1366, "height": 650},
        "screen": {"width": 1366, "height": 768},
        "locale": "fr-FR",
        "timezone_id": "Europe/Paris",
    }


def _is_nontongo_antidevtools_script(url: str) -> bool:
    try:
        path = urlsplit(url).path
    except ValueError:
        return False
    return bool(_ANTI_DEVTOOLS_SCRIPT_RE.search(path))


def _remove_debugger_statements(source: str) -> tuple[str, int]:
    return _DEBUGGER_STATEMENT_RE.subn("void 0", source)


def _nontongo_protection_init_script() -> str:
    """Apply NontonGo-specific anti-debugging compatibility shims before page scripts."""
    return r"""(() => {
      const originalFunction = Function;
      const cleanArguments = (args) => args.map((value) =>
        typeof value === "string" ? value.replace(/\bdebugger\b/g, "void 0") : value);
      const filteredFunction = new Proxy(originalFunction, {
        apply: (target, thisArg, args) =>
          Reflect.apply(target, thisArg, cleanArguments(args)),
        construct: (target, args, newTarget) =>
          Reflect.construct(target, cleanArguments(args), newTarget),
      });
      originalFunction.prototype.constructor = filteredFunction;
      window.Function = filteredFunction;
      const originalEval = window.eval;
      window.eval = (code) => originalEval(cleanArguments([code])[0]);

      window.addEventListener("keydown", (event) => {
        const key = (event.key || "").toLowerCase();
        const devtoolsShortcut = key === "f12" || key === "f8" ||
          ((event.ctrlKey || event.metaKey) && (event.shiftKey || event.altKey) &&
            ["i", "j", "c"].includes(key)) ||
          ((event.ctrlKey || event.metaKey) && key === "u");
        if (devtoolsShortcut) event.stopImmediatePropagation();
      }, true);
      window.addEventListener("contextmenu", (event) =>
        event.stopImmediatePropagation(), true);

      try {
        Object.defineProperty(window, "outerWidth", {
          configurable: true, get: () => window.innerWidth
        });
        Object.defineProperty(window, "outerHeight", {
          configurable: true, get: () => window.innerHeight
        });
      } catch (_) {}

      const noop = () => {};
      for (const method of ["log", "table", "clear", "dir", "dirxml", "debug", "info", "trace"]) {
        try {
          Object.defineProperty(console, method, {
            configurable: true, get: () => noop, set: () => {}
          });
        } catch (_) {}
      }
      window.close = noop;
    })();"""


def _nontongo_init_script(block_popups: bool) -> str:
    return "\n".join(
        (
            _blob_capture_init_script(block_popups),
            _nontongo_protection_init_script(),
        )
    )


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
    client: httpx.AsyncClient, candidate: dict[str, Any], provider: str
) -> dict[str, Any] | None:
    """Return a usable master or media playlist for one captured candidate."""
    url = candidate["url"]
    if not is_safe_hls_url(url):
        return None

    content = candidate["content"]
    if candidate.get("inline"):
        base_url = candidate.get("base_url")
        rejection_reason = None
        if not isinstance(base_url, str) or not is_safe_hls_url(base_url):
            rejection_reason = "unsafe_or_missing_base_url"
        elif not is_hls_media_playlist(content):
            rejection_reason = "not_a_media_playlist"
        elif not _inline_playlist_links_safe(content, base_url):
            rejection_reason = "no_segments_or_unsafe_segment_url"
        if rejection_reason:
            return None
        return {
            "playlist_url": url,
            "playlist_content": content,
            "playlist_base_url": base_url,
            "content": content,
            "quality": _detect_quality_hint(url, content),
            "variants": [],
        }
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
    candidates: list[dict[str, Any]], provider: str
) -> dict[str, Any]:
    """Select the first captured playlist with at least one working rendition."""
    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
        ordered_candidates = sorted(
            candidates, key=lambda candidate: not bool(candidate.get("inline"))
        )
        for candidate in ordered_candidates:
            selected = await _validate_hls_candidate(client, candidate, provider)
            if selected is not None:
                return selected
    log.error("No playable HLS candidate found provider=%s", provider)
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
    referer_url: str | None = None,
) -> str | None:
    """Download the requested quality exactly, or use automatic fallback when unset.
    Return the downloaded quality (e.g. "1080p") when known."""
    header_blobs = [
        (f"Referer: {ref}\r\n" if ref else "") + (f"Origin: {org}\r\n" if org else "")
        for ref, org in hls_header_sets(target, provider, referer_url)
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
    playlist_candidates: list[dict[str, Any]] = []
    seen_playlist_urls: set[str] = set()
    seen_blob_urls: set[str] = set()
    upstream_failures: set[tuple[str, int]] = set()
    first_candidate_at: float | None = None
    is_nontongo = provider == "nontongo"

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
        launch_options = (
            _nontongo_launch_options()
            if is_nontongo
            else {
                "headless": True,
                "args": ["--disable-blink-features=AutomationControlled"],
            }
        )
        browser = await playwright.chromium.launch(**launch_options)
        context_options = {
            "viewport": {"width": 1280, "height": 720},
            "locale": "fr-FR",
        }
        if is_nontongo:
            context_options["service_workers"] = "block"
            user_agent_page = await browser.new_page()
            try:
                browser_user_agent = await user_agent_page.evaluate(
                    "navigator.userAgent"
                )
            finally:
                await user_agent_page.close()
            context_options.update(
                _nontongo_headless_context_options(browser_user_agent)
            )
        browser_context = await browser.new_context(**context_options)
        if is_nontongo:
            await browser_context.add_init_script(
                _nontongo_init_script(source.block_popups)
            )
        elif source.capture_blob_playlists or source.block_popups:
            await browser_context.add_init_script(
                _blob_capture_init_script(source.block_popups)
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

        # NontonGo's anti-debugging scripts can redirect the player to about:blank.
        if is_nontongo:
            async def protect_nontongo_resources(route):
                request = route.request
                if _is_nontongo_ad_url(request.url):
                    await route.abort()
                    return
                if request.resource_type not in ("document", "script"):
                    await route.continue_()
                    return
                if (
                    request.resource_type == "script"
                    and _is_nontongo_antidevtools_script(request.url)
                ):
                    await route.abort()
                    return
                try:
                    response = await route.fetch()
                    body = await response.text()
                except (PlaywrightError, UnicodeDecodeError):
                    await route.continue_()
                    return

                rewritten, removed = _remove_debugger_statements(body)
                if not removed:
                    await route.fulfill(response=response)
                    return

                response_headers = {
                    name: value
                    for name, value in response.headers.items()
                    if name.lower() not in (
                        "content-length",
                        "content-encoding",
                        "transfer-encoding",
                    )
                }
                await route.fulfill(
                    status=response.status,
                    headers=response_headers,
                    body=rewritten,
                )

            await browser_context.route("**/*", protect_nontongo_resources)
        else:
            async def bypass_anti_debugging(route):
                await route.fulfill(
                    status=200,
                    content_type="application/javascript",
                    body="/* neutralised */",
                )

            await browser_context.route(
                re.compile(r".*disable-devtool.*\.js.*"), bypass_anti_debugging
            )

        # Intercept network requests to capture the video stream
        marker_config = source.url_markers
        markers = (marker_config,) if isinstance(marker_config, str) else marker_config

        async def intercept_network_response(response):
            nonlocal first_candidate_at
            if is_tracking_request(response.url):
                return

            response_content_type = response.headers.get(
                "content-type", ""
            ).split(";", 1)[0].lower()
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
                if response.status != 200 or len(playlist_candidates) >= 20:
                    return
                if (
                    is_nontongo
                    and response.request.resource_type in ("fetch", "xhr")
                    and "json" in response_content_type
                ):
                    raw_length = response.headers.get("content-length", "")
                    try:
                        json_body_is_small = int(raw_length) <= 2_000_000
                    except ValueError:
                        json_body_is_small = True
                    if json_body_is_small:
                        payload = await response.text()
                        manifests = _extract_hls_manifests_from_json(payload)
                        request_headers = {
                            name.lower(): value
                            for name, value in response.request.headers.items()
                        }
                        manifest_origin = request_headers.get("referer") or response.url
                        for manifest in manifests:
                            candidate = _inline_playlist_candidate(
                                manifest, manifest_origin, "json"
                            )
                            if candidate is None or candidate["url"] in seen_playlist_urls:
                                continue
                            seen_playlist_urls.add(candidate["url"])
                            playlist_candidates.append(candidate)
                            if first_candidate_at is None:
                                first_candidate_at = time.monotonic()
                        if manifests:
                            return
                if not await _is_hls_playlist_response(response):
                    return

                content = await response.text()
                if not _is_valid_hls_text(content) or response.url in seen_playlist_urls:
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

        async def capture_inline_blob_playlists(page) -> None:
            nonlocal first_candidate_at
            for frame in page.frames:
                try:
                    frame_playlists = await frame.evaluate(
                        "() => window.__oxarusBlobPlaylists || []"
                    )
                except PlaywrightError:
                    continue
                if not isinstance(frame_playlists, list):
                    continue
                for item in frame_playlists:
                    if not isinstance(item, dict):
                        continue
                    blob_url = item.get("url")
                    content = item.get("content")
                    if not isinstance(blob_url, str) or blob_url in seen_blob_urls:
                        continue
                    seen_blob_urls.add(blob_url)
                    try:
                        candidate = _blob_playlist_candidate(
                            blob_url, content if isinstance(content, str) else ""
                        )
                    except ValueError:
                        continue
                    if (
                        candidate is None
                        or candidate["url"] in seen_playlist_urls
                        or len(playlist_candidates) >= 20
                    ):
                        continue
                    seen_playlist_urls.add(candidate["url"])
                    playlist_candidates.append(candidate)
                    if first_candidate_at is None:
                        first_candidate_at = time.monotonic()

        page = await browser_context.new_page()

        async def close_popup_tabs(new_page):
            try:
                await new_page.close()
            except PlaywrightError:
                pass

        browser_context.on("page", close_popup_tabs)

        try:
            player_response = await page.goto(
                video_player_url, wait_until="domcontentloaded"
            )
        except PlaywrightError as exc:
            log.warning(
                "Provider page navigation failed provider=%s error=%s",
                provider,
                _redact_urls(str(exc)),
            )
            raise
        if player_response is not None:
            log.info(
                "Provider page response provider=%s status=%d resource=%s",
                provider,
                player_response.status,
                _safe_url_label(video_player_url),
            )
        else:
            log.warning("Provider page navigation returned no response provider=%s", provider)
        if source.play_button_selector:
            try:
                click_error: PlaywrightError | None = None
                for frame in page.frames:
                    try:
                        await frame.locator(source.play_button_selector).first.click(
                            timeout=8000
                        )
                        break
                    except PlaywrightError as exc:
                        click_error = exc
                else:
                    raise click_error or RuntimeError(
                        "Configured play button was not found"
                    )
            except PlaywrightError as exc:
                log.warning(
                    "Provider play button click failed provider=%s error=%s",
                    provider,
                    _redact_urls(str(exc)),
                )
                raise RuntimeError("Provider play button could not be clicked.") from exc
        else:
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
        wait_started = time.monotonic()
        grace_seconds = max(
            0.0, min(float(cfg.get("hls_candidate_grace_seconds", 6)), 30.0)
        )
        try:
            while time.monotonic() - wait_started < 120:
                if source.capture_blob_playlists:
                    await capture_inline_blob_playlists(page)
                now = time.monotonic()
                if (
                    first_candidate_at is not None
                    and now - first_candidate_at >= grace_seconds
                ):
                    break
                await asyncio.sleep(0.2)
        finally:
            await browser_context.close()
            await browser.close()

    if not playlist_candidates:
        log.error("No HLS playlist captured provider=%s", provider)
        if is_nontongo:
            raise RuntimeError("NontonGo did not expose a usable HLS playlist.")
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
            inline_path: Path | None = None
            target = candidate["url"]
            try:
                if candidate.get("inline"):
                    base_url = candidate.get("base_url")
                    if (
                        not isinstance(base_url, str)
                        or not _inline_playlist_links_safe(
                            candidate["content"], base_url
                        )
                    ):
                        continue
                    with tempfile.NamedTemporaryFile(
                        mode="w",
                        suffix=".m3u8",
                        encoding="utf-8",
                        delete=False,
                    ) as playlist_file:
                        playlist_file.write(
                            _absolute_inline_playlist(candidate["content"], base_url)
                        )
                        inline_path = Path(playlist_file.name)
                    target = str(inline_path)

                downloaded_quality = await _download_from_stream(
                    target,
                    dl_output_path,
                    provider=provider,
                    master_content=candidate["content"],
                    requested_quality=quality,
                    requested_audio_group=audio_group,
                    referer_url=(
                        candidate.get("base_url")
                        if candidate.get("inline")
                        else None
                    ),
                )
                target_playlist_url = candidate["url"]
                quality_hint = downloaded_quality or _detect_quality_hint(
                    candidate["url"], candidate["content"]
                ) or quality_hint
                break
            except RuntimeError as exc:
                last_error = exc
                dl_output_path.unlink(missing_ok=True)
            finally:
                if inline_path is not None:
                    inline_path.unlink(missing_ok=True)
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
    if selected_source is not None and selected_source.get("playlist_content"):
        result["playlist_content"] = selected_source["playlist_content"]
        result["playlist_base_url"] = selected_source["playlist_base_url"]
    if dl_output_path is not None:
        result["dl_output_path"] = dl_output_path
    return result
