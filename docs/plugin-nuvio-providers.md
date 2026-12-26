# Specification: Nuvio plugin repository with several providers

## Goal
Build a Nuvio **plugin repository**: one `manifest.json` listing several providers, each a JavaScript file that runs **on the user's device**. No server, no API endpoints, no Stremio addon.

Reference: Nuvio Provider Development Guide, https://github.com/yoruix/nuvio-providers/blob/template/DOCUMENTATION.md

## Project layout

```
.
├── manifest.json        # provider registry
├── package.json
├── build.js             # bundling and transpiling (from the official template)
├── src/
│   ├── _template/
│   ├── shared/          # helpers bundled into each provider
│   └── <provider>/
│       ├── index.js     # exports getStreams
│       ├── extractor.js # source API logic
│       └── http.js      # fetch helpers
└── providers/
    └── <provider>.js    # build output, never edit by hand
```

Start from the `template` branch of the reference repository. Check that `build.js` does not treat `src/shared` as a provider (rename it with a leading `_` or adjust the script).

## Manifest

```json
{
  "name": "My Nuvio Providers",
  "version": "1.0.0",
  "scrapers": [
    {
      "id": "provider-a",
      "name": "Provider A",
      "description": "Public-domain movies",
      "version": "1.0.0",
      "author": "Your Name",
      "supportedTypes": ["movie"],
      "filename": "providers/provider-a.js",
      "enabled": true,
      "contentLanguage": ["en"],
      "formats": ["mp4"]
    },
    {
      "id": "provider-b",
      "name": "Provider B",
      "description": "Own media server",
      "version": "1.0.0",
      "author": "Your Name",
      "supportedTypes": ["movie", "tv"],
      "filename": "providers/provider-b.js",
      "enabled": true
    }
  ]
}
```

- One entry per provider, with a unique `id`.
- Optional fields seen in the template: `logo`, `limited`, `disabledPlatforms`, `supportsExternalPlayer`.
- Bump a provider's `version` on each release.

## Provider contract

```js
// src/<provider>/index.js
import { extractStreams } from './extractor.js';

async function getStreams(tmdbId, mediaType, season, episode) {
  try {
    return await extractStreams(tmdbId, mediaType, season, episode);
  } catch (error) {
    console.error('[ProviderA]', error.message);
    return [];
  }
}

module.exports = { getStreams };
```

- `tmdbId`: TMDB ID as a string (not an IMDb ID).
- `mediaType`: `"movie"` or `"tv"`.
- `season`, `episode`: 1-based numbers, `null` for movies.
- Return a Promise of an array; `[]` when nothing is found.
- Use the TMDB ID to get the title and year if the source searches by title. Do not commit private API keys.

### Stream object

```js
{
  name: "Provider A",
  title: "1080p • English",
  url: "https://media.example.com/video.mp4",
  quality: "1080p",                       // 4K, 1080p, 720p, CAM
  headers: { "User-Agent": "MyPlugin" }   // optional
}
```

## Runtime constraints (Hermes / React Native)
- Plugins cannot run raw `async/await`: ship only the transpiled files in `providers/`.
- No Node built-ins (`fs`, `path`, `crypto`); use `fetch`.
- No relative imports at runtime: each provider must be one bundled file.
- No network calls or heavy work at top level; everything goes inside `getStreams`.
- Keep dependencies small.

## Multiple providers
- Each provider is independent: the app lets users enable or disable it.
- There is no central `/stream` handler or aggregator to write.
- Shared code goes in a shared folder and is bundled into each output file.
- One failing provider returns `[]`; set request timeouts.

## Commands

```bash
npm install
node build.js                      # build all providers
node build.js provider-a           # build one
node build.js --minify             # release build
npm run build:watch
npm start                          # serve manifest.json and providers/ locally
```

## Testing
1. Node: `require('./providers/provider-a.js')` and call `getStreams` with a known TMDB ID.
2. In the app: a **debug build** of Nuvio, Settings > Developer > Plugin Tester.
   - "Repo Tester": `http://<computer-ip>:3000/manifest.json` (same Wi-Fi network).
   - Play at least one result per provider.
3. Test both normal and minified builds. Passing in Node does not guarantee it works in the app.

## Publishing
Build, update `manifest.json`, commit (including `providers/`), push. Users add the raw repository URL in Nuvio under Settings > Plugins.

## Acceptance criteria
- [ ] `manifest.json` lists every provider and each `filename` exists.
- [ ] Every provider exports `getStreams` and returns an array.
- [ ] Unknown IDs return `[]` without crashing.
- [ ] TV requests return the correct season and episode.
- [ ] Built files contain no `async` functions or relative imports.
- [ ] Each provider passes the Plugin Tester and plays in Nuvio.
