from __future__ import annotations

from providers.base import ProbeResult, ResolvedContent, _extract_probe


class AtlanticProvider:
    id = "atlantic"
    name = "Atlantic"

    def __init__(self, priority: int = 10, timeout_seconds: float = 60.0) -> None:
        self.priority = priority
        self.timeout_seconds = timeout_seconds

    async def check(self, content: ResolvedContent) -> ProbeResult:
        try:
            return await _extract_probe(self.id, content)
        except Exception as exc:  # noqa: BLE001 - probe failures mean "not available"
            return ProbeResult(available=False, error=f"{type(exc).__name__}: {exc}")
