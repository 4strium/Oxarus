from __future__ import annotations

from providers.base import BaseProvider, ProviderSource


class NontonGoProvider(BaseProvider):
    id = "nontongo"
    name = "NontonGo"
    default_priority = 20
    source = ProviderSource(
        base_url="https://www.nontongo.win/",
        movie_url="https://www.nontongo.win/embed/movie/{}",
        tv_url="https://www.nontongo.win/embed/tv/{}/{}/{}",
        play_button_selector="button#playBtn.play-btn",
        capture_blob_playlists=True,
        block_popups=True,
    )
