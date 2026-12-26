import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import addon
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


class ConfigCodecTests(unittest.TestCase):
    def test_round_trip(self):
        token = addon.encode_config(
            {"providers": ["vsembed", "atlantic"], "download_file_before": True},
            "secret",
            known_provider_ids=["atlantic", "vsembed"],
        )
        self.assertEqual(
            addon.decode_config(
                token, "secret", known_provider_ids=["atlantic", "vsembed"]
            ),
            {"providers": ["vsembed", "atlantic"], "download_file_before": True},
        )

    def test_tamper_and_wrong_secret_rejected(self):
        token = addon.encode_config({"providers": ["atlantic"]}, "secret")
        tampered = token[:-1] + ("0" if token[-1] != "0" else "1")
        self.assertIsNone(addon.decode_config(tampered, "secret"))
        self.assertIsNone(addon.decode_config(token, "other"))

    def test_unknown_provider_filtered(self):
        self.assertRaises(
            ValueError,
            addon.encode_config,
            {"providers": ["nope"]},
            "secret",
            known_provider_ids=["atlantic"],
        )
        self.assertIsNone(
            addon.decode_config(
                "not-a-token", "secret", known_provider_ids=["atlantic"]
            )
        )

    def test_play_token_round_trip_and_kind_separation(self):
        token = addon.encode_play_token(
            {
                "provider": "atlantic",
                "tmdb_id": "603",
                "imdb_id": "tt0133093",
                "media_type": "movie",
                "mode": "hls",
            },
            "s",
        )
        decoded = addon.decode_play_token(token, "s")
        self.assertEqual(decoded["provider"], "atlantic")
        self.assertIsNone(addon.decode_config(token, "s"))
        config = addon.encode_config({"providers": ["atlantic"]}, "s")
        self.assertIsNone(addon.decode_play_token(config, "s"))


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
                    "configurable": True,
                }
            }
        )
        self.assertEqual(manifest["name"], "X")
        self.assertEqual(manifest["resources"], ["stream"])
        self.assertEqual(manifest["types"], ["movie", "series"])
        self.assertEqual(manifest["idPrefixes"], ["tt", "tmdb"])
        self.assertEqual(manifest["catalogs"], [])
        self.assertTrue(manifest["behaviorHints"]["configurable"])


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


if __name__ == "__main__":
    unittest.main()
