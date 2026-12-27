import json
import os
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("NUVIO_CONFIG", BASE_DIR / "config.json"))
PROVIDER_TEMPLATE = BASE_DIR / "provider" / "localserver.template.js"
# Per-provider Nuvio plugin template: server.py renders one file per
# provider (e.g. /providers/atlantic.js) from this template.
PROVIDER_PLUGIN_TEMPLATE = BASE_DIR / "provider" / "provider.template.js"
LIBRARY_PATH = BASE_DIR / "library.json"

DEFAULTS: dict[str, Any] = {
    "host": "0.0.0.0",
    "port": 8000,
    "public_url": "",
    "cors_origins": ["*"],
    # Note: no "api_key" or "tmdb_api_key" here — both are environment-only
    # (OXARUS_API_KEY, TMDB_API_KEY).
    "tmdb_language": "fr-FR",
    "download_dir": "./downloads",
    "downloader": {"module": "downloader", "function": "extract_video_stream"},
    "max_concurrent_downloads": 1,
    "download_file_before": False,
    "hls_session_ttl_seconds": 7200,
    "hls_candidate_grace_seconds": 6,
    "retry_cooldown_seconds": 300,
    "video_extensions": [".mp4", ".mkv"],

    "stream_provider": "atlantic",
    "providers": [
        {"id": "atlantic", "name": "Atlantic", "enabled": True, "priority": 10},
    ],
    "addon": {
        "id": "com.oxarus.providers",
        "version": "1.0.0",
        "name": "Oxarus",
        "description": "Streams for movies and series from multiple providers.",
        "provider_timeout_seconds": 60,
        "probe_ttl_seconds": 600,
        "probe_failure_ttl_seconds": 300,
        "play_timeout_seconds": 300,
    },
    "provider": {
        "id": "local-server",
        "name": "My Local Server",
        "description": "Streams files downloaded by my personal server.",
        "version": "1.0.0",
        "author": "Me",
        "content_language": ["fr", "en"],
        "wait_seconds": 0,  # 0 = wait for the download to finish, with no limit
        "poll_seconds": 20,
    },
}

def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise SystemExit(f"Configuration file not found: {CONFIG_PATH}")
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = deep_merge(DEFAULTS, json.load(f))
    # Secrets are environment-only: ignore any values left in config.json
    # (e.g. in an older file) and read them from environment variables instead.
    cfg["tmdb_api_key"] = os.environ.get("TMDB_API_KEY", "").strip()
    cfg["api_key"] = os.environ.get("OXARUS_API_KEY", "").strip()
    return cfg