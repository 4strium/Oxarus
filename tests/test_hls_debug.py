import logging
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("TMDB_API_KEY", "test-key")

import server


def _jpeg_prefix_with_embedded_eoi_marker():
    metadata = b"metadata-\xff\xd9-still-metadata"
    app_segment = b"\xff\xe1" + (len(metadata) + 2).to_bytes(2, "big") + metadata
    frame_segment = b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
    scan_segment = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
    return b"\xff\xd8" + app_segment + frame_segment + scan_segment + b"\x11\xff\x00\x22\xff\xd9"


def _mpeg_ts_packets(count=4):
    return b"".join(
        bytes((0x47, 0x40, 0x00, 0x10 | (index & 0x0F))) + bytes(184)
        for index in range(count)
    )


class HlsDebugTests(unittest.TestCase):
    def test_payload_classification_covers_playlists_errors_and_media(self):
        transport_stream = b"\x47" + bytes(187) + b"\x47" + bytes(187)
        cases = (
            (b"#EXTM3U\n#EXTINF:6,\nsegment.ts", "hls-playlist"),
            (b" <!DOCTYPE html><html></html>", "html"),
            (b'{"error":"unavailable"}', "json"),
            (b"\x00\x00\x00\x18ftypisom", "fragmented-mp4"),
            (transport_stream, "mpeg-ts"),
            (b"", "empty"),
            (b"unrecognized", "other"),
        )
        for content, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(server._hls_payload_kind(content), expected)

    def test_jpeg_prefixed_mpeg_ts_extraction_requires_clean_packet_alignment(self):
        jpeg_prefix = _jpeg_prefix_with_embedded_eoi_marker()
        transport_stream = _mpeg_ts_packets()
        wrapped = jpeg_prefix + transport_stream

        self.assertEqual(
            server._extract_jpeg_prefixed_mpeg_ts(wrapped), transport_stream
        )
        self.assertEqual(server._hls_payload_kind(wrapped), "jpeg-prefixed-mpeg-ts")
        self.assertIsNone(server._extract_jpeg_prefixed_mpeg_ts(jpeg_prefix))
        self.assertIsNone(
            server._extract_jpeg_prefixed_mpeg_ts(jpeg_prefix + transport_stream[:-1])
        )

    def test_safe_upstream_label_omits_signed_query(self):
        self.assertEqual(
            server._safe_upstream_label(
                "https://cdn.example/master.m3u8?sig=must-not-appear"
            ),
            "cdn.example/playlist",
        )
        self.assertEqual(
            server._safe_upstream_label(
                "https://cdn.example/mp4-proxy?payload=private&headers=secret"
            ),
            "cdn.example/mp4-proxy",
        )
        error = server._safe_error_message(
            RuntimeError("request failed https://cdn.example/path/token?sig=private")
        )
        self.assertIn("cdn.example/resource", error)
        self.assertNotIn("token", error)
        self.assertNotIn("sig=", error)

    def test_access_log_filter_redacts_hls_resource_and_play_token(self):
        access_filter = server.SensitiveAccessLogFilter()
        for path, expected_route, secrets in (
            (
                "/hls/session-id/aHR0cHM6Ly9jZG4uZXhhbXBsZS9tYXN0ZXI?sig=private",
                "/hls/session-id/<resource>",
                ("aHR0cHM6Ly9jZG4uZXhhbXBsZS9tYXN0ZXI", "sig=private"),
            ),
            (
                "/play/hls/atlantic/opaque-play-token?key=private-key",
                "/play/hls/atlantic/<token>",
                ("opaque-play-token", "key=private-key"),
            ),
        ):
            record = logging.LogRecord(
                "uvicorn.access",
                logging.INFO,
                "server.py",
                1,
                '%s - "%s %s HTTP/%s" %d',
                ("127.0.0.1:1234", "GET", path, "1.1", 200),
                None,
            )
            self.assertTrue(access_filter.filter(record))
            rendered = record.getMessage()
            self.assertIn(expected_route, rendered)
            for secret in secrets:
                self.assertNotIn(secret, rendered)

    def test_proxy_decodes_verified_jpeg_prefixed_mp4_proxy_response(self):
        session_id = "jpeg-ts-wrapper-test"
        upstream_url = "https://cdn.example/mp4-proxy?payload=opaque-signature"
        jpeg_prefix = _jpeg_prefix_with_embedded_eoi_marker()
        transport_stream = _mpeg_ts_packets()
        wrapped = jpeg_prefix + transport_stream
        now = server.time.time()
        server.hls_sessions[session_id] = {
            "url": upstream_url,
            "created": now,
            "last_access": now,
            "allowed_hosts": {"cdn.example"},
            "header_sets": [("https://atlantic.bz/", "https://atlantic.bz")],
            "host_header_index": {},
        }
        self.addCleanup(server.hls_sessions.pop, session_id, None)
        old_debug = server.cfg.get("hls_debug", False)
        server.cfg["hls_debug"] = True
        self.addCleanup(server.cfg.__setitem__, "hls_debug", old_debug)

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
                    content=wrapped,
                    headers={
                        "Content-Type": "image/jpeg",
                        "Accept-Ranges": "bytes",
                        "ETag": "wrapped-resource-etag",
                    },
                )

        api_headers = {"x-api-key": server.cfg["api_key"]} if server.cfg["api_key"] else {}
        resource = server._encode_hls_resource(upstream_url)
        with (
            mock.patch.object(server.httpx, "AsyncClient", FakeAsyncClient),
            self.assertLogs("nuvio-local", level="INFO") as captured,
            TestClient(server.app) as client,
        ):
            response = client.get(
                f"/hls/{session_id}/{resource}",
                headers={**api_headers, "Range": "bytes=0-"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, transport_stream)
        self.assertEqual(response.headers["content-type"], "video/mp2t")
        self.assertNotIn("accept-ranges", response.headers)
        self.assertNotIn("etag", response.headers)
        diagnostic = "\n".join(captured.output)
        self.assertIn("payload=jpeg-prefixed-mpeg-ts", diagnostic)
        self.assertIn(f"wrapper_bytes={len(jpeg_prefix)}", diagnostic)
        self.assertIn(f"media_bytes={len(transport_stream)}", diagnostic)
        self.assertNotIn("opaque-signature", diagnostic)

    def test_proxy_logs_sanitized_upstream_diagnostics_when_enabled(self):
        session_id = "hls-debug-test"
        upstream_url = "https://cdn.example/segment.ts?sig=secret-signature"
        now = server.time.time()
        server.hls_sessions[session_id] = {
            "url": upstream_url,
            "created": now,
            "last_access": now,
            "allowed_hosts": {"cdn.example"},
            "header_sets": [("https://atlantic.bz/", "https://atlantic.bz")],
            "host_header_index": {},
        }
        self.addCleanup(server.hls_sessions.pop, session_id, None)
        old_debug = server.cfg.get("hls_debug", False)
        server.cfg["hls_debug"] = True
        self.addCleanup(server.cfg.__setitem__, "hls_debug", old_debug)
        transport_stream = b"\x47" + bytes(187)

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, *, headers):
                self.url = url
                self.headers = headers
                return server.httpx.Response(
                    206,
                    content=transport_stream,
                    headers={
                        "Content-Type": "video/mp2t",
                        "Content-Range": "bytes 0-187/188",
                    },
                )

        api_headers = {"x-api-key": server.cfg["api_key"]} if server.cfg["api_key"] else {}
        resource = server._encode_hls_resource(upstream_url)
        with (
            mock.patch.object(server.httpx, "AsyncClient", FakeAsyncClient),
            self.assertLogs("nuvio-local", level="INFO") as captured,
            TestClient(server.app) as client,
        ):
            proxied = client.get(
                f"/hls/{session_id}/{resource}",
                headers={
                    **api_headers,
                    "Origin": "https://player.example:9443",
                    "Range": "bytes=0-187",
                },
            )

        self.assertEqual(proxied.status_code, 206)
        self.assertEqual(proxied.content, transport_stream)
        self.assertTrue(any("payload=mpeg-ts" in line for line in captured.output))
        diagnostic = "\n".join(captured.output)
        self.assertIn("cdn.example/resource", diagnostic)
        self.assertIn("status=206", diagnostic)
        self.assertIn("type=video/mp2t", diagnostic)
        self.assertIn("bytes=188", diagnostic)
        self.assertIn("origin=https://player.example", diagnostic)
        self.assertIn("range=bytes=0-187", diagnostic)
        self.assertNotIn("secret-signature", diagnostic)
        self.assertNotIn("segment.ts", diagnostic)


if __name__ == "__main__":
    unittest.main()
