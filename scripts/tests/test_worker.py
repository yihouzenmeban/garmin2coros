import io
import os
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, PropertyMock, patch

from scripts import worker
from scripts.config import load_worker_settings


class WorkerTest(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {})
        environment.start()
        self.addCleanup(environment.stop)

    def settings(self, **overrides):
        env = {"SYNC_ACCOUNT_WORKER": "1", "SYNC_ACCOUNT_ID": "account_a",
               "GARMIN_BACKEND": "garth", "GARMIN_AUTH_DOMAIN": "CN",
               "GARMIN_EMAIL": "synthetic@example.invalid", "GARMIN_PASSWORD": "synthetic-password",
               "GARMIN_TOKEN_SALT": "synthetic-salt", "COROS_EMAIL": "synthetic@example.invalid",
               "COROS_PASSWORD": "synthetic-password", **overrides}
        return load_worker_settings(env)

    def test_settings_are_typed_account_scoped_and_do_not_print_credentials(self):
        settings = self.settings(SYNC_STATE_ROOT="/tmp/synthetic-state", GARMIN_NEWEST_NUM="6",
                                 SYNC_DOWNLOAD_WORKERS="2", SYNC_FULL_SCAN="1")
        self.assertEqual(settings.paths.state_dir, Path("/tmp/synthetic-state/account_a").resolve())
        self.assertEqual(settings.garmin.newest_num, 6)
        self.assertEqual(settings.options.download_workers, 2)
        self.assertTrue(settings.options.full_scan)
        self.assertNotIn("synthetic-password", repr(settings))
        self.assertNotIn("synthetic@example.invalid", repr(settings))

    def test_only_garth_auth_failure_triggers_browser_then_one_retry(self):
        sync = Mock(side_effect=[3, 0])
        refresh = Mock(return_value=0)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(worker.run(self.settings(), "default", sync=sync, refresh=refresh), 0)
        self.assertEqual(sync.call_count, 2)
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.kwargs["headless"], False)

    def test_personal_api_headless_and_other_failures_never_open_browser(self):
        cases = [(self.settings(), "default", 1), (self.settings(), "--headless-only", 3),
                 (self.settings(GARMIN_BACKEND="personal_api", GARMIN_AUTH_DOMAIN="COM",
                                GARMIN_PERSONAL_API_KEY="synthetic-key"), "default", 3)]
        for settings, mode, result in cases:
            sync, refresh = Mock(return_value=result), Mock()
            self.assertEqual(worker.run(settings, mode, sync=sync, refresh=refresh), result)
            sync.assert_called_once()
            refresh.assert_not_called()

    def test_browser_mode_refresh_failure_stops_before_sync(self):
        sync, refresh = Mock(), Mock(return_value=1)
        self.assertEqual(worker.run(self.settings(), "--browser-only", sync=sync, refresh=refresh), 1)
        sync.assert_not_called()

    def test_browser_refresh_reloads_the_selected_account_token_in_memory(self):
        settings = self.settings()
        with patch("scripts.garmin.cn.token_generator.generate_token_via_browser") as generate, \
             patch("scripts.garmin.cn.garth_auth.load_garth") as load, \
             patch("scripts.garmin.cn.garth_auth.read_encrypted_token", return_value="refreshed-synthetic-token") as read:
            self.assertEqual(worker.refresh_in_browser(settings, headless=False), 0)
        generate.assert_called_once()
        self.assertEqual(generate.call_args.kwargs["token_path"], settings.paths.token_file)
        self.assertEqual(generate.call_args.kwargs["env"]["GARMIN_EMAIL"], settings.garmin.email)
        read.assert_called_once_with(str(settings.paths.token_file), settings.garmin.token_salt)
        load.return_value.client.loads.assert_called_once_with("refreshed-synthetic-token")

    def test_refresh_token_mode_dispatches_and_rejects_personal_api(self):
        settings = self.settings()
        result = {"garmin_domain": "garmin.cn", "username": "u", "token_path": str(settings.paths.token_file),
                  "token_existed_before": False, "token_exists": True, "token_updated": True}
        with patch("scripts.garmin.cn.token_generator.generate_token", return_value=result) as pw, \
             patch("scripts.garmin.cn.token_generator.generate_token_via_browser", return_value=result) as br, \
             redirect_stdout(io.StringIO()):
            self.assertEqual(worker.refresh_token_mode(settings, "password"), 0)
            self.assertEqual(worker.refresh_token_mode(settings, "browser"), 0)
        pw.assert_called_once()
        br.assert_called_once()
        personal = self.settings(GARMIN_BACKEND="personal_api", GARMIN_AUTH_DOMAIN="COM",
                                 GARMIN_PERSONAL_API_KEY="synthetic-key")
        with self.assertRaises(ValueError):
            worker.refresh_token_mode(personal, "password")

    def test_password_refresh_persists_session_before_optional_profile_lookup(self):
        from scripts.garmin.cn.garth_auth import read_encrypted_token

        with tempfile.TemporaryDirectory() as directory:
            settings = self.settings(SYNC_STATE_ROOT=directory)
            garth = Mock()
            garth.client.sess.headers = {}
            garth.client.dumps.return_value = "synthetic-session"
            persisted = []

            def profile():
                persisted.append(settings.paths.token_file.exists())
                raise TimeoutError("profile timeout")

            type(garth.client).username = PropertyMock(side_effect=profile)
            with patch("scripts.garmin.cn.token_generator.load_garth", return_value=garth), \
                 redirect_stdout(io.StringIO()):
                status = worker.refresh_token_mode(settings, "password")
            self.assertEqual(persisted, [True])
            self.assertEqual(status, 0)
            self.assertEqual(read_encrypted_token(str(settings.paths.token_file), settings.garmin.token_salt),
                             "synthetic-session")

    def test_interrupted_token_replacement_preserves_previous_session(self):
        from scripts.garmin.cn.garth_auth import read_encrypted_token, write_encrypted_token

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "garth_token.enc"
            write_encrypted_token(str(path), "sample", "previous")
            with patch("os.replace", side_effect=OSError("interrupted")), self.assertRaises(OSError):
                write_encrypted_token(str(path), "sample", "new")
            self.assertEqual(read_encrypted_token(str(path), "sample"), "previous")
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_malformed_worker_settings_fail_before_clients_are_created(self):
        for overrides in ({"SYNC_ACCOUNT_ID": "../escape"}, {"SYNC_UPLOAD_WORKERS": "0"},
                          {"GARMIN_BACKEND": "unknown"}, {"GARMIN_PERSONAL_API_KEY": "invalid key", "GARMIN_BACKEND": "personal_api", "GARMIN_AUTH_DOMAIN": "COM"}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.settings(**overrides)
