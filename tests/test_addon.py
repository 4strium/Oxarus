import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import addon
from providers import build_providers, known_provider_ids, provider_source_config
from providers.base import ProbeResult, ResolvedContent


class StubProvider:
    def __init__(
        self,
        provider_id,
        name,
        priority,
        *,
        result=None,
        error=None,
        delay=0.0,
        timeout_seconds=1.0,
    ):
        self.id = provider_id
        self.name = name
        self.priority = priority
        self.timeout_seconds = timeout_seconds
        self._result = result
        self._error = error
        self._delay = delay
        self.calls = 0

    async def check(self, content):
        self.calls += 1
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error:
            raise self._error
        return self._result


CONTENT = ResolvedContent(
    tmdb_id="603", imdb_id="tt0133093", title="The Matrix", media_type="movie"
)


class ProviderRegistryTests(unittest.TestCase):
    def test_provider_registration_drives_configuration_and_source_settings(self):
        self.assertEqual(known_provider_ids(), ["atlantic", "nontongo"])
        configured = build_providers(
            {
                "providers": [
                    {"id": "atlantic", "name": "Custom Atlantic", "priority": 5},
                    {"id": "unknown", "enabled": True},
                    {"id": "atlantic", "priority": 1},
                ],
                "addon": {"provider_timeout_seconds": 12},
            }
        )

        self.assertEqual([provider.id for provider in configured], ["atlantic"])
        self.assertEqual([provider.priority for provider in configured], [5])
        self.assertEqual([provider.name for provider in configured], ["Custom Atlantic"])
        self.assertEqual([provider.timeout_seconds for provider in configured], [12])
        source = provider_source_config("atlantic")
        self.assertTrue(source.tmdb_supported)
        self.assertTrue(source.hls_referer)
        self.assertEqual(source.url_markers, ())

        nontongo = provider_source_config("nontongo")
        self.assertEqual(nontongo.base_url, "https://www.nontongo.win/")
        self.assertEqual(
            nontongo.movie_url.format("603"),
            "https://www.nontongo.win/embed/movie/603",
        )
        self.assertEqual(
            nontongo.tv_url.format("1399", 1, 2),
            "https://www.nontongo.win/embed/tv/1399/1/2",
        )
        self.assertEqual(nontongo.play_button_selector, "button#playBtn.play-btn")
        self.assertTrue(nontongo.capture_blob_playlists)
        self.assertTrue(nontongo.block_popups)


class PlayTokenTests(unittest.TestCase):
    def test_play_token_round_trip_and_kind_separation(self):
        token = addon.encode_play_token(
            {
                "provider": "atlantic",
                "tmdb_id": "603",
                "imdb_id": "tt0133093",
                "media_type": "movie",
                "mode": "hls",
                "quality": "872p",
                "variant_selection": True,
                "audio_group": "stereo",
            },
            "s",
        )
        decoded = addon.decode_play_token(token, "s")
        self.assertEqual(decoded["provider"], "atlantic")
        self.assertEqual(decoded["quality"], "872p")
        self.assertTrue(decoded["variant_selection"])
        self.assertEqual(decoded["audio_group"], "stereo")


class ParseTests(unittest.TestCase):
    def test_parse_content_id(self):
        self.assertEqual(addon.parse_content_id("tt0133093"), ("imdb", "tt0133093"))
        self.assertEqual(addon.parse_content_id("603"), ("tmdb", "603"))
        self.assertEqual(addon.parse_content_id("tmdb:603"), ("tmdb", "603"))
        self.assertIsNone(addon.parse_content_id("tt"))
        self.assertIsNone(addon.parse_content_id("nope"))
        self.assertIsNone(addon.parse_content_id(""))


class ManifestTests(unittest.TestCase):
    def test_manifest_shape(self):
        manifest = addon.build_manifest(
            {
                "addon": {
                    "id": "com.example.x",
                    "version": "1.0.0",
                    "name": " X ",
                }
            }
        )
        self.assertEqual(manifest["name"], "X")
        self.assertEqual(manifest["resources"], ["stream"])
        self.assertEqual(manifest["types"], ["movie", "series"])
        self.assertEqual(manifest["idPrefixes"], ["tt", "tmdb"])
        self.assertEqual(manifest["catalogs"], [])
        self.assertFalse(manifest["behaviorHints"]["configurable"])


class CollectStreamsTests(unittest.TestCase):
    def test_sequential_order_failure_and_timeout_isolation(self):
        order = []

        class Recording(StubProvider):
            async def check(self, content):
                order.append(self.id)
                return await super().check(content)

        providers = [
            Recording(
                "first",
                "First",
                10,
                result=ProbeResult(
                    available=True,
                    playlist_url="https://a.example.com/v.m3u8",
                    quality="1080p",
                    filename="a.m3u8",
                ),
            ),
            Recording("broken", "Broken", 20, error=RuntimeError("boom")),
            Recording("slow", "Slow", 30, delay=5.0, timeout_seconds=0.1),
            Recording(
                "last",
                "Last",
                40,
                result=ProbeResult(
                    available=True,
                    playlist_url="https://b.example.com/v.m3u8",
                    quality="720p",
                ),
            ),
        ]
        cache = addon.ProbeCache()
        streams = asyncio.run(
            addon.collect_streams(
                providers,
                CONTENT,
                cache=cache,
                base_url="http://srv:9500",
                mode="hls",
                secret="s",
            )
        )
        self.assertEqual(
            order, ["first", "broken", "slow", "last"]
        )  # one by one, in priority order
        self.assertEqual([s["name"] for s in streams], ["First 1080p", "Last 720p"])
        self.assertEqual(streams[0]["behaviorHints"]["bingeGroup"], "first-1080p")
        self.assertIn("/play/hls/first/", streams[0]["url"])
        # Second call hits the probe cache for the successful probes.
        asyncio.run(
            addon.collect_streams(
                providers,
                CONTENT,
                cache=cache,
                base_url="http://srv:9500",
                mode="hls",
                secret="s",
            )
        )
        self.assertEqual(providers[0].calls, 1)
        self.assertEqual(providers[3].calls, 1)

    def test_dedup_by_url(self):
        stream = {"url": "http://x/1", "name": "A"}
        self.assertEqual(addon.dedup_streams([stream, dict(stream)]), [stream])

    def test_exposes_each_quality_once_and_signs_only_the_selection(self):
        provider = StubProvider(
            "atlantic",
            "Atlantic",
            10,
            result=ProbeResult(
                available=True,
                playlist_url="https://stream.example/master.m3u8?sig=master-secret",
                quality="872p",
                variants=[
                    {
                        "url": "https://cdn.example/video_872p.m3u8?sig=872-secret",
                        "quality": "872p",
                        "height": 872,
                        "audio_group": "stereo",
                    },
                    {
                        "url": "https://cdn.example/video_872p.m3u8?sig=surround-secret",
                        "quality": "872p",
                        "height": 872,
                        "audio_group": "surround",
                    },
                    {
                        "url": "https://cdn.example/video_1744p.m3u8?sig=1744-secret",
                        "quality": "1744p",
                        "height": 1744,
                        "width": 3838,
                        "pixel_height": 1744,
                        "resolution": "3838x1744",
                        "bandwidth": 12_500_000,
                        "codecs": "hvc1.2.4.L153,ec-3",
                        "audio_group": "stereo",
                        "audio_name": "English Stereo",
                        "audio_channels": "2",
                        "audio_language": "en",
                    },
                    {
                        "url": "https://cdn.example/video_580p.m3u8?sig=580-secret",
                        "quality": "580p",
                        "height": 580,
                        "audio_group": "stereo",
                    },
                ],
            ),
        )
        streams = asyncio.run(
            addon.collect_streams(
                [provider],
                CONTENT,
                cache=addon.ProbeCache(),
                base_url="http://srv:9500",
                mode="hls",
                secret="secret",
            )
        )

        self.assertEqual(
            [stream["name"] for stream in streams],
            ["Atlantic 1744p", "Atlantic 872p", "Atlantic 580p"],
        )
        self.assertEqual(len(streams), 3)
        for stream, quality in zip(streams, ("1744p", "872p", "580p")):
            self.assertEqual(stream["resolution"], quality)
            self.assertEqual(stream["height"], int(quality[:-1]))
            self.assertIn(quality, stream["title"])
            self.assertIn(quality, stream["description"])
            token = stream["url"].rsplit("/", 1)[1]
            payload = addon.decode_play_token(token, "secret")
            self.assertEqual(payload["quality"], quality)
            self.assertTrue(payload["variant_selection"])
            self.assertEqual(payload["audio_group"], "stereo")
            self.assertNotIn("cdn.example", token)
            self.assertNotIn("sig=", token)

        highest = streams[0]
        self.assertEqual(highest["dimensions"], "3838x1744")
        self.assertEqual(highest["width"], 3838)
        self.assertEqual(highest["pixel_height"], 1744)
        self.assertEqual(highest["video_codec"], "H.265")
        self.assertEqual(highest["audio"], ["E-AC-3 2.0 EN"])
        self.assertEqual(highest["bitrate"], "12.5 Mb/s")
        self.assertEqual(
            highest["available_qualities"], ["1744p", "872p", "580p"]
        )
        self.assertIn("H.265", highest["title"])
        self.assertIn("E-AC-3 2.0 EN", highest["description"])


if __name__ == "__main__":
    unittest.main()
