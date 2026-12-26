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
        "filename",
        "title",
    ):
        if key in payload and payload[key] is not None:
            data[key] = payload[key]
    if data.get("provider") not in ("atlantic", "vsembed") and not isinstance(
        data.get("provider"), str
    ):
        raise ValueError("play token requires a provider")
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


def build_pending_stream(
    provider: Any,
    probe: Any,
    content: Any,
    *,
    base_url: str,
    mode: str,
    secret: str,
    api_key: str = "",
) -> dict[str, Any] | None:
    if not getattr(probe, "available", False) or not getattr(
        probe, "playlist_url", None
    ):
        return None
    quality = (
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
            "filename": filename,
            "title": content.title,
        },
        secret,
    )
    url = f"{base_url.rstrip('/')}/play/{mode}/{provider.id}/{token}"
    if api_key:
        from urllib.parse import quote

        url += f"?key={quote(api_key)}"
    if mode == "hls":
        description = f"HLS • {quality}"
    else:
        description = f"File • {quality}"
    return {
        "name": f"{provider.name} {quality}",
        "description": description,
        "url": url,
        "behaviorHints": {
            "bingeGroup": f"{provider.id}-{slug_quality(quality)}",
            "filename": filename,
            "notWebReady": True,
        },
    }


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
        if probe is None:
            try:
                probe = await asyncio.wait_for(provider.check(content), timeout=timeout)
            except Exception as exc:  # noqa: BLE001 - one provider's timeout/failure must not block the others
                log.warning("Provider %s probe failed: %s", provider.id, exc)
                from providers.base import ProbeResult

                probe = ProbeResult(
                    available=False, error=f"{type(exc).__name__}: {exc}"
                )
            cache.put(key, probe)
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
