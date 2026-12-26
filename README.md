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

**Download mode fails**

Check that FFmpeg is installed and available:

```bash
ffmpeg -version
```

Also check that Oxarus can write to the `downloads/` directory.

## Project files

```text
config.json                    Server settings (providers, addon)
server.py                      FastAPI server: manifest, /stream, /play, HLS proxy
addon.py                       Addon logic: signed config/play tokens, probing, stream building
providers/                     One module per provider (atlantic, vsembed)
configuration.py               Config loading and defaults
metadata.py                    TMDB lookups (by TMDB id and by IMDb id)
downloader.py                  Browser-based stream capture
provider/localserver.template.js  Generated legacy Nuvio provider template
provider/provider.template.js     Generated per-provider Nuvio plugin template
tests/                         Unit tests (stdlib unittest)
downloads/                     Downloaded videos (created when needed)
library.json                   Local index of downloaded videos
```

## Tests

```bash
python -m unittest discover -s tests -v
```

Tests stub the browser capture and TMDB calls, so they run without Chromium
or a real API key.

Do not commit real TMDB or API keys to Git. The TMDB key is
`TMDB_API_KEY` (environment only); the server `api_key` can be set with
`OXARUS_API_KEY`.
