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

### Other settings

Edit `config.json` for the rest:

```json
{
  "public_url": "",
  "download_file_before": false,
  "hls_candidate_grace_seconds": 6,
  "hls_debug": false,
  "stream_provider": "atlantic",
  "providers": [
    { "id": "atlantic", "enabled": true, "priority": 10 },
    { "id": "vsembed", "enabled": true, "priority": 20 }
  ],
  "addon": {
    "id": "com.oxarus.providers",
    "version": "1.0.0",
    "name": "Oxarus",
    "description": "Streams for movies and series from multiple providers.",
    "configurable": true,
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
- `hls_debug: false` keeps HLS proxy diagnostics off by default. Temporarily
  set it to `true` when troubleshooting playback, then restart Oxarus.
- `public_url`: the address Nuvio can reach, e.g.
  `http://192.168.1.25:9500`, when Nuvio runs on another device.
- `providers`: the providers the addon checks, lowest `priority` first.
  Known ids are `atlantic` (higher quality) and `vsembed` (lower bitrate,
  faster streaming). Set `enabled` to `false` to hide a provider. If
  `providers` is absent, `stream_provider` is used as a single-provider
  fallback.
- `addon`: manifest metadata (`id`, `version`, `name`, `description`),
  `configurable`, and timeout/TTL settings in seconds. Per-provider probing
  is capped by `provider_timeout_seconds`; one slow or broken provider never
  blocks the others.
- `api_key` (optional) protects the server. Prefer setting it with the
  `OXARUS_API_KEY` environment variable instead of `config.json`.

## Start Oxarus

```bash
source .venv/bin/activate
export TMDB_API_KEY="your-tmdb-key"   # Linux/macOS; see Configure above
python server.py
```

The terminal displays the manifest address:

```text
http://your-computer:9500/manifest.json
```

Add this address to Nuvio. Then search for a movie or TV episode as usual.

### Choosing providers

Open `http://your-computer:9500/configure` in a browser to pick which
providers to query and whether playback should stream (HLS) or download the
file first. It generates a personal install URL
(`http://your-computer:9500/{config}/manifest.json`) — install that instead
of the plain manifest. Only the selected providers are queried. The plain
manifest keeps working with all enabled providers.

### How provider selection works

1. When you open a title, Oxarus checks each provider one by one (sequentially)
   to see whether it has the movie or episode. A provider that is slow or
   fails is skipped without blocking the rest.
2. Nuvio then shows one entry per available provider.
3. Only after you select an entry does Oxarus start capturing or downloading
   from that provider — nothing heavy runs for providers you did not pick.

### Per-provider plugins

The plugin manifest at `/plugin/manifest.json` lists one Nuvio plugin per
 enabled provider (`oxarus-atlantic`, `oxarus-vsembed`, …). Each plugin is
 served, generated from `provider/provider.template.js`, at
 `/providers/{provider}.js` (also aliased under `/plugin/providers/{provider}.js`,
 where Nuvio resolves the manifest's relative filename) and only asks the
 server about its own provider:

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
   Referer/Origin or a request without those headers is tried first.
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

To inspect what the HLS proxy is actually returning:

1. Set `"hls_debug": true` in `config.json` and restart Oxarus.
2. Keep the Oxarus terminal open, select the stream in Nuvio, and press Play.
3. Look for `HLS debug` lines. They report the upstream host/resource category,
   HTTP status, MIME type, response byte count, a payload classification,
   request Origin, and Range header. They do not print playlist/segment bodies
   or upstream query strings. HLS access-log paths are also shortened to hide
   resource tokens.
4. Interpret the results:
   - `status=502` or another 5xx means the upstream CDN request failed.
   - A 2xx playlist should show `payload=hls-playlist` and a non-zero byte
     count. A 2xx segment should show a media classification such as
     `mpeg-ts` or `fragmented-mp4` and non-zero bytes.
   - A 2xx response classified as `html` or `json` is likely an error/challenge
     page rather than video data; Oxarus emits a warning for it. `other` is only
     a heuristic miss and is not, by itself, proof that the bytes are invalid.
   - For a complete `200` response from `mp4-proxy`, Oxarus recognizes a JPEG
     wrapper only when its parsed end marker is immediately followed by a
     complete, packet-aligned MPEG-TS stream. It removes that wrapper and serves
     the verified suffix as `video/mp2t`; debug output labels it
     `jpeg-prefixed-mpeg-ts`. Other bodies and partial responses are unchanged.
   - If playlists and segments return non-empty media payloads but Nuvio still
     does not play, collect the player-side error/codec message as the next
     diagnostic; HTTP 200 alone does not prove the player decoded the stream.
5. Set `hls_debug` back to `false` and restart after collecting the relevant
   lines.

Before sharing logs or HAR files, remove API keys, play tokens, signed URLs,
query strings, and cookies. The diagnostic log itself omits upstream URLs and
bodies, but other application/browser logs can still contain sensitive values.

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

Do not commit real TMDB or API keys to Git. The TMDB key is
`TMDB_API_KEY` (environment only); the server `api_key` can be set with
`OXARUS_API_KEY`.
