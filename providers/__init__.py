from __future__ import annotations

from typing import Any

from providers.atlantic import AtlanticProvider
from providers.base import (
    BaseProvider,
    ProbeResult,
    Provider,
    ProviderSource,
    ResolvedContent,
)
from providers.vsembed import VsEmbedProvider

__all__ = [
    "AtlanticProvider",
    "BaseProvider",
    "ProbeResult",
    "Provider",
    "ProviderSource",
    "ResolvedContent",
    "VsEmbedProvider",
    "build_providers",
    "known_provider_ids",
    "provider_name",
    "provider_source_config",
]

_PROVIDER_TYPES: tuple[type[BaseProvider], ...] = (
    AtlanticProvider,
    VsEmbedProvider,
)
_PROVIDER_CLASSES = {provider.id: provider for provider in _PROVIDER_TYPES}


def known_provider_ids() -> list[str]:
    return list(_PROVIDER_CLASSES)


def provider_name(provider_id: str) -> str | None:
    provider_type = _PROVIDER_CLASSES.get(provider_id)
    return provider_type.name if provider_type else None


def provider_source_config(provider_id: str) -> ProviderSource:
    provider_type = _PROVIDER_CLASSES.get(provider_id)
    if provider_type is None:
        raise ValueError(f"Unknown provider: {provider_id}")
    return provider_type.source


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
    seen: set[str] = set()
    for spec in specs:
        provider_id = spec["id"]
        provider_type = _PROVIDER_CLASSES.get(provider_id)
        if provider_type is None or provider_id in seen:
            continue
        seen.add(provider_id)
        try:
            priority = int(
                spec.get("priority", provider_type.default_priority)
            )
        except (TypeError, ValueError):
            priority = provider_type.default_priority
        providers.append(
            provider_type(
                priority=priority,
                timeout_seconds=timeout,
                name=spec.get("name"),
            )
        )
    providers.sort(key=lambda p: p.priority)
    return providers
