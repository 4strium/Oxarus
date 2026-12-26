from __future__ import annotations

from providers.base import BaseProvider, ProviderSource


class AtlanticProvider(BaseProvider):
    id = "atlantic"
    name = "Atlantic"
    default_priority = 10
    source = ProviderSource(
        base_url="https://atlantic.bz/",
        movie_url="https://atlantic.bz/watch/{}",
        tv_url="https://atlantic.bz/watch/{}/{}/{}",
    )
