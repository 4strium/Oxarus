import os
import sys
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("TMDB_API_KEY", "test-key")

from fastapi.testclient import TestClient

import addon
import server
from providers.base import ProbeResult, ResolvedContent


class StubProvider:
    def __init__(
        self,
        provider_id,
        name,
        priority,
        *,
        available=True,
        quality="1080p",
        variants=None,
    ):
        self.id = provider_id
        self.name = name
        self.priority = priority
        self.timeout_seconds = 5.0
        self.available = available
        self.quality = quality
        self.variants = variants or []
        self.calls = 0

    async def check(self, content):
        self.calls += 1
        if not self.available:
            return ProbeResult(available=False, error="not here")
        return ProbeResult(
            available=True,
            playlist_url=f"https://{self.id}.example.com/v.m3u8",
            quality=self.quality,
            filename="v.m3u8",
            variants=self.variants,
        )


class ServerAddonTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(server.app)
        server.probe_cache.clear()


    def test_hls_proxy_forwards_range_and_preserves_partial_response(self):
        session_id = "range-proxy-test"
        server.hls_sessions[session_id] = {
            "url": "https://cdn.example/original.m3u8",
            "created": server.time.time(),
            "last_access": server.time.time(),
            "allowed_hosts": {"cdn.example"},
            "header_sets": [("https://atlantic.bz/", "https://atlantic.bz")],
            "host_header_index": {},
        }
        self.addCleanup(server.hls_sessions.pop, session_id, None)

        responses = [
            server.httpx.Response(
                307,
                headers={"Location": "https://cdn.example/media.bin?sig=next"},
            ),
            server.httpx.Response(
                206,
                content=b"abc",
                headers={
                    "Content-Type": "video/mp4",
                    "Content-Range": "bytes 10-12/20",
                    "Accept-Ranges": "bytes",
                },
            ),
        ]

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                self.calls = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, *, headers):
                self.calls.append((url, headers))
                return responses.pop(0)

        fake_client = FakeAsyncClient()
        resource = server._encode_hls_resource(
            "https://cdn.example/media.bin?sig=initial"
        )
        with mock.patch.object(
            server.httpx, "AsyncClient", return_value=fake_client
        ):
            response = self.client.get(
                f"/hls/{session_id}/{resource}", headers={"Range": "bytes=10-12"}
            )

        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b"abc")
        self.assertEqual(response.headers["content-range"], "bytes 10-12/20")
        self.assertEqual(response.headers["accept-ranges"], "bytes")
        self.assertEqual(len(fake_client.calls), 2)
        self.assertTrue(
            all(call_headers["Range"] == "bytes=10-12" for _, call_headers in fake_client.calls)
        )

    def test_nontongo_inline_segments_ignore_range_without_byte_ranges(self):
        session_id = "nontongo-no-range-test"
        segment_url = "https://cdn.example/segment.ts"
        playlist = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            "#EXTINF:4.0,\n"
            f"{segment_url}\n"
            "#EXT-X-ENDLIST\n"
        )
        ignored_segments = server._inline_hls_segments_without_byte_ranges(
            playlist, "https://player.vidmario.net/"
        )
        self.assertEqual(ignored_segments, {segment_url})
        server.hls_sessions[session_id] = {
            "url": "https://player.vidmario.net/__oxarus_blob__/captured.m3u8",
            "provider": "nontongo",
            "created": server.time.time(),
            "last_access": server.time.time(),
            "allowed_hosts": {"player.vidmario.net", "cdn.example"},
            "playlist_content": playlist,
            "playlist_base_url": "https://player.vidmario.net/",
            "range_ignored_segments": ignored_segments,
            "header_sets": [("https://player.vidmario.net/", "https://player.vidmario.net")],
            "host_header_index": {},
        }
        self.addCleanup(server.hls_sessions.pop, session_id, None)

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                self.calls = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, *, headers):
                self.calls.append((url, headers))
                return server.httpx.Response(
                    200,
                    content=b"complete-segment",
                    headers={"Content-Type": "video/mp2t"},
                )

        fake_client = FakeAsyncClient()
        resource = server._encode_hls_resource(segment_url)
        with mock.patch.object(
            server.httpx, "AsyncClient", return_value=fake_client
        ):
            response = self.client.get(
                f"/hls/{session_id}/{resource}", headers={"Range": "bytes=0-"}
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"complete-segment")
        self.assertEqual(len(fake_client.calls), 1)
        self.assertNotIn("Range", fake_client.calls[0][1])

    def test_nontongo_inline_byterange_segments_forward_range(self):
        session_id = "nontongo-byterange-test"
        segment_url = "https://cdn.example/segment.ts"
        playlist = (
            "#EXTM3U\n"
            "#EXTINF:4.0,\n"
            "#EXT-X-BYTERANGE:3@0\n"
            f"{segment_url}\n"
        )
        ignored_segments = server._inline_hls_segments_without_byte_ranges(
            playlist, "https://player.vidmario.net/"
        )
        self.assertEqual(ignored_segments, set())
        server.hls_sessions[session_id] = {
            "url": "https://player.vidmario.net/__oxarus_blob__/captured.m3u8",
            "provider": "nontongo",
            "created": server.time.time(),
            "last_access": server.time.time(),
            "allowed_hosts": {"player.vidmario.net", "cdn.example"},
            "playlist_content": playlist,
            "playlist_base_url": "https://player.vidmario.net/",
            "range_ignored_segments": ignored_segments,
            "header_sets": [("https://player.vidmario.net/", "https://player.vidmario.net")],
            "host_header_index": {},
        }
        self.addCleanup(server.hls_sessions.pop, session_id, None)

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                self.calls = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, *, headers):
                self.calls.append((url, headers))
                return server.httpx.Response(
                    206,
                    content=b"abc",
                    headers={
                        "Content-Type": "video/mp2t",
                        "Content-Range": "bytes 0-2/100",
                    },
                )

        fake_client = FakeAsyncClient()
        resource = server._encode_hls_resource(segment_url)
        with mock.patch.object(
            server.httpx, "AsyncClient", return_value=fake_client
        ):
            response = self.client.get(
                f"/hls/{session_id}/{resource}", headers={"Range": "bytes=0-2"}
            )

        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.content, b"abc")
        self.assertEqual(fake_client.calls[0][1]["Range"], "bytes=0-2")

    def _stubbed(self):
        providers = [
            StubProvider("atlantic", "Atlantic", 10),
            StubProvider("backup", "Backup", 20, available=False, quality="720p"),
        ]
        content = ResolvedContent(
            tmdb_id="603", imdb_id="tt0133093", title="The Matrix", media_type="movie"
        )
        patchers = [
            mock.patch.object(server, "build_providers", return_value=providers),
            mock.patch.object(server, "resolve_content", return_value=content),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_manifest(self):
        r = self.client.get("/manifest.json", headers={"Origin": "http://player"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["resources"], ["stream"])
        self.assertEqual(body["types"], ["movie", "series"])
        self.assertEqual(r.headers.get("access-control-allow-origin"), "*")

    def test_plugin_manifest_kept(self):
        r = self.client.get("/plugin/manifest.json")
        self.assertEqual(r.status_code, 200)
        self.assertIn("scrapers", r.json())

    def test_unknown_and_malformed_return_empty(self):
        with mock.patch.object(server, "resolve_content", return_value=None):
            self.assertEqual(
                self.client.get("/stream/movie/tt0000000.json").json(), {"streams": []}
            )
            self.assertEqual(
                self.client.get("/stream/movie/nope!.json").json(), {"streams": []}
            )
            self.assertEqual(
                self.client.get("/stream/series/tt0944947.json").json(), {"streams": []}
            )

    def test_stream_one_entry_per_available_provider(self):
        self._stubbed()
        r = self.client.get("/stream/movie/tt0133093.json")
        self.assertEqual(r.status_code, 200)
        streams = r.json()["streams"]
        self.assertEqual(len(streams), 1)  # backup unavailable
        self.assertEqual(streams[0]["name"], "Atlantic 1080p")
        self.assertIn("/play/hls/atlantic/", streams[0]["url"])
        # A second provider becomes available -> two labelled entries, no duplicates.
        server.probe_cache.clear()
        with mock.patch.object(
            server,
            "build_providers",
            return_value=[
                StubProvider("atlantic", "Atlantic", 10),
                StubProvider("backup", "Backup", 20, quality="720p"),
            ],
        ):
            streams = self.client.get("/stream/movie/tt0133093.json").json()["streams"]
        self.assertEqual(
            [s["name"] for s in streams], ["Atlantic 1080p", "Backup 720p"]
        )
        self.assertEqual(len({s["url"] for s in streams}), 2)

    def test_play_hls_uses_cached_probe_without_job(self):
        content = ResolvedContent(
            tmdb_id="603", imdb_id="tt0133093", title="The Matrix", media_type="movie"
        )
        server.probe_cache.put(
            addon.probe_cache_key("atlantic", content),
            ProbeResult(
                available=True,
                playlist_url="https://atlantic.example.com/v.m3u8",
                quality="1080p",
            ),
        )
        token = addon.encode_play_token(
            {
                "provider": "atlantic",
                "tmdb_id": "603",
                "imdb_id": "tt0133093",
                "media_type": "movie",
                "mode": "hls",
            },
            addon.signing_secret(server.cfg),
        )
        with mock.patch.object(server, "ensure_job") as ensure_job:
            r = self.client.get(f"/play/hls/atlantic/{token}", follow_redirects=False)
        self.assertEqual(r.status_code, 307)
        self.assertIn("/hls/", r.headers["location"])
        ensure_job.assert_not_called()
        self.assertEqual(
            self.client.get(
                "/play/hls/atlantic/not-a-token", follow_redirects=False
            ).status_code,
            400,
        )

    def test_play_hls_proxies_captured_blob_playlist_from_memory(self):
        content = ResolvedContent(
            tmdb_id="603", imdb_id="tt0133093", title="The Matrix", media_type="movie"
        )
        playlist = (
            "#EXTM3U\n"
            "#EXT-X-TARGETDURATION:3\n"
            "#EXTINF:1.0,\n"
            "https://v1.infinix.st/api?d=opaque&seg=l1080s_seg00000.png\n"
        )
        server.probe_cache.put(
            addon.probe_cache_key("nontongo", content),
            ProbeResult(
                available=True,
                playlist_url="https://player.vidmario.net/__oxarus_blob__/blob-id.m3u8",
                playlist_content=playlist,
                playlist_base_url="https://player.vidmario.net/",
                quality="Auto",
            ),
        )
        token = addon.encode_play_token(
            {
                "provider": "nontongo",
                "tmdb_id": "603",
                "imdb_id": "tt0133093",
                "media_type": "movie",
                "mode": "hls",
            },
            addon.signing_secret(server.cfg),
        )

        play = self.client.get(
            f"/play/hls/nontongo/{token}", follow_redirects=False
        )
        self.assertEqual(play.status_code, 307)
        root_path = urlsplit(play.headers["location"]).path
        session_id = root_path.split("/hls/", 1)[1].split("/", 1)[0]
        session = server.hls_sessions[session_id]
        self.addCleanup(server.hls_sessions.pop, session_id, None)
        self.assertEqual(session["provider"], "nontongo")
        self.assertEqual(
            session["range_ignored_segments"],
            {"https://v1.infinix.st/api?d=opaque&seg=l1080s_seg00000.png"},
        )
        with mock.patch.object(
            server.httpx, "AsyncClient", side_effect=AssertionError("blob must stay in memory")
        ):
            response = self.client.get(root_path)

        self.assertEqual(response.status_code, 200)
        self.assertIn("#EXTINF:1.0,", response.text)
        segment_line = next(
            line for line in response.text.splitlines() if line.startswith("http://testserver/hls/")
        )
        self.assertNotIn("v1.infinix.st", segment_line)
        self.assertNotIn("blob:", response.text)

    def test_play_hls_applies_quality_selection_from_signed_token(self):
        content = ResolvedContent(
            tmdb_id="603", imdb_id="tt0133093", title="The Matrix", media_type="movie"
        )
        master_url = "https://stream.example/master.m3u8?sig=master-secret"
        variants = [
            {
                "url": "https://cdn.example/video_1744p.m3u8?sig=1744-secret",
                "quality": "1744p",
                "height": 1744,
                "audio_group": "stereo",
            },
            {
                "url": "https://cdn.example/video_872p.m3u8?sig=872-secret",
                "quality": "872p",
                "height": 872,
                "audio_group": "stereo",
            },
        ]
        server.probe_cache.put(
            addon.probe_cache_key("atlantic", content),
            ProbeResult(
                available=True,
                playlist_url=master_url,
                quality="1744p",
                variants=variants,
            ),
        )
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
            addon.signing_secret(server.cfg),
        )
        with mock.patch.object(server, "ensure_job") as ensure_job:
            response = self.client.get(
                f"/play/hls/atlantic/{token}", follow_redirects=False
            )

        self.assertEqual(response.status_code, 307)
        session_id = response.headers["location"].split("/hls/", 1)[1].split("/", 1)[0]
        session = server.hls_sessions[session_id]
        self.addCleanup(server.hls_sessions.pop, session_id, None)
        self.assertEqual(
            session["variant_filter"],
            {(variants[1]["url"], "stereo")},
        )
        ensure_job.assert_not_called()
        self.assertNotIn("cdn.example", token)
        self.assertNotIn("sig=", token)

    def test_hls_proxy_filters_master_to_selected_quality_and_audio_group(self):
        session_id = "quality-filter-test"
        master_url = "https://stream.example/master.m3u8?sig=master"
        selected_url = "https://video.example/872.m3u8?sig=probe"
        renewed_url = "https://video.example/872.m3u8?sig=refreshed"
        master = (
            "#EXTM3U\n"
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="stereo",NAME="English",URI="https://audio.example/stereo.m3u8?sig=a"\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="surround",NAME="English",URI="https://audio.example/surround.m3u8?sig=b"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=5,RESOLUTION=1920x1744,AUDIO="stereo"\n'
            "https://video.example/1744.m3u8?sig=high\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=3,RESOLUTION=1280x872,AUDIO="stereo"\n'
            f"{renewed_url}\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=3,RESOLUTION=1280x872,AUDIO="surround"\n'
            "https://video.example/872-surround.m3u8?sig=other\n"
        )
        now = server.time.time()
        server.hls_sessions[session_id] = {
            "url": master_url,
            "created": now,
            "last_access": now,
            "allowed_hosts": {"stream.example"},
            "header_sets": [("https://atlantic.bz/", "https://atlantic.bz")],
            "host_header_index": {},
            "variant_filter": {(selected_url, "stereo")},
            "variant_quality_filter": {("872p", "stereo")},
            "selected_quality": "872p",
            "selected_audio_group": "stereo",
        }
        self.addCleanup(server.hls_sessions.pop, session_id, None)

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, *, headers):
                return server.httpx.Response(
                    200,
                    content=master.encode(),
                    headers={"Content-Type": "application/vnd.apple.mpegurl"},
                )

        resource = server._encode_hls_resource(master_url)
        with mock.patch.object(server.httpx, "AsyncClient", FakeAsyncClient):
            response = self.client.get(f"/hls/{session_id}/{resource}")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text.count("#EXT-X-STREAM-INF:"), 1)
        self.assertIn('AUDIO="stereo"', response.text)
        self.assertNotIn('AUDIO="surround"', response.text)
        self.assertNotIn("1744.m3u8", response.text)
        self.assertNotIn("872-surround.m3u8", response.text)
        self.assertNotIn("sig=refreshed", response.text)

    def test_run_download_forwards_selected_quality_and_audio_group(self):
        captured = {}

        def fake_downloader(**kwargs):
            captured.update(kwargs)
            return "ok"

        with mock.patch.object(server, "_load_downloader", return_value=fake_downloader):
            result = server._run_download(
                "603",
                "movie",
                None,
                None,
                stream_only=False,
                provider="atlantic",
                quality="872p",
                audio_group="stereo",
            )

        self.assertEqual(result, "ok")
        self.assertEqual(captured["quality"], "872p")
        self.assertEqual(captured["audio_group"], "stereo")

    def test_provider_availability_lists_each_distinct_quality(self):
        variants = [
            {
                "url": "https://cdn.example/v1744.m3u8?sig=high",
                "quality": "1744p",
                "height": 1744,
                "audio_group": "stereo",
            },
            {
                "url": "https://cdn.example/v1744.m3u8?sig=surround",
                "quality": "1744p",
                "height": 1744,
                "audio_group": "surround",
            },
            {
                "url": "https://cdn.example/v872.m3u8?sig=low",
                "quality": "872p",
                "height": 872,
                "audio_group": "stereo",
            },
        ]
        atlantic = StubProvider("atlantic", "Atlantic", 10, variants=variants)
        content = ResolvedContent(
            tmdb_id="603", imdb_id="tt0133093", title="The Matrix", media_type="movie"
        )
        with (
            mock.patch.object(server, "build_providers", return_value=[atlantic]),
            mock.patch.object(server, "resolve_content", return_value=content),
        ):
            response = self.client.get(
                "/api/providers/atlantic/availability",
                params={"tmdb_id": "603", "type": "movie"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [stream["name"] for stream in response.json()["streams"]],
            ["Atlantic 1744p", "Atlantic 872p"],
        )
        self.assertEqual(atlantic.calls, 1)

    def test_provider_availability_probes_only_requested_provider(self):
        atlantic = StubProvider("atlantic", "Atlantic", 10)
        backup = StubProvider("backup", "Backup", 20, available=False)
        content = ResolvedContent(
            tmdb_id="603", imdb_id="tt0133093", title="The Matrix", media_type="movie"
        )
        with mock.patch.object(server, "build_providers", return_value=[atlantic, backup]), \
                mock.patch.object(server, "resolve_content", return_value=content):
            r = self.client.get(
                "/api/providers/atlantic/availability", params={"tmdb_id": "603", "type": "movie"}
            )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["provider"], "atlantic")
        self.assertTrue(body["available"])
        self.assertEqual([s["name"] for s in body["streams"]], ["Atlantic 1080p"])
        self.assertIn("/play/hls/atlantic/", body["streams"][0]["url"])
        self.assertEqual(atlantic.calls, 1)
        self.assertEqual(backup.calls, 0)  # only the requested provider is probed

    def test_provider_availability_unavailable_unknown_and_bad_requests(self):
        content = ResolvedContent(
            tmdb_id="603", imdb_id="tt0133093", title="The Matrix", media_type="movie"
        )
        with mock.patch.object(
            server,
            "build_providers",
            return_value=[StubProvider("atlantic", "Atlantic", 10, available=False)],
        ), mock.patch.object(server, "resolve_content", return_value=content):
            r = self.client.get(
                "/api/providers/atlantic/availability", params={"tmdb_id": "603", "type": "movie"}
            )
            self.assertEqual(r.status_code, 200)
            self.assertFalse(r.json()["available"])
            self.assertEqual(r.json()["streams"], [])

        # Disabled provider (not built from config) is unavailable, not an error.
        with mock.patch.object(server, "build_providers", return_value=[]), \
                mock.patch.object(server, "resolve_content", return_value=content):
            r = self.client.get(
                "/api/providers/atlantic/availability", params={"tmdb_id": "603", "type": "movie"}
            )
            self.assertEqual(r.status_code, 200)
            self.assertFalse(r.json()["available"])
        self.assertEqual(
            self.client.get(
                "/api/providers/nope/availability", params={"tmdb_id": "603", "type": "movie"}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get("/api/providers/atlantic/availability", params={"type": "movie"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                "/api/providers/atlantic/availability",
                params={"tmdb_id": "603", "type": "tv"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                "/api/providers/atlantic/availability",
                params={"tmdb_id": "603", "type": "movie", "mode": "bogus"},
            ).status_code,
            400,
        )

    def test_provider_availability_download_mode_and_series(self):
        content = ResolvedContent(
            tmdb_id="1399", imdb_id="tt0944947", title="Breaking Bad",
            media_type="series", season=1, episode=2,
        )
        with mock.patch.object(
            server, "build_providers", return_value=[StubProvider("atlantic", "Atlantic", 10)]
        ), mock.patch.object(server, "resolve_content", return_value=content) as resolve:
            r = self.client.get(
                "/api/providers/atlantic/availability",
                params={"tmdb_id": "1399", "type": "tv", "season": 1, "episode": 2, "mode": "download"},
            )
        self.assertEqual(r.status_code, 200)
        self.assertIn("/play/download/atlantic/", r.json()["streams"][0]["url"])
        resolve.assert_called_once_with("1399", "series", 1, 2)

    def test_plugin_manifest_lists_one_entry_per_enabled_provider(self):
        r = self.client.get("/plugin/manifest.json")
        self.assertEqual(r.status_code, 200)
        scrapers = r.json()["scrapers"]
        self.assertEqual(
            [(s["id"], s["filename"]) for s in scrapers],
            [
                ("oxarus-atlantic", "providers/atlantic.js"),
                ("oxarus-nontongo", "providers/nontongo.js"),
            ],
        )
        for scraper in scrapers:
            self.assertEqual(scraper["supportedTypes"], ["movie", "tv"])
            self.assertTrue(scraper["enabled"])

    def test_plugin_uses_configured_name_for_disabled_provider(self):
        providers = [
            {"id": "atlantic", "name": "Configured Atlantic", "enabled": False}
        ]
        with mock.patch.dict(server.cfg, {"providers": providers}):
            response = self.client.get("/providers/atlantic.js")
        self.assertEqual(response.status_code, 200)
        self.assertIn('"Configured Atlantic"', response.text)

    def test_provider_plugin_js_per_provider(self):
        for provider_id in ("atlantic", "nontongo"):
            r = self.client.get(f"/providers/{provider_id}.js")
            self.assertEqual(r.status_code, 200, provider_id)
            self.assertTrue(r.headers["content-type"].startswith("application/javascript"))
            code = r.text
            for marker in ("__BASE_URL__", "__API_KEY__", "__PROVIDER_ID__", "__PROVIDER_NAME__", "__AVAILABILITY_ENDPOINT__"):
                self.assertNotIn(marker, code)
            self.assertIn(f'"{provider_id}"', code)
            self.assertIn(f"/api/providers/{provider_id}/availability", code)
            self.assertIn("function getStreams(", code)
            self.assertIn("module.exports = { getStreams: getStreams };", code)
            # Hermes runtime constraints: Promise chains only, no relative imports.
            self.assertNotIn("async", code)
            self.assertNotIn("await", code)
            self.assertNotIn("require(", code)
            self.assertNotIn("import ", code)
        self.assertEqual(self.client.get("/providers/nope.js").status_code, 404)
        # Legacy localserver plugin is still served for existing installs.
        self.assertEqual(self.client.get("/providers/localserver.js").status_code, 200)

    def test_plugin_provider_js_alias_under_manifest_dir(self):
        # Nuvio resolves the manifest's relative filename against the
        # manifest URL, so /plugin/manifest.json -> /plugin/providers/{id}.js.
        for provider_id in ("atlantic", "nontongo"):
            alias = self.client.get(f"/plugin/providers/{provider_id}.js")
            self.assertEqual(alias.status_code, 200, provider_id)
            self.assertEqual(alias.text, self.client.get(f"/providers/{provider_id}.js").text)
        self.assertEqual(self.client.get("/plugin/providers/nope.js").status_code, 404)

    def test_plugin_routes_with_api_key_in_path(self):
        key = "secret-key"
        with mock.patch.dict(server.cfg, {"api_key": key}):
            manifest = self.client.get(f"/plugin/{key}/manifest.json")
            self.assertEqual(manifest.status_code, 200)
            self.assertTrue(
                manifest.headers["content-type"].startswith("application/json")
            )
            self.assertEqual(
                manifest.json(), self.client.get("/plugin/manifest.json").json()
            )
            self.assertEqual(
                self.client.get("/plugin/wrong/manifest.json").status_code, 401
            )

            for provider_id in ("atlantic", "nontongo"):
                js = self.client.get(f"/plugin/{key}/providers/{provider_id}.js")
                self.assertEqual(js.status_code, 200, provider_id)
                self.assertTrue(
                    js.headers["content-type"].startswith("application/javascript")
                )
                self.assertIn("function getStreams(", js.text)
                self.assertIn(f'"{key}"', js.text)
                self.assertEqual(
                    js.text, self.client.get(f"/providers/{provider_id}.js").text
                )
            self.assertEqual(
                self.client.get(f"/plugin/{key}/providers/nope.js").status_code, 404
            )
            self.assertEqual(
                self.client.get("/plugin/wrong/providers/atlantic.js").status_code, 401
            )

        # Non-ASCII key should return 401 rather than 500 when a key is configured.
        with mock.patch.dict(server.cfg, {"api_key": key}):
            self.assertEqual(
                self.client.get("/plugin/cl%C3%A9/manifest.json").status_code, 401
            )

        # When OXARUS_API_KEY is unset, path-key routes remain accessible.
        with mock.patch.dict(server.cfg, {"api_key": ""}):
            self.assertEqual(
                self.client.get(f"/plugin/{key}/manifest.json").status_code, 200
            )
            self.assertEqual(
                self.client.get(f"/plugin/{key}/providers/atlantic.js").status_code,
                200,
            )

    def test_plugin_and_provider_routes_allow_head(self):
        key = "secret-key"
        with mock.patch.dict(server.cfg, {"api_key": key}):
            json_routes = (
                "/manifest.json",
                "/plugin/manifest.json",
                f"/plugin/{key}/manifest.json",
            )
            for route in json_routes:
                response = self.client.head(route)
                self.assertEqual(response.status_code, 200, route)
                self.assertTrue(
                    response.headers["content-type"].startswith("application/json"),
                    route,
                )
                self.assertEqual(response.content, b"", route)

            js_routes = (
                "/providers/localserver.js",
                "/providers/atlantic.js",
                "/plugin/providers/atlantic.js",
                f"/plugin/{key}/providers/atlantic.js",
            )
            for route in js_routes:
                response = self.client.head(route)
                self.assertEqual(response.status_code, 200, route)
                self.assertTrue(
                    response.headers["content-type"].startswith(
                        "application/javascript"
                    ),
                    route,
                )
                self.assertEqual(response.content, b"", route)

            self.assertEqual(
                self.client.head("/plugin/wrong/manifest.json").status_code, 401
            )
            self.assertEqual(
                self.client.head("/plugin/wrong/providers/atlantic.js").status_code,
                401,
            )
            self.assertEqual(
                self.client.head(f"/plugin/{key}/providers/nope.js").status_code, 404
            )

    def test_series_id(self):
        self._stubbed()
        with mock.patch.object(
            server,
            "resolve_content",
            return_value=ResolvedContent(
                tmdb_id="1399",
                imdb_id="tt0944947",
                title="Breaking Bad",
                media_type="series",
                season=1,
                episode=2,
            ),
        ) as resolve:
            r = self.client.get("/stream/series/tt0944947:1:2.json")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["streams"])
        resolve.assert_called_once_with("tt0944947", "series", 1, 2)


if __name__ == "__main__":
    unittest.main()
