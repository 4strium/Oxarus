import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import downloader
import server


class FakeResponse:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text
        self.is_success = 200 <= status_code < 300


class FakeAsyncClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []
        self.request_headers = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, *, headers, follow_redirects):
        self.calls.append(url)
        self.request_headers.append(headers)
        response = self.responses.get(url)
        if isinstance(response, list):
            response = response.pop(0) if len(response) > 1 else response[0]
        if response is None:
            return FakeResponse(404, "")
        return response


class HlsFallbackTests(unittest.TestCase):
    def test_master_variants_retain_resolution_and_audio_track_metadata(self):
        master = "https://stream.example/master.m3u8?sig=master"
        video = "https://stream.example/video_1744p.m3u8?sig=video"
        audio = "https://stream.example/audio-en.m3u8?sig=audio"
        master_text = (
            "#EXTM3U\n"
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="stereo",NAME="English Stereo",LANGUAGE="en",DEFAULT=YES,AUTOSELECT=YES,CHANNELS="2",URI="{audio}"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=12500000,CODECS="hvc1.2.4.L153,ec-3",RESOLUTION=3838x1744,AUDIO="stereo"\n'
            f"{video}\n"
        )
        media_text = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nsegment.ts\n"
        client = FakeAsyncClient({video: FakeResponse(200, media_text)})

        selected = asyncio.run(
            downloader._validate_hls_candidate(
                client, {"url": master, "content": master_text}, "atlantic"
            )
        )

        self.assertIsNotNone(selected)
        variant = selected["variants"][0]
        self.assertEqual(variant["height"], 1744)
        self.assertEqual(variant["resolution"], "3838x1744")
        self.assertEqual(variant["width"], 3838)
        self.assertEqual(variant["pixel_height"], 1744)
        self.assertEqual(variant["bandwidth"], 12_500_000)
        self.assertEqual(variant["codecs"], "hvc1.2.4.L153,ec-3")
        self.assertEqual(variant["audio_group"], "stereo")
        self.assertEqual(variant["audio_url"], audio)
        self.assertEqual(variant["audio_name"], "English Stereo")
        self.assertEqual(variant["audio_channels"], "2")
        self.assertEqual(variant["audio_language"], "en")
        self.assertEqual(variant["audio_default"], "YES")
        self.assertEqual(variant["audio_autoselect"], "YES")

    def test_probe_hls_reuses_captured_variants_and_requested_selection(self):
        master = "https://stream.example/master.m3u8?sig=master"
        captured_variants = [
            "malformed variant",
            None,
            {
                "url": "https://cdn.example/high.m3u8?sig=high",
                "quality": "1744p",
                "height": 1744,
                "bandwidth": 12_500_000,
                "codecs": "hvc1.2.4.L153,ec-3",
                "audio_group": "stereo",
                "duration": 105,
            },
            {
                "url": "https://cdn.example/low.m3u8?sig=low",
                "quality": "872p",
                "height": 872,
                "bandwidth": 3_500_000,
                "codecs": "avc1.64001f,mp4a.40.2",
                "audio_group": "stereo",
                "duration": 101,
            },
            {
                "url": "https://cdn.example/low-surround.m3u8?sig=surround",
                "quality": "872p",
                "height": 872,
                "bandwidth": 3_500_000,
                "codecs": "avc1.64001f,mp4a.40.2",
                "audio_group": "surround",
                "duration": 101,
            },
        ]

        with mock.patch.object(
            server.httpx, "AsyncClient", side_effect=AssertionError("unexpected refetch")
        ) as async_client:
            info = asyncio.run(
                server._probe_hls(
                    master,
                    provider="atlantic",
                    captured_variants=captured_variants,
                    selected_quality="872p",
                    selected_audio_group="stereo",
                )
            )

        async_client.assert_not_called()
        self.assertEqual(info["quality"], "872p")
        self.assertEqual(info["qualities"], ["1744p", "872p"])
        self.assertEqual(info["video_codec"], "H.264")
        self.assertEqual(info["audio"], ["AAC"])
        self.assertEqual(info["bitrate"], "3.5 Mb/s")
        self.assertEqual(info["duration"], 101)

    def test_uses_alternate_master_when_primary_variants_return_502(self):
        primary = "https://stream.example/helios/master.m3u8?sig=primary"
        primary_1080 = "https://cdn.example/primary-1080.m3u8?sig=one"
        primary_720 = "https://cdn.example/primary-720.m3u8?sig=two"
        backup = "https://stream.example/nesterov/master.m3u8?sig=backup"
        backup_1080 = "https://stream.example/nesterov/media.m3u8?p=2&sig=three"
        backup_720 = "https://stream.example/nesterov/media.m3u8?p=1&sig=four"
        primary_text = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\n"
            f"{primary_1080}\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720\n"
            f"{primary_720}\n"
        )
        backup_text = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=5000000,CODECS=\"avc1.640028,mp4a.40.2\",RESOLUTION=1920x1080\n"
            f"{backup_1080}\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2500000,CODECS=\"avc1.64001f,mp4a.40.2\",RESOLUTION=1280x720\n"
            f"{backup_720}\n"
        )
        media_text = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nsegment.ts\n"
        client = FakeAsyncClient(
            {
                primary_1080: FakeResponse(502, ""),
                primary_720: FakeResponse(502, ""),
                backup_1080: FakeResponse(200, media_text),
                backup_720: FakeResponse(200, media_text),
            }
        )
        candidates = [
            {"url": primary, "content": primary_text},
            {"url": backup, "content": backup_text},
        ]

        with mock.patch.object(downloader.httpx, "AsyncClient", return_value=client):
            selected = asyncio.run(
                downloader._select_playable_hls_candidate(candidates, "atlantic")
            )

        self.assertEqual(selected["playlist_url"], backup)
        self.assertEqual(selected["quality"], "1080p")
        self.assertIn(primary_1080, client.calls)
        self.assertIn(backup_1080, client.calls)

    def test_locks_to_best_working_variant_if_master_has_failed_variants(self):
        master = "https://stream.example/nesterov/master.m3u8?sig=master"
        variant_1080 = "https://stream.example/nesterov/media.m3u8?p=2&sig=1080"
        variant_720 = "https://stream.example/nesterov/media.m3u8?p=1&sig=720"
        master_text = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\n"
            f"{variant_1080}\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720\n"
            f"{variant_720}\n"
        )
        media_text = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nsegment.ts\n"
        client = FakeAsyncClient(
            {
                variant_1080: FakeResponse(502, ""),
                variant_720: FakeResponse(200, media_text),
            }
        )

        with mock.patch.object(downloader.httpx, "AsyncClient", return_value=client):
            selected = asyncio.run(
                downloader._select_playable_hls_candidate(
                    [{"url": master, "content": master_text}], "atlantic"
                )
            )

        self.assertEqual(selected["playlist_url"], master)
        self.assertEqual(selected["quality"], "720p")
        self.assertEqual(selected["content"], master_text)
        self.assertEqual([variant["url"] for variant in selected["variants"]], [variant_720])

    def test_fails_when_no_candidate_has_a_valid_media_playlist(self):
        master = "https://stream.example/helios/master.m3u8?sig=master"
        variant = "https://cdn.example/variant.m3u8?sig=variant"
        master_text = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\n"
            f"{variant}\n"
        )
        client = FakeAsyncClient({variant: FakeResponse(502, "")})

        with (
            mock.patch.object(downloader.httpx, "AsyncClient", return_value=client),
            self.assertRaisesRegex(RuntimeError, "none had a reachable media rendition"),
        ):
            asyncio.run(
                downloader._select_playable_hls_candidate(
                    [{"url": master, "content": master_text}], "atlantic"
                )
            )

    def test_retries_transient_502_once_then_accepts_valid_playlist(self):
        url = "https://stream.example/media.m3u8?sig=temporary"
        media_text = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nsegment.ts\n"
        client = FakeAsyncClient(
            {url: [FakeResponse(502, ""), FakeResponse(200, media_text)]}
        )

        response = asyncio.run(
            downloader._fetch_hls_playlist(client, url, [(None, None)])
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.calls, [url, url])

    def test_rotates_request_headers_after_403(self):
        url = "https://stream.example/media.m3u8?sig=header-check"
        media_text = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nsegment.ts\n"
        client = FakeAsyncClient(
            {url: [FakeResponse(403, ""), FakeResponse(200, media_text)]}
        )

        response = asyncio.run(
            downloader._fetch_hls_playlist(
                client,
                url,
                [("https://atlantic.bz/", "https://atlantic.bz"), (None, None)],
            )
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.request_headers[0]["Origin"], "https://atlantic.bz")
        self.assertNotIn("Origin", client.request_headers[1])

    def test_rejects_unsafe_candidate_urls(self):
        self.assertFalse(downloader.is_safe_hls_url("http://stream.example/master.m3u8"))
        self.assertFalse(downloader.is_safe_hls_url("https://localhost/master.m3u8"))
        self.assertFalse(downloader.is_safe_hls_url("https://127.0.0.1/master.m3u8"))
        self.assertTrue(downloader.is_safe_hls_url("https://stream.example/master.m3u8"))

    def test_legacy_probe_selects_working_variant_instead_of_marking_bad_master_ready(self):
        master = "https://stream.example/nesterov/master.m3u8?sig=master"
        variant_1080 = "https://stream.example/nesterov/media.m3u8?p=2&sig=1080"
        variant_720 = "https://stream.example/nesterov/media.m3u8?p=1&sig=720"
        master_text = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=5000000,CODECS=\"avc1.640028,mp4a.40.2\",RESOLUTION=1920x1080\n"
            f"{variant_1080}\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2500000,CODECS=\"avc1.64001f,mp4a.40.2\",RESOLUTION=1280x720\n"
            f"{variant_720}\n"
        )
        media_text = "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6.0,\nsegment.ts\n"
        client = FakeAsyncClient(
            {
                master: FakeResponse(200, master_text),
                variant_1080: FakeResponse(502, ""),
                variant_720: FakeResponse(200, media_text),
            }
        )

        with mock.patch.object(server.httpx, "AsyncClient", return_value=client):
            info = asyncio.run(server._probe_hls(master, provider="atlantic"))

        self.assertEqual(info["_source_url"], master)
        self.assertEqual(info["quality"], "720p")
        self.assertEqual(info["qualities"], ["720p"])
        self.assertEqual([variant["url"] for variant in info["variants"]], [variant_720])
        self.assertEqual(info["duration"], 6)

    def test_download_uses_only_the_selected_quality_and_audio_group(self):
        master = "https://stream.example/master.m3u8?sig=master"
        low_stereo = "https://stream.example/video_872p.m3u8?sig=low"
        high_stereo = "https://stream.example/video_1744p.m3u8?sig=high"
        audio_stereo = "https://stream.example/audio-stereo.m3u8?sig=audio"
        master_text = (
            "#EXTM3U\n"
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="stereo",URI="{audio_stereo}"\n'
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="surround",URI="https://stream.example/audio-surround.m3u8"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=5,RESOLUTION=3838x1744,AUDIO="stereo"\n'
            f"{high_stereo}\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=3,RESOLUTION=1918x872,AUDIO="stereo"\n'
            f"{low_stereo}\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=3,RESOLUTION=1918x872,AUDIO="surround"\n'
            "https://stream.example/video_872p-surround.m3u8\n"
        )
        attempts = []

        async def fake_ffmpeg(url, audio_url, output_path, request_headers):
            attempts.append((url, audio_url))

        with mock.patch.object(downloader, "_run_ffmpeg", side_effect=fake_ffmpeg):
            quality = asyncio.run(
                downloader._download_from_stream(
                    master,
                    Path("selected-quality.mp4"),
                    provider="atlantic",
                    master_content=master_text,
                    requested_quality="872p",
                    requested_audio_group="stereo",
                )
            )

        self.assertEqual(quality, "872p")
        self.assertEqual(attempts, [(low_stereo, audio_stereo)])

    def test_download_does_not_fall_back_when_selected_quality_is_missing(self):
        master = "https://stream.example/master.m3u8?sig=master"
        master_text = (
            "#EXTM3U\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=3,RESOLUTION=1918x872\n'
            "https://stream.example/video_872p.m3u8\n"
        )
        with (
            mock.patch.object(downloader, "_run_ffmpeg") as run_ffmpeg,
            self.assertRaisesRegex(RuntimeError, "Selected quality 1744p is not available"),
        ):
            asyncio.run(
                downloader._download_from_stream(
                    master,
                    Path("selected-quality.mp4"),
                    provider="atlantic",
                    master_content=master_text,
                    requested_quality="1744p",
                )
            )
        run_ffmpeg.assert_not_called()

    def test_legacy_probe_rejects_master_when_all_variants_fail(self):
        master = "https://stream.example/helios/master.m3u8?sig=master"
        variant = "https://cdn.example/variant.m3u8?sig=variant"
        master_text = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\n"
            f"{variant}\n"
        )
        client = FakeAsyncClient(
            {
                master: FakeResponse(200, master_text),
                variant: FakeResponse(502, ""),
            }
        )

        with (
            mock.patch.object(server.httpx, "AsyncClient", return_value=client),
            self.assertRaisesRegex(RuntimeError, "no reachable media variants"),
        ):
            asyncio.run(server._probe_hls(master, provider="atlantic"))


if __name__ == "__main__":
    unittest.main()
