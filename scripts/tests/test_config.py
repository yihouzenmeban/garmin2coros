import os
import unittest
from unittest.mock import patch

from scripts import config
from scripts.garmin.cn import token_generator


class RuntimeConfigTest(unittest.TestCase):
    def test_runtime_requires_account_worker_and_stable_id(self):
        for env in ({"GARMIN_EMAIL": "synthetic@example.invalid"},
                    {"SYNC_ACCOUNT_WORKER": "1"}):
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    config.load_config_values()

    def test_explicit_worker_values_are_not_merged_with_other_credentials(self):
        with patch.dict(os.environ, {"GARMIN_PASSWORD": "other-password"}, clear=True):
            values = config.load_config_values({"GARMIN_EMAIL": "synthetic@example.invalid"})
        self.assertTrue(values == {"GARMIN_EMAIL": "synthetic@example.invalid"},
                        "Other configuration values were unexpectedly merged")

    def test_runtime_options_apply_without_exporting_account_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            config.apply_runtime_env({"HTTPS_PROXY": "http://proxy.invalid",
                                      "GARMIN_BROWSER_HEADLESS": "1",
                                      "GARMIN_EMAIL": "synthetic@example.invalid"})
            self.assertEqual(os.environ["HTTPS_PROXY"], "http://proxy.invalid")
            self.assertNotIn("GARMIN_EMAIL", os.environ)

    def test_partial_browser_env_preserves_process_runtime_flags(self):
        with patch.dict(os.environ, {"GARMIN_BROWSER_HEADLESS": "1",
                                     "GARMIN_BROWSER_CI_MODE": "1"}, clear=True):
            config.apply_runtime_env({"GARMIN_EMAIL": "synthetic@example.invalid"})
            self.assertEqual(os.environ["GARMIN_BROWSER_HEADLESS"], "1")
            self.assertEqual(os.environ["GARMIN_BROWSER_CI_MODE"], "1")

    def test_explicit_runtime_flags_override_process_flags(self):
        with patch.dict(os.environ, {"GARMIN_BROWSER_HEADLESS": "1"}, clear=True):
            config.apply_runtime_env({"GARMIN_BROWSER_HEADLESS": "0"})
            self.assertEqual(os.environ["GARMIN_BROWSER_HEADLESS"], "0")

    def test_token_loader_uses_injected_account_values(self):
        values = token_generator.load_garmin_env({
            "GARMIN_EMAIL": "synthetic@example.invalid", "GARMIN_PASSWORD": "fake-password",
            "GARMIN_TOKEN_SALT": "fake-salt",
        })
        self.assertEqual(values["GARMIN_PASSWORD"], "fake-password")


if __name__ == "__main__":
    unittest.main()
