from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar, Protocol, runtime_checkable


@dataclass
class ResolvedContent:
    tmdb_id: str = ""
    imdb_id: str = ""
    title: str = ""
    media_type: str = "movie"  # "movie" | "series"
    season: int | None = None
    episode: int | None = None


@dataclass(frozen=True)
class ProviderSource:
    base_url: str
    movie_url: str
    tv_url: str
    url_markers: tuple[str, ...] = ()
    tmdb_supported: bool = True
    hls_referer: bool = True


@dataclass
class ProbeResult:
    available: bool = False
    playlist_url: str | None = None
    quality: str | None = None
    filename: str | None = None
    title: str | None = None
    error: str | None = None
    variants: list[dict[str, Any]] = field(default_factory=list)


@runtime_checkable
class Provider(Protocol):
    id: str
    name: str
    priority: int
    timeout_seconds: float

    async def check(self, content: ResolvedContent) -> ProbeResult: ...


def _content_type(content: ResolvedContent) -> str:
    return "tv" if content.media_type in ("tv", "series", "show") else "movie"


async def _extract_probe(provider_id: str, content: ResolvedContent) -> ProbeResult:
    """Probe via extract_video_stream(stream_only=True): capture only, no download."""
    if not content.tmdb_id:
        return ProbeResult(available=False, error="missing tmdb_id")
    if content.media_type in ("tv", "series", "show") and (
        content.season is None or content.episode is None
    ):
        return ProbeResult(
            available=False, error="season and episode are required for a series"
        )
    # Lazy import: downloader pulls in Playwright; keep provider modules importable without it.
    from downloader import extract_video_stream

    result = extract_video_stream(
        provider_id,
        content.tmdb_id,
        content_type=_content_type(content),
        season=content.season,
        episode=content.episode,
        stream_only=True,
    )
    if hasattr(result, "__await__"):
        result = await result
    if isinstance(result, dict):
        playlist_url = result.get("playlist_url") or result.get("url")
        if isinstance(playlist_url, str) and playlist_url.startswith(
            ("http://", "https://")
        ):
            return ProbeResult(
                available=True,
                playlist_url=playlist_url,
                quality=result.get("quality")
                if isinstance(result.get("quality"), str)
                else None,
                filename=result.get("filename")
                if isinstance(result.get("filename"), str)
                else None,
                title=result.get("title")
                if isinstance(result.get("title"), str)
                else None,
                variants=[
                    variant
                    for variant in result.get("variants", [])
                    if isinstance(variant, dict)
                ]
                if isinstance(result.get("variants"), list)
                else [],
            )
        return ProbeResult(available=False, error="capture returned no playlist URL")
    if isinstance(result, str) and result.startswith(("http://", "https://")):
        return ProbeResult(available=True, playlist_url=result)
    return ProbeResult(available=False, error="capture returned an unexpected result")


class BaseProvider:
    id: ClassVar[str]
    name: ClassVar[str]
    default_priority: ClassVar[int] = 50
    source: ClassVar[ProviderSource]

    def __init__(
        self,
        priority: int | None = None,
        timeout_seconds: float = 60.0,
        name: str | None = None,
    ) -> None:
        self.priority = self.default_priority if priority is None else priority
        self.timeout_seconds = float(timeout_seconds)
        self.name = (
            name.strip()
            if isinstance(name, str) and name.strip()
            else type(self).name
        )

    async def check(self, content: ResolvedContent) -> ProbeResult:
        return await _extract_probe(self.id, content)
