# Oxarus — Agent Guide

## Purpose
Oxarus is a local Python server for Nuvio. It resolves TMDB metadata, probes multiple providers, exposes one Nuvio plugin per enabled provider, and serves HLS streams or downloaded media files.

## Architecture and Key Files
- `server.py`: FastAPI routes, manifest/plugin rendering, playback jobs, HLS proxy, and file serving. The legacy polling plugin remains available at `/providers/localserver.js`.
- `addon.py`: Provider probe orchestration, caching, stream metadata, and signed playback tokens.
- `configuration.py`: Merges defaults, `config.json`, and environment-only secrets (`TMDB_API_KEY`, `OXARUS_API_KEY`; any `tmdb_api_key` or `api_key` in `config.json` is ignored by `load_config()`). `NUVIO_CONFIG` overrides the config file path.
- `downloader.py`: Playwright HLS playlist capture, variant validation, proxy headers, and FFmpeg handling for download mode.
- `metadata.py`: TMDB requests, result caching, and HTTP status logging without exposing the TMDB API key.
- `providers/base.py`: `Provider`, `ProviderSource`, `ProbeResult`, and `ResolvedContent` contracts, plus shared probing behavior.
- `providers/<id>.py`: Provider class and source configuration.
- `providers/__init__.py`: Explicit `_PROVIDER_TYPES` registry, config-based factory, and `known_provider_ids()`.
- `provider/provider.template.js`: Per-provider Nuvio plugin template, rendered with `__BASE_URL__`, `__API_KEY__`, `__PROVIDER_ID__`, `__PROVIDER_NAME__`, and `__AVAILABILITY_ENDPOINT__`.
- `provider/localserver.template.js`: Legacy polling plugin template, rendered with `__BASE_URL__`, `__API_KEY__`, `__STREAMS_ENDPOINT__`, `__MAX_WAIT_MS__`, and `__POLL_SECONDS__`.
- `tests/`: `unittest` suite using mocked browser capture and TMDB requests.
- `downloads/` and `library.json`: Local runtime media and index; never commit them.

`/plugin/manifest.json` (and `/plugin/{api_key}/manifest.json` when passing the API key in the path) publishes one plugin per enabled provider. Each plugin calls `/api/providers/{provider_id}/availability`, which probes only that provider (cached HLS capture) and returns signed `/play/{mode}/{provider}/{token}` URLs. Playback capture or file download starts only after the user selects a stream in Nuvio. All manifest and provider endpoints allow both `GET` and `HEAD`.

## Adding a Provider
For sources compatible with the generic browser/HLS capture pipeline:

1. Create `providers/<id>.py` with a subclass of `BaseProvider` defining a stable lowercase `id`, display `name`, default `priority`, and `source = ProviderSource(...)`.
2. Populate `ProviderSource`:
   - `base_url`: Site origin, used for request headers.
   - `movie_url`: URL template formatted with the source ID.
   - `tv_url`: URL template formatted with the source ID, season, and episode (in that order).
   - `url_markers`: Optional markers; when set, all of them must appear in the captured response URL.
   - `tmdb_supported`: If `False`, Oxarus passes the IMDb ID resolved via TMDB to the URL template.
   - `hls_referer`: Controls whether the site's `Referer`/`Origin` pair or a headerless request is tried first.
   - `play_button_selector`, `capture_blob_playlists`, `block_popups`: Optional settings for players that require a click, expose an HLS playlist as a `blob:` URL, or open popup ads.
3. Import the class in `providers/__init__.py`, register it in `_PROVIDER_TYPES`, and export it in `__all__`. This registry drives validation, `known_provider_ids()`, configuration, and generated manifests/plugins; do not introduce parallel provider registries.
4. Add an entry under `providers` in `config.json` with `id`, `enabled`, and `priority` (lower = probed earlier). `name` optionally overrides the default display name. Keep per-provider settings in `ProviderSource` rather than adding server-side special cases when the shared path suffices.
5. Add unit tests under `tests/` with mocked network/capture responses. Cover at minimum provider construction/configuration, HLS availability, and the playback contract; also verify `/plugin/manifest.json` and `/providers/{id}.js`.

`BaseProvider.check()` delegates to `downloader.extract_video_stream(..., stream_only=True)`. The `/play` path reuses this capture by provider ID. NontonGo is registered as `nontongo`; it clicks `button#playBtn.play-btn`, blocks popup windows, and materializes the `blob:` HLS playlist in memory for the proxy. If a source requires different authentication, extraction, or download logic, extend the capture and playback path as well — overriding `check()` alone is not sufficient to make the selected stream playable. Preserve `ProbeResult` contracts, signed tokens, and existing Nuvio routes/templates.

## Authentication
When `OXARUS_API_KEY` is set:
- Protected routes (enforced by `check_key()`): `/api/providers/{id}/availability`, `/play/{mode}/{provider}/{token}`, `/api/streams*`, `/api/library`, `/api/jobs`, `/hls/{session_id}/{resource}`, and `/media/{file_id}/{filename}`.
- Path-key plugin routes (enforced by `_check_path_key()`): `/plugin/{api_key}/manifest.json` and `/plugin/{api_key}/providers/{id}.js` carry the key in the URL path instead of `?key=...` so clients like Nuvio TV can resolve relative `providers/{id}.js` paths cleanly. These routes return `401` on invalid (including non-ASCII) keys when `OXARUS_API_KEY` is set, and remain accessible when it is unset.
- Clients calling `check_key()`-protected routes must supply the key via the `x-api-key` header (checked first) or the `?key=...` / `&key=...` query parameter (URL-encoded if needed).
- Public routes: `/health`, `/manifest.json`, `/plugin/manifest.json`, `/providers/*.js`, `/plugin/providers/{id}.js`, and `/stream/{media_type}/{content_id}`.
- Generated JS plugins and server-returned `/play`, `/hls`, and `/media` URLs automatically include `key=...`.
- Startup logs print `.../plugin/<key>/manifest.json` (URL-encoded) when `OXARUS_API_KEY` is set, otherwise `.../plugin/manifest.json`.

## Setup, Run, and Verification
Requires Python 3.10+.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
playwright install chromium
export TMDB_API_KEY="your-tmdb-key"
# export OXARUS_API_KEY="your-server-key"  # Optional
python server.py
```

- FFmpeg must be installed and on `PATH` for download mode.
- `/health` verifies server availability; the manifest URL is printed at startup.

Run these checks after every change:

```bash
python -m unittest discover -s tests -v
ruff check server.py configuration.py addon.py downloader.py metadata.py tests/ providers/
python -m py_compile server.py configuration.py addon.py downloader.py metadata.py
```

There is no separate build/package step and no configured CI workflow. Ruff runs with default settings (no dedicated config file); the commands above are the repository's canonical checks.

## Conventions and Guardrails
- **Python**: Use `snake_case`, `UPPER_SNAKE_CASE` constants, and type annotations; prefer async network/server operations where the framework supports them.
- **Nuvio JS templates**: Use Promise chains only for Hermes compatibility; avoid `async/await` in `provider/*.template.js`.
- **Backward compatibility**: Do not break public routes, the legacy `/providers/localserver.js` plugin, or template placeholders without updating rendering and tests. When adding a new provider, do not break existing providers.
- **Secrets**: Never put a TMDB key or server API key in `config.json` or Git. Use environment variables `TMDB_API_KEY` and `OXARUS_API_KEY` only (any `tmdb_api_key` or `api_key` in `config.json` is ignored by `load_config()`).
- **Logging**: Keep logs concise and informative about network exchanges (endpoint, status, resource category, provider). Feel free to log network exchanges with URLs, tokens, or any other details useful for debugging.
- **Runtime dependencies**: Playwright requires Chromium; FFmpeg is only required for download mode.
- **Repository hygiene**: Do not commit `downloads/` or `library.json`.
