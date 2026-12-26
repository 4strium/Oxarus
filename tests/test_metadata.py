import asyncio
import logging
import sys
import unittest
from pathlib import Path
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import metadata


class FakeAsyncClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, *, params, headers):
        self.calls.append((url, params, headers))
        return self.response


class MetadataTests(unittest.TestCase):
    def tearDown(self):
        metadata._tmdb_cache.clear()

    def test_request_logs_status_without_logging_api_key(self):
        response = httpx.Response(
            200,
            json={
                "id": 603,
                "title": "The Matrix",
                "release_date": "1999-03-31",
                "imdb_id": "tt0133093",
            },
        )
        client = FakeAsyncClient(response)

        with (
            mock.patch.object(metadata.httpx, "AsyncClient", return_value=client),
            self.assertLogs("metadata", level=logging.INFO) as captured,
        ):
            result = asyncio.run(
                metadata.tmdb_lookup("603", "movie", "private-api-key", "en-US")
            )

        self.assertEqual(result["title"], "The Matrix (1999)")
        self.assertEqual(client.calls[0][1]["api_key"], "private-api-key")
        self.assertTrue(any("status=200" in line for line in captured.output))
        self.assertNotIn("private-api-key", "\n".join(captured.output))

    def test_network_failure_logs_only_the_error_type(self):
        class FailedClient(FakeAsyncClient):
            async def get(self, url, *, params, headers):
                raise httpx.ConnectError("https://tmdb.example/?api_key=private")

        client = FailedClient(None)
        with (
            mock.patch.object(metadata.httpx, "AsyncClient", return_value=client),
            self.assertLogs("metadata", level=logging.WARNING) as captured,
            self.assertRaisesRegex(Exception, "TMDB is unreachable"),
        ):
            asyncio.run(
                metadata.tmdb_lookup("603", "movie", "private-api-key", "en-US")
            )

        diagnostic = "\n".join(captured.output)
        self.assertIn("ConnectError", diagnostic)
        self.assertNotIn("private", diagnostic)


if __name__ == "__main__":
    unittest.main()
