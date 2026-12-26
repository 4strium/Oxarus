from __future__ import annotations

from typing import Any

from providers.atlantic import AtlanticProvider
from providers.base import ProbeResult, Provider, ResolvedContent
from providers.vsembed import VsEmbedProvider

__all__ = [
    "AtlanticProvider",
    "ProbeResult",
    "Provider",
    "ResolvedContent",
    "VsEmbedProvider",
    "build_providers",
    "known_provider_ids",
]

_CLASSES: dict[str, type] = {
    "atlantic": AtlanticProvider,
    "vsembed": VsEmbedProvider,
}
_DEFAULT_PRIORITY = {"atlantic": 10, "vsembed": 20}
_FALLBACK_SECRET = "oxarus-addon-config-fallback"


def known_provider_ids() -> list[str]:
    return list(_CLASSES)


def _timeout_from_cfg(cfg: dict) -> float:
    try:
        return float((cfg.get("addon") or {}).get("provider_timeout_seconds", 60) or 60)
    except (TypeError, ValueError):
        return 60.0


def build_providers(cfg: dict) -> list[Provider]:
    """Build enabled providers from cfg["providers"], falling back to cfg["stream_provider"]."""
    timeout = _timeout_from_cfg(cfg)
    raw = cfg.get("providers")
    specs: list[dict[str, Any]] = []
    if isinstance(raw, list) and raw:
        for entry in raw:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                continue
            if entry.get("enabled", True) is False:
                continue
            specs.append(entry)
    else:
        fallback = cfg.get("stream_provider") or "atlantic"
        specs = [{"id": fallback}]
    providers: list[Provider] = []
    for spec in specs:
        cls = _CLASSES.get(spec["id"])
        if cls is None:
            continue
        try:
            priority = int(spec.get("priority", _DEFAULT_PRIORITY.get(spec["id"], 50)))
        except (TypeError, ValueError):
            priority = _DEFAULT_PRIORITY.get(spec["id"], 50)
        providers.append(cls(priority=priority, timeout_seconds=timeout))
    providers.sort(key=lambda p: p.priority)
    return providers
