from __future__ import annotations

from providers.base import BaseProvider, ProviderSource


class VsEmbedProvider(BaseProvider):
    id = "vsembed"
    name = "VsEmbed"
    default_priority = 20
    source = ProviderSource(
        base_url="https://vsembed.ru/",
        movie_url="https://vsembed.ru/embed/movie/{}/",
        tv_url="https://vsembed.ru/embed/tv/{}?season={}&episode={}",
        url_markers=(".m3u8", "token="),
        tmdb_supported=False,
        hls_referer=False,
    )
