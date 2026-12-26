from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import re
import time
from collections.abc import Iterable, Mapping
from typing import Any

log = logging.getLogger("nuvio-local.addon")

_FALLBACK_SECRET = "oxarus-addon-config-fallback"
_CONFIG_VERSION = 1


# --------------------------------------------------------------------------- #
# Signing helpers (config + play tokens share the HMAC scheme, kind-tagged)
# --------------------------------------------------------------------------- #


def signing_secret(cfg: Mapping[str, Any]) -> str:
    return str(cfg.get("api_key") or _FALLBACK_SECRET)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64url_decode(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(padded.encode())


def _sign(payload_b64: str, secret: str) -> str:
    return hmac.new(secret.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()[
        :32
    ]


def _encode_signed(payload: dict[str, Any], secret: str) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    encoded = _b64url_encode(raw)
    return f"{encoded}.{_sign(encoded, secret)}"


def _decode_signed(token: str, secret: str, *, kind: str) -> dict[str, Any] | None:
    if not isinstance(token, str) or "." not in token:
        return None
    encoded, _, signature = token.partition(".")
    if (
        not encoded
        or not signature
        or not hmac.compare_digest(signature, _sign(encoded, secret))
    ):
        return None
    try:
        payload = json.loads(_b64url_decode(encoded))
    except (ValueError, UnicodeDecodeError):
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("kind") != kind
        or payload.get("v") != _CONFIG_VERSION
    ):
        return None
    return payload


# --------------------------------------------------------------------------- #
# User configuration: /{config}/manifest.json
# --------------------------------------------------------------------------- #


def encode_config(
    settings: Mapping[str, Any],
    secret: str,
    *,
    known_provider_ids: Iterable[str] | None = None,
) -> str:
    providers = settings.get("providers")
    if not isinstance(providers, list) or not all(
        isinstance(p, str) and p for p in providers
    ):
        raise ValueError("providers must be a non-empty list of provider ids")
    if not providers:
        raise ValueError("providers must not be empty")
    if known_provider_ids is not None:
        allowed = set(known_provider_ids)
        providers = [p for p in providers if p in allowed]
        if not providers:
            raise ValueError("no known provider selected")
    payload = {
        "v": _CONFIG_VERSION,
        "kind": "config",
        "providers": list(dict.fromkeys(providers)),  # dedupe, preserve order
        "download_file_before": bool(settings.get("download_file_before", False)),
    }
    return _encode_signed(payload, secret)


def decode_config(
    token: str, secret: str, *, known_provider_ids: Iterable[str] | None = None
) -> dict[str, Any] | None:
    payload = _decode_signed(token, secret, kind="config")
    if payload is None:
        return None
    providers = payload.get("providers")
    if not isinstance(providers, list) or not all(
        isinstance(p, str) and p for p in providers
    ):
        return None
    if not providers:
        return None
    if known_provider_ids is not None:
        providers = [p for p in providers if p in set(known_provider_ids)]
        if not providers:
            return None
    return {
        "providers": providers,
        "download_file_before": bool(payload.get("download_file_before", False)),
    }


# --------------------------------------------------------------------------- #
# Play tokens: one per pending stream, only spent after user selection
# --------------------------------------------------------------------------- #


def encode_play_token(payload: Mapping[str, Any], secret: str) -> str:
    data: dict[str, Any] = {"v": _CONFIG_VERSION, "kind": "play"}
    for key in (
        "provider",
        "tmdb_id",
        "imdb_id",
        "media_type",
        "season",
        "episode",
        "mode",
        "quality",
        "variant_selection",
        "audio_group",
        "filename",
        "title",
    ):
        if key in payload and payload[key] is not None:
            data[key] = payload[key]
    if not isinstance(data.get("provider"), str) or not data["provider"]:
        raise ValueError("play token requires a provider id")
    if data.get("mode") not in ("hls", "download"):
        raise ValueError("play token requires mode hls|download")
    return _encode_signed(data, secret)


def decode_play_token(token: str, secret: str) -> dict[str, Any] | None:
    payload = _decode_signed(token, secret, kind="play")
    if payload is None:
        return None
    if not isinstance(payload.get("provider"), str) or not payload["provider"]:
        return None
    if payload.get("mode") not in ("hls", "download"):
        return None
    if payload.get("media_type") not in ("movie", "series"):
        return None
    if not isinstance(payload.get("tmdb_id"), str) or not payload["tmdb_id"]:
        return None
    if "variant_selection" in payload and not isinstance(
        payload["variant_selection"], bool
    ):
        return None
    if "quality" in payload and not isinstance(payload["quality"], str):
        return None
    if "audio_group" in payload and not isinstance(payload["audio_group"], str):
        return None
    return payload


# --------------------------------------------------------------------------- #
# ID parsing
# --------------------------------------------------------------------------- #

_IMDB_RE = re.compile(r"^tt\d+$")
_NUMERIC_RE = re.compile(r"^\d+$")


def parse_content_id(raw: str) -> tuple[str, str] | None:
    """Return ("imdb", "tt...") / ("tmdb", "123") or None. Accepts tt:/tmdb: prefixes."""
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if value.lower().startswith("tmdb:"):
        value = value[5:].strip()
        return ("tmdb", value) if _NUMERIC_RE.match(value) else None
    if value.lower().startswith("tt:"):
        value = value[3:].strip()
        return ("imdb", value) if _IMDB_RE.match(value) else None
    if _IMDB_RE.match(value):
        return ("imdb", value)
    if _NUMERIC_RE.match(value):
        return ("tmdb", value)
    return None


def slug_quality(quality: str | None) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (quality or "auto").strip().lower()).strip("-")
    return slug or "auto"


# --------------------------------------------------------------------------- #
# Manifest
# --------------------------------------------------------------------------- #


def build_manifest(cfg: Mapping[str, Any]) -> dict[str, Any]:
    addon = cfg.get("addon") or {}
    name = str(
        addon.get("name") or cfg.get("provider", {}).get("name") or "Oxarus"
    ).strip()
    return {
        "id": str(addon.get("id") or "com.oxarus.providers"),
        "version": str(addon.get("version") or "1.0.0"),
        "name": name,
        "description": str(addon.get("description") or "Streams for movies and series"),
        "resources": ["stream"],
        "types": ["movie", "series"],
        "idPrefixes": ["tt", "tmdb"],
        "catalogs": [],
        "behaviorHints": {"configurable": bool(addon.get("configurable", True))},
    }


# --------------------------------------------------------------------------- #
# Pending streams + probe cache + sequential collection
# --------------------------------------------------------------------------- #


def probe_cache_key(provider_id: str, content: Any) -> str:
    return (
        f"{provider_id}:{content.media_type}:"
        f"{getattr(content, 'tmdb_id', '') or ''}:{getattr(content, 'imdb_id', '') or ''}:"
        f"{getattr(content, 'season', '') or ''}:{getattr(content, 'episode', '') or ''}"
    )


class ProbeCache:
    def __init__(
        self, ttl_seconds: float = 600.0, failure_ttl_seconds: float = 300.0
    ) -> None:
        self.ttl_seconds = float(ttl_seconds)
        self.failure_ttl_seconds = float(failure_ttl_seconds)
        self._entries: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Any | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        expires, result = entry
        if time.monotonic() >= expires:
            del self._entries[key]
            return None
        return result

    def put(self, key: str, result: Any) -> None:
        ttl = (
            self.ttl_seconds
            if getattr(result, "available", False)
            else self.failure_ttl_seconds
        )
        self._entries[key] = (time.monotonic() + max(0.0, ttl), result)

    def clear(self) -> None:
        self._entries.clear()


_VIDEO_CODEC_LABELS = (
    ("avc1", "H.264"),
    ("avc3", "H.264"),
    ("hvc1", "H.265"),
    ("hev1", "H.265"),
    ("av01", "AV1"),
    ("vp09", "VP9"),
    ("vp08", "VP8"),
    ("mp4v", "MPEG-4"),
)
_AUDIO_CODEC_LABELS = (
    ("mp4a", "AAC"),
    ("ac-3", "AC-3"),
    ("ec-3", "E-AC-3"),
    ("ac-4", "AC-4"),
    ("opus", "Opus"),
    ("vorbis", "Vorbis"),
    ("flac", "FLAC"),
    ("alac", "ALAC"),
    ("dts", "DTS"),
    ("truehd", "TrueHD"),
)
_AUDIO_LAYOUTS = {
    1: "1.0",
    2: "2.0",
    3: "2.1",
    4: "4.0",
    5: "5.0",
    6: "5.1",
    7: "6.1",
    8: "7.1",
}


def _codec_label(codec: str, labels: tuple[tuple[str, str], ...]) -> str | None:
    codec = codec.strip().lower()
    return next((label for prefix, label in labels if codec.startswith(prefix)), None)


def _variant_codec_labels(codecs: Any) -> tuple[str | None, str | None]:
    if not isinstance(codecs, str):
        return None, None
    video_codec = None
    audio_codec = None
    for codec in codecs.split(","):
        video_codec = video_codec or _codec_label(codec, _VIDEO_CODEC_LABELS)
        audio_codec = audio_codec or _codec_label(codec, _AUDIO_CODEC_LABELS)
    return video_codec, audio_codec


def _audio_channel_layout(channels: Any) -> tuple[str | None, bool]:
    if not isinstance(channels, str) or not channels:
        return None, False
    count_text, _, extension = channels.partition("/")
    try:
        count = int(count_text)
    except ValueError:
        return None, "JOC" in extension.upper()
    return _AUDIO_LAYOUTS.get(count, f"{count} ch"), "JOC" in extension.upper()


def _variant_audio(variant: Mapping[str, Any], audio_codec: str | None) -> list[str]:
    layout, atmos = _audio_channel_layout(variant.get("audio_channels"))
    group = variant.get("audio_group")
    name = variant.get("audio_name")
    label_parts = [audio_codec] if audio_codec else []
    if layout:
        label_parts.append(layout)
    elif isinstance(name, str) and name:
        label_parts.append(name)
    elif isinstance(group, str) and group:
        label_parts.append(group.replace("_", " ").title())
    if atmos:
        label_parts.append("Atmos")
    language = variant.get("audio_language")
    if isinstance(language, str) and language and not any(
        language.casefold() in str(part).casefold() for part in label_parts
    ):
        label_parts.append(language.upper())
    label = " ".join(label_parts)
    return [label] if label else []


def build_pending_stream(
    provider: Any,
    probe: Any,
    content: Any,
    *,
    base_url: str,
    mode: str,
    secret: str,
    api_key: str = "",
    quality: str | None = None,
    variant_selection: bool = False,
    audio_group: str | None = None,
    variant: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not getattr(probe, "available", False) or not getattr(
        probe, "playlist_url", None
    ):
        return None
    quality = quality or (
        probe.quality if isinstance(probe.quality, str) and probe.quality else "Auto"
    )
    filename = (
        probe.filename
        if isinstance(probe.filename, str) and probe.filename
        else (
            f"{content.title or 'video'}.m3u8"
            if mode == "hls"
            else f"{content.title or 'video'}.mp4"
        )
    )
    if mode == "download" and variant_selection:
        stem, dot, suffix = filename.rpartition(".")
        filename = f"{stem if dot else filename} [{quality}].{suffix if dot else 'mp4'}"
    token = encode_play_token(
        {
            "provider": provider.id,
            "tmdb_id": content.tmdb_id,
            "imdb_id": content.imdb_id,
            "media_type": content.media_type,
            "season": content.season,
            "episode": content.episode,
            "mode": mode,
            "quality": quality,
            "variant_selection": variant_selection,
            "audio_group": audio_group,
            "filename": filename,
            "title": content.title,
        },
        secret,
    )
    url = f"{base_url.rstrip('/')}/play/{mode}/{provider.id}/{token}"
    if api_key:
        from urllib.parse import quote

        url += f"?key={quote(api_key)}"
    variant = variant or {}
    video_codec, audio_codec = _variant_codec_labels(variant.get("codecs"))
    audio = _variant_audio(variant, audio_codec)
    height = variant.get("height")
    if not isinstance(height, int) or height <= 0:
        height = None
    width = variant.get("width")
    if not isinstance(width, int) or width <= 0:
        width = None
    pixel_height = variant.get("pixel_height")
    if not isinstance(pixel_height, int) or pixel_height <= 0:
        pixel_height = None
    dimensions = variant.get("resolution")
    if not isinstance(dimensions, str) or not dimensions:
        dimensions = f"{width}x{pixel_height}" if width and pixel_height else None
    bandwidth = variant.get("bandwidth")
    bitrate = (
        f"{bandwidth / 1_000_000:.1f} Mb/s"
        if isinstance(bandwidth, (int, float)) and bandwidth > 0
        else None
    )
    audio_text = " + ".join(audio)
    details = [quality, dimensions, video_codec, audio_text, bitrate]
    details = [part for part in details if part]
    media_type = "HLS" if mode == "hls" else "File"
    description = " • ".join([media_type, *details])
    title = " • ".join([content.title, *details, media_type])
    quality_description = " • ".join([filename, *details])
    available_qualities = [
        candidate["quality"]
        for candidate in _playable_variants(probe)
        if isinstance(candidate.get("quality"), str)
    ]
    stream = {
        "name": f"{provider.name} {quality}",
        "title": title,
        "description": description,
        "quality": quality_description,
        "resolution": quality,
        "height": height,
        "width": width,
        "pixel_height": pixel_height,
        "dimensions": dimensions,
        "video_codec": video_codec,
        "audio": audio,
        "audio_channels": variant.get("audio_channels"),
        "audio_language": variant.get("audio_language"),
        "audio_group": audio_group,
        "bitrate": bitrate,
        "filename": filename,
        "format": "hls" if mode == "hls" else "mp4",
        "available_qualities": available_qualities,
        "url": url,
        "behaviorHints": {
            "bingeGroup": f"{provider.id}-{slug_quality(quality)}",
            "filename": filename,
            "notWebReady": True,
        },
    }
    return stream


def _playable_variants(probe: Any) -> list[dict[str, Any]]:
    raw_variants = getattr(probe, "variants", None)
    if not isinstance(raw_variants, list):
        return []

    normalized: list[tuple[int, dict[str, Any]]] = []
    for index, variant in enumerate(raw_variants):
        if not isinstance(variant, dict) or not isinstance(variant.get("url"), str):
            continue
        quality = variant.get("quality")
        if not isinstance(quality, str) or not quality:
            height = variant.get("height")
            quality = f"{height}p" if isinstance(height, int) and height > 0 else "Auto"
        height = variant.get("height")
        if not isinstance(height, int) or height <= 0:
            match = re.search(r"(\d{3,4})p", quality.lower())
            height = int(match.group(1)) if match else -1
        normalized.append((index, {**variant, "quality": quality, "height": height}))

    normalized.sort(
        key=lambda item: (
            item[1]["height"] < 0,
            -item[1]["height"] if item[1]["height"] >= 0 else item[0],
            item[0],
        )
    )
    result: list[dict[str, Any]] = []
    seen_qualities: set[str] = set()
    for _, variant in normalized:
        quality_key = variant["quality"].casefold()
        if quality_key in seen_qualities:
            continue
        seen_qualities.add(quality_key)
        result.append(variant)
    return result


def dedup_streams(streams: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for stream in streams:
        url = stream.get("url")
        if not isinstance(url, str) or not url or url in seen:
            continue
        seen.add(url)
        out.append(stream)
    return out


async def collect_streams(
    providers: Iterable[Any],
    content: Any,
    *,
    cache: ProbeCache,
    base_url: str,
    mode: str,
    secret: str,
    api_key: str = "",
) -> list[dict[str, Any]]:
    """Probe providers one by one (sequentially). A failure/timeout never blocks the others."""
    streams: list[dict[str, Any]] = []
    for provider in providers:
        timeout = float(getattr(provider, "timeout_seconds", 60) or 60)
        key = probe_cache_key(provider.id, content)
        probe = cache.get(key)
        cache_status = "hit" if probe is not None else "miss"
        if probe is None:
            try:
                probe = await asyncio.wait_for(provider.check(content), timeout=timeout)
            except Exception as exc:  # noqa: BLE001 - one provider's failure must not block others
                log.warning(
                    "Provider probe failed provider=%s media_type=%s error_type=%s",
                    provider.id,
                    content.media_type,
                    type(exc).__name__,
                )
                from providers.base import ProbeResult

                probe = ProbeResult(
                    available=False, error=f"{type(exc).__name__}: {exc}"
                )
            cache.put(key, probe)
        variants = _playable_variants(probe)
        log.info(
            "Provider availability provider=%s media_type=%s result=%s variants=%d cache=%s",
            provider.id,
            content.media_type,
            "available" if getattr(probe, "available", False) else "unavailable",
            len(variants),
            cache_status,
        )
        if variants:
            for variant in variants:
                stream = build_pending_stream(
                    provider,
                    probe,
                    content,
                    base_url=base_url,
                    mode=mode,
                    secret=secret,
                    api_key=api_key,
                    quality=variant["quality"],
                    variant_selection=True,
                    audio_group=variant.get("audio_group"),
                    variant=variant,
                )
                if stream is not None:
                    streams.append(stream)
        else:
            stream = build_pending_stream(
                provider,
                probe,
                content,
                base_url=base_url,
                mode=mode,
                secret=secret,
                api_key=api_key,
            )
            if stream is not None:
                streams.append(stream)
    return dedup_streams(streams)


# --------------------------------------------------------------------------- #
# Configure page (signing happens server-side via POST /configure)
# --------------------------------------------------------------------------- #


def render_configure_page(
    cfg: Mapping[str, Any],
    provider_options: list[dict[str, Any]],
    *,
    install_url: str = "",
) -> str:
    addon = cfg.get("addon") or {}
    name = html.escape(str(addon.get("name") or "Oxarus"))
    options_html = (
        "".join(
            '<label><input type="checkbox" name="providers" value="{id}"{checked}> {label}</label><br>'.format(
                id=html.escape(str(o["id"])),
                checked=" checked" if o.get("enabled") else "",
                label=html.escape(str(o.get("name") or o["id"])),
            )
            for o in provider_options
        )
        or "<p>No provider available.</p>"
    )
    install_input = html.escape(install_url)
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{name} — Configure</title></head>
<body><h1>{name} — Configure</h1>
<p>Choose the providers to query and the playback mode. Only selected providers are queried.</p>
<form id="config-form">
  <fieldset><legend>Providers</legend>{options_html}</fieldset>
  <fieldset><legend>Playback mode</legend>
    <label><input type="radio" name="mode" value="hls" checked> HLS streaming</label><br>
    <label><input type="radio" name="mode" value="download"> Download file before playback</label>
  </fieldset>
  <button type="submit">Generate install URL</button>
</form>
<p id="status"></p>
<label>Install URL: <input id="install-url" type="text" readonly size="80" value="{install_input}"></label>
<script>
document.getElementById("config-form").addEventListener("submit", function (event) {{
  event.preventDefault();
  var selected = Array.prototype.map.call(
    document.querySelectorAll('input[name="providers"]:checked'), function (el) {{ return el.value; }});
  var mode = document.querySelector('input[name="mode"]:checked').value;
  document.getElementById("status").textContent = "Generating…";
  fetch("/configure", {{method: "POST", headers: {{"Content-Type": "application/json"}},
    body: JSON.stringify({{providers: selected, download_file_before: mode === "download"}})}})
    .then(function (r) {{ return r.json(); }})
    .then(function (data) {{
      if (data.install_url) {{ document.getElementById("install-url").value = data.install_url; document.getElementById("status").textContent = "Ready — add this URL to Nuvio."; }}
      else {{ document.getElementById("status").textContent = data.error || "Unable to generate a configuration."; }}
    }})
    .catch(function () {{ document.getElementById("status").textContent = "Request failed."; }});
}});
</script></body></html>"""
