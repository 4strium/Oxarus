import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import configuration


class ConfigurationTests(unittest.TestCase):
    def _load_with_config(self, data: dict, env: dict[str, str]) -> dict:
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"
            config_path.write_text(json.dumps(data), encoding="utf-8")
            with (
                mock.patch.object(configuration, "CONFIG_PATH", config_path),
                mock.patch.dict(os.environ, env, clear=True),
            ):
                return configuration.load_config()

    def test_defaults_exclude_environment_only_secrets(self):
        self.assertNotIn("api_key", configuration.DEFAULTS)
        self.assertNotIn("tmdb_api_key", configuration.DEFAULTS)

    def test_config_file_secrets_are_ignored_when_env_unset(self):
        cfg = self._load_with_config(
            {"api_key": "from-file", "tmdb_api_key": "tmdb-from-file"},
            {},
        )
        self.assertEqual(cfg["api_key"], "")
        self.assertEqual(cfg["tmdb_api_key"], "")

    def test_env_vars_populate_and_strip_secrets(self):
        cfg = self._load_with_config(
            {"api_key": "from-file", "tmdb_api_key": "tmdb-from-file"},
            {
                "OXARUS_API_KEY": "  server-secret  ",
                "TMDB_API_KEY": "  tmdb-secret  ",
            },
        )
        self.assertEqual(cfg["api_key"], "server-secret")
        self.assertEqual(cfg["tmdb_api_key"], "tmdb-secret")

    def test_blank_env_var_does_not_fall_back_to_config_file(self):
        cfg = self._load_with_config(
            {"api_key": "from-file", "tmdb_api_key": "tmdb-from-file"},
            {"OXARUS_API_KEY": "   ", "TMDB_API_KEY": "   "},
        )
        self.assertEqual(cfg["api_key"], "")
        self.assertEqual(cfg["tmdb_api_key"], "")


if __name__ == "__main__":
    unittest.main()
