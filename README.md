# Oxarus

<img src="docs/Oxarus_schematic.svg" style="text-align: center" />

Oxarus is a local multi-provider HTTP addon for
[Nuvio](https://nuvio.tv/) (Stremio addon protocol). It lets Nuvio find and
play movies and TV episodes through a server running on your computer or home
network. One manifest exposes every enabled provider: Nuvio shows one entry
per provider, clearly labelled with the provider and quality.

Oxarus uses direct HLS streaming by default, so playback can start quickly
without first saving a complete video file. An optional download mode is
available for players that do not support HLS.

> Only use Oxarus with content and sources you are allowed to access. Follow
> all applicable laws and terms of service.

## What you need

- Python 3.10 or newer
- A [TMDB API key](https://www.themoviedb.org/settings/api)
- Chromium installed through Playwright
- FFmpeg only if you use download mode
- Nuvio, on the same machine or on a reachable device

## Install

```bash
git clone <repository-url>
cd Oxarus

python3 -m venv .venv
source .venv/bin/activate        # Linux/macOS
# .venv\Scripts\activate         # Windows

python -m pip install -r requirements.txt
playwright install chromium
```

If you want download mode, install FFmpeg as well. On Debian or Ubuntu:

```bash
sudo apt install ffmpeg
```

## Configure

### TMDB API key

Set the key as an environment variable — do not put it in `config.json`:

```bash
export TMDB_API_KEY="your-tmdb-key"   # Linux/macOS
```

On Windows (PowerShell): `$env:TMDB_API_KEY = "your-tmdb-key"`

Set it before starting the server. Any `tmdb_api_key` left in an old
`config.json` is ignored.

### Server API key (optional)

To require authentication on protected server endpoints, set `OXARUS_API_KEY`
as an environment variable — do not put it in `config.json`:

```bash
export OXARUS_API_KEY="your-server-key"   # Linux/macOS
```

On Windows (PowerShell): `$env:OXARUS_API_KEY = "your-server-key"`

Leaving `OXARUS_API_KEY` unset (or empty) disables authentication. Any
`api_key` left in an old `config.json` is completely ignored.

When `OXARUS_API_KEY` is set, pass it either in the HTTP header `x-api-key`
(checked first) or in the URL query string as `key`:

```text
GET http://your-computer:9500/api/providers/atlantic/availability?tmdb_id=603&type=movie&key=your-server-key
GET http://your-computer:9500/api/library?key=your-server-key
GET http://your-computer:9500/api/jobs?key=your-server-key
```

Use `?key=...` when it is the first query parameter and `&key=...` when other
parameters are already present. URL-encode the value if it contains special
characters (such as `+`, `/`, `=`, `&`, or spaces).

```bash
curl -H "x-api-key: your-server-key" "http://your-computer:9500/api/library"
```

- Protected routes (return `401 Invalid API key` when the key is missing or
  wrong): `/api/providers/{provider}/availability`,
  `/play/{mode}/{provider}/{token}`, `/api/streams`, `/api/streams/hls`,
  `/api/streams/download`, `/api/library`, `/api/jobs`,
  `/hls/{session_id}/{resource}`, `/media/{file_id}/{filename}`, and the
  path-key plugin routes `/plugin/{key}/manifest.json` and
  `/plugin/{key}/providers/{provider}.js` (key passed in the URL path instead
  of `?key=`).
- Unprotected routes: `/health`, `/manifest.json`, `/plugin/manifest.json`,
  `/providers/{provider}.js`, `/plugin/providers/{provider}.js`,
  `/providers/localserver.js`, and `/stream/{media_type}/{content_id}`.
- The manifest and provider endpoints accept both `GET` and `HEAD` requests.
- The generated Nuvio plugin files (`/providers/*.js`) embed the active
  `OXARUS_API_KEY`, and server-generated `/play/...`, `/hls/...`, and
  `/media/...` URLs append `?key=...` automatically. Because the unprefixed
  manifest and plugin JS routes are public, only expose Oxarus on a trusted
  network or behind a reverse proxy if you need strict access control.

### Other settings

Edit `config.json` for the rest:

```json
{
  "public_url": "",
  "download_file_before": false,
  "hls_candidate_grace_seconds": 6,
  "stream_provider": "atlantic",
  "providers": [
    { "id": "atlantic", "enabled": true, "priority": 10 },
    { "id": "nontongo", "enabled": true, "priority": 20 }
  ],
  "addon": {
    "id": "com.oxarus.providers",
    "version": "1.0.0",
    "name": "Oxarus",
    "description": "Streams for movies and series from multiple providers.",
    "provider_timeout_seconds": 60,
    "probe_ttl_seconds": 600,
    "probe_failure_ttl_seconds": 300,
    "play_timeout_seconds": 300
  }
}
```

- `download_file_before: false` uses fast HLS streaming; set it to `true` to
  download an MP4/MKV file before playback.
- `hls_candidate_grace_seconds` controls how long Oxarus keeps observing the
  player after its first playlist, so it can capture an alternate master.
  The value is clamped to 0–30 seconds; the default is 6.

- `public_url`: the address Nuvio can reach, e.g.
  `http://192.168.1.25:9500`, when Nuvio runs on another device.
- `providers`: the providers the addon checks, lowest `priority` first.
  The registered ids are `atlantic` and `nontongo` (NontonGo). Set `enabled`
  to `false` to hide a provider. If `providers` is absent, `stream_provider`
  is used as a single-provider fallback.
- `addon`: manifest metadata (`id`, `version`, `name`, `description`),
  and timeout/TTL settings in seconds. Per-provider probing
  is capped by `provider_timeout_seconds`; one slow or broken provider never
  blocks the others.

API keys (`tmdb_api_key` and `api_key`) are never read from `config.json`; use
the `TMDB_API_KEY` and `OXARUS_API_KEY` environment variables above.

## Start Oxarus

```bash
source .venv/bin/activate
export TMDB_API_KEY="your-tmdb-key"      # Linux/macOS; see Configure above
# export OXARUS_API_KEY="your-server-key"  # Optional; protects API/media routes
python server.py
```

Add `http://your-computer:9500/plugin/manifest.json` to Nuvio (replace `your-computer` with your computer's IP address). When `OXARUS_API_KEY` is set, use `http://your-computer:9500/plugin/<key>/manifest.json` instead (no `?key=` query string, which breaks relative provider resolution on clients like Nuvio TV; Oxarus prints the exact URL at startup). Then search for a movie or TV episode as usual.

### How provider selection works

1. When you open a title, Oxarus checks each provider one by one (sequentially)
   to see whether it has the movie or episode. A provider that is slow or
   fails is skipped without blocking the rest.
2. Nuvio then shows one entry per available provider.
3. Only after you select an entry does Oxarus start capturing or downloading
   from that provider — nothing heavy runs for providers you did not pick.

### Per-provider plugins

The plugin manifest at `/plugin/manifest.json` (or `/plugin/{key}/manifest.json`
when passing `OXARUS_API_KEY` in the path) lists one Nuvio plugin per
enabled provider (for example, `oxarus-atlantic` or `oxarus-nontongo`). Each plugin is served,
generated from `provider/provider.template.js`, at
`/providers/{provider}.js` (also aliased under `/plugin/providers/{provider}.js`
and `/plugin/{key}/providers/{provider}.js`, where Nuvio resolves the
manifest's relative filename) and only asks the server about its own provider.
All manifest and provider routes accept both `GET` and `HEAD`:

```text
GET /api/providers/{provider}/availability?tmdb_id=...&type=movie|tv&season=...&episode=...&mode=hls|download
```

That endpoint probes only the requested provider (HLS capture only, cached)
and returns `{"provider", "name", "available", "streams"}`. Streams point at
signed `/play/{mode}/{provider}/{token}` URLs, so capture or download starts
only after the user selects a stream. The legacy polling plugin remains
available at `/providers/localserver.js`.

## Adding a provider

Providers that use Oxarus's standard browser-based HLS capture can be added
without changing the Nuvio templates or API routes:

1. Create `providers/<provider_id>.py`. Define a class inheriting from
   `BaseProvider`, with a stable lowercase `id`, display `name`, optional
   `default_priority`, and a `source` value:

   ```python
   from providers.base import BaseProvider, ProviderSource

   class ExampleProvider(BaseProvider):
       id = "example"
       name = "Example"
       default_priority = 30
       source = ProviderSource(
           base_url="https://provider.example/",
           movie_url="https://provider.example/movie/{}",
           tv_url="https://provider.example/show/{}/{}/{}",
           url_markers=(),
           tmdb_supported=True,
           hls_referer=True,
       )
   ```

   `movie_url` receives the source ID; `tv_url` receives the source ID, season,
   and episode in that order. `tmdb_supported=False` makes Oxarus use the IMDb
   ID resolved from TMDB. If `url_markers` is non-empty, every marker must occur
   in a captured response URL. `hls_referer` controls whether the provider
   Referer/Origin or a request without those headers is tried first. Optional
   `play_button_selector`, `capture_blob_playlists`, and `block_popups` settings
   support sites whose player requires a click, creates an HLS Blob, or opens
   advertising tabs.
2. Import the class in `providers/__init__.py` and add it to `_PROVIDER_TYPES`.
   This explicit registry drives `known_provider_ids()`, configuration,
   provider validation, and the generated per-provider plugin manifest. Export
   the class in `__all__` as well to keep the package API consistent.
3. Add `{ "id": "example", "enabled": true, "priority": 30 }` to the
   `providers` list in `config.json`. Lower priority numbers are checked first;
   an optional `name` overrides the display name.
4. Add or update tests under `tests/`. Stub browser/network calls where
   possible, then run the test and lint commands below. Verify that
   `/plugin/manifest.json` includes the provider, `/providers/example.js` is
   generated, and a selection reaches the standard `/play/{mode}/...` route.

`NontonGo` is registered as `nontongo`; its movie and episode URLs use the
TMDB ID, and its adapter clicks `button#playBtn.play-btn`, blocks JavaScript
popups, and captures the player's in-memory HLS playlist when it is exposed as
a `blob:` URL. Oxarus serves that playlist through the normal HLS proxy and
only forwards validated public HTTPS segment URLs.

`BaseProvider` uses `downloader.extract_video_stream(..., stream_only=True)` for
availability checks, and playback uses that same downloader dispatch. This
covers providers whose movie/episode page and HLS responses fit the shared
`ProviderSource` settings. A provider needing a different login, extraction,
or download flow also needs a provider-specific implementation in the capture
and playback path; overriding only `check()` is not sufficient to make the
selected stream playable. Keep the `ProbeResult` and `/play` token contracts,
and avoid logging signed media URLs or request secrets.

When using another device, make sure both devices are on the same reachable
network and allow TCP port `9500` through the computer's firewall. Replace
`your-computer` with the computer's local IP address; `localhost` will not
work from another device.

You can check that the server is running at:

```text
http://your-computer:9500/health
```

## Choosing a playback mode

**HLS streaming (default)** is recommended for modern players. It does not
keep a complete video file and usually starts sooner.

**Download mode** is useful when your player cannot handle HLS. Oxarus saves
the video in `downloads/` and serves it to Nuvio. This mode needs FFmpeg and
may take longer before playback starts.

## Troubleshooting

**Nuvio cannot open the manifest**

Check `public_url`, the computer's local IP address, the firewall, and that
the device running Nuvio can open `/health` in a browser.

**TMDB lookups fail / `tmdb_api_key is missing`**

Make sure `TMDB_API_KEY` is set before running `python server.py` (in the
same shell, or in the process manager launching Oxarus).

**Playback does not start**

Make sure Chromium was installed with `playwright install chromium`. For HLS,
confirm that the player supports `.m3u8` streams. Try the request again if the
source has expired.

If the provider is found but playback still fails, check the Oxarus logs for
capture or HLS probe errors. A successful HTTP response alone does not guarantee
that the player supports the stream's codecs. Before sharing logs or HAR files,
remove API keys, play tokens, signed URLs, query strings, and cookies.

**Download mode fails**

Check that FFmpeg is installed and available:

```bash
ffmpeg -version
```

Also check that Oxarus can write to the `downloads/` directory.

## Project files

```text
config.json                       Server settings (providers, addon)
server.py                         FastAPI routes, playback jobs, and HLS proxy
addon.py                          Provider probing, stream metadata, signed tokens
providers/base.py                 Provider contracts and shared HLS probe adapter
providers/__init__.py              Explicit provider registry and configuration factory
providers/<provider_id>.py         Provider metadata and source URL settings
configuration.py                  Config loading, defaults, and environment overrides
metadata.py                       TMDB lookups and request logging
downloader.py                     Browser-based HLS capture and download handling
provider/localserver.template.js   Generated legacy polling plugin
provider/provider.template.js      Generated per-provider Nuvio plugin
tests/                            Unit tests (stdlib unittest)
downloads/                         Downloaded videos (created when needed)
library.json                       Local index of downloaded videos
```

## Development checks

```bash
python -m unittest discover -s tests -v
ruff check server.py configuration.py addon.py downloader.py metadata.py tests/ providers/
python -m py_compile server.py configuration.py addon.py downloader.py metadata.py
```

Tests stub browser capture and TMDB requests, so the suite runs without
Chromium or a real API key. There is no separate build/package step.

Do not commit real TMDB or server API keys to Git. Both `TMDB_API_KEY` and
`OXARUS_API_KEY` are environment-only; any `tmdb_api_key` or `api_key` left in
`config.json` is ignored.
