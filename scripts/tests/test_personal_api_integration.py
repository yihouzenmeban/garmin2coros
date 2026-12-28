from contextlib import redirect_stdout, redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scripts import account_config, account_state, runtime_setup, sync_accounts
from scripts.tests.test_account_config import account_data


def personal_account(account_id="account_a"):
    data = account_data(account_id)
    data["garmin"] = {"domain": "COM", "backend": "personal_api",
                      "email": data["garmin"]["email"],
                      "api_key_env": f"GARMIN_{account_id.upper()}_API_KEY"}
    return data


class PersonalApiIntegrationTest(unittest.TestCase):
    def test_json_keys_are_isolated_and_override_unrelated_parent_credentials(self):
        groups = [personal_account(), personal_account("account_b")]
        for index, group in enumerate(groups):
            del group["garmin"]["api_key_env"]
            group["garmin"]["api_key"] = f"synthetic-json-key-{'ab'[index]}"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"accounts": groups}))
            accounts = account_config.load_accounts(path, env={})
        for index, account in enumerate(accounts):
            env = account_config.worker_environment(account, {
                "GARMIN_PERSONAL_API_KEY": "synthetic-wrong-key",
                "GARMIN_OTHER_API_KEY": "synthetic-other-key",
            })
            key = f"synthetic-json-key-{'ab'[index]}"
            self.assertEqual(env["GARMIN_PERSONAL_API_KEY"], key)
            self.assertNotIn("GARMIN_OTHER_API_KEY", env)
            self.assertNotIn(key, repr(account))
            self.assertNotIn(key, sync_accounts.redact(key, env))

    def test_json_key_validation_hides_values_and_rejects_conflicting_sources(self):
        for value in (None, 123, True, [], " ", "synthetic-private-key\n"):
            data = personal_account()
            del data["garmin"]["api_key_env"]
            data["garmin"]["api_key"] = value
            with self.subTest(value=value), self.assertRaises(ValueError) as raised:
                account_config.parse_config({"accounts": [data]})
            self.assertNotIn("synthetic-private-key", str(raised.exception))
        data = personal_account()
        data["garmin"]["api_key"] = "synthetic-private-key"
        with self.assertRaisesRegex(ValueError, "同时"):
            account_config.parse_config({"accounts": [data]})
        data = account_data()
        data["garmin"]["api_key"] = "synthetic-private-key"
        with self.assertRaises(ValueError):
            account_config.parse_config({"accounts": [data]})

    def test_json_key_survives_private_initialization_and_rotation_keeps_binding(self):
        data = personal_account()
        del data["garmin"]["api_key_env"]
        data["garmin"]["api_key"] = "synthetic-json-key"
        profile = account_config.parse_config({"accounts": [data]})[0]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            account_config.initialize_config(path, seed=profile)
            loaded = account_config.load_accounts(path, env={})[0]
            self.assertEqual(loaded.env, profile.env)
            self.assertEqual(json.loads(path.read_text())["accounts"][0]["garmin"]["api_key"], "synthetic-json-key")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        data["garmin"]["api_key"] = "synthetic-rotated-key"
        rotated = account_config.parse_config({"accounts": [data]})[0]
        self.assertEqual(account_state.binding(profile), account_state.binding(rotated))

    def test_personal_config_resolves_only_selected_key_into_worker(self):
        accounts = account_config.parse_config({"accounts": [personal_account(), personal_account("account_b")]})
        parent = {"PATH": os.defpath, "GARMIN_ACCOUNT_A_API_KEY": "synthetic-key-a",
                  "GARMIN_ACCOUNT_B_API_KEY": "synthetic-key-b",
                  "GARMIN_PERSONAL_API_KEY": "synthetic-wrong-key", "GARMIN_PASSWORD": "wrong-password"}
        for index, account in enumerate(accounts):
            env = account_config.worker_environment(account, parent)
            self.assertEqual(env["GARMIN_PERSONAL_API_KEY"], f"synthetic-key-{'ab'[index]}")
            self.assertEqual(env["GARMIN_PASSWORD"], "")
            self.assertNotIn("GARMIN_ACCOUNT_A_API_KEY", env)
            self.assertNotIn("GARMIN_ACCOUNT_B_API_KEY", env)
            self.assertNotIn("synthetic-key", repr(account))
        with self.assertRaisesRegex(ValueError, "API Key"):
            account_config.worker_environment(accounts[0], {})

    def test_personal_config_rejects_cn_unknown_backend_and_unsafe_environment_reference(self):
        for field, value in (("domain", "CN"), ("backend", "unknown"),
                             ("api_key_env", "PATH"), ("api_key_env", "")):
            data = personal_account()
            data["garmin"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                account_config.parse_config({"accounts": [data]})

    def test_backend_migration_and_key_rotation_keep_existing_binding_and_database(self):
        old = account_config.parse_config({"accounts": [account_data()]})[0]
        new = account_config.parse_config({"accounts": [personal_account()]})[0]
        self.assertEqual(account_state.binding(old), account_state.binding(new))
        with tempfile.TemporaryDirectory() as directory:
            with account_state.lock_state(old, directory) as state:
                (state / "garmin.db").write_bytes(b"synthetic-existing-progress")
                (state / "garth_token.enc").write_bytes(b"synthetic-existing-token")
            with account_state.lock_state(new, directory) as state:
                self.assertEqual((state / "garmin.db").read_bytes(), b"synthetic-existing-progress")
            rotated = personal_account()
            rotated["garmin"]["api_key_env"] = "GARMIN_ROTATED_API_KEY"
            rotated = account_config.parse_config({"accounts": [rotated]})[0]
            self.assertEqual(account_state.binding(new), account_state.binding(rotated))

    def test_initialize_preserves_personal_backend_and_environment_reference(self):
        profile = account_config.parse_config({"accounts": [personal_account()]})[0]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            account_config.initialize_config(path, seed=profile)
            loaded = account_config.load_accounts(path, env={})[0]
            self.assertEqual(loaded.env, profile.env)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_key_redaction_covers_raw_encoded_and_unknown_api_keys(self):
        env = {"GARMIN_PERSONAL_API_KEY": "synthetic-key+/="}
        for text in ("synthetic-key+/=", "synthetic-key%2B%2F%3D", "api_key=unknown-private-value"):
            safe = sync_accounts.redact(text, env)
            self.assertNotIn("synthetic-key", safe)
            self.assertNotIn("unknown-private-value", safe)

    def test_personal_runtime_checks_only_common_dependencies(self):
        with patch.object(runtime_setup.importlib.util, "find_spec", return_value=Mock()) as find, \
             patch.object(runtime_setup, "install") as install, redirect_stdout(io.StringIO()):
            runtime_setup.prepare_runtime(backends={"personal_api"})
        self.assertNotIn("garth", [call.args[0] for call in find.call_args_list])
        install.assert_not_called()

    def test_personal_factory_and_sync_import_work_without_legacy_dependencies(self):
        code = '''
import importlib.abc, sys
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'garth', 'playwright', 'requests_oauthlib'}:
            raise RuntimeError('Legacy dependency imported: ' + fullname)
sys.meta_path.insert(0, Guard())
from scripts.garmin.client import create_garmin_client
from scripts.sync import service
client = create_garmin_client({'GARMIN_BACKEND': 'personal_api', 'GARMIN_AUTH_DOMAIN': 'COM',
                               'GARMIN_PERSONAL_API_KEY': 'synthetic-key'})
client.close_downloads()
'''
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_legacy_only_actions_are_rejected_before_runtime_or_workers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"accounts": [personal_account()]}))
            for arguments in (["--browser-only"], ["--refresh-token", "browser"], ["--refresh-token", "password"]):
                output = io.StringIO()
                with patch.object(sync_accounts, "prepare_runtime") as prepare, \
                     redirect_stdout(output), redirect_stderr(output):
                    code = sync_accounts.main(["--config", str(path), *arguments])
                self.assertEqual(code, 2)
                self.assertIn("personal_api", output.getvalue())
                prepare.assert_not_called()

    def test_personal_shell_forwards_worker_exit_code(self):
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory) / "calls.json"
            python = Path(directory) / "python"
            python.write_text(f"#!{sys.executable}\nimport pathlib,sys\np=pathlib.Path({str(trace)!r})\n"
                              "line = ' '.join(sys.argv[1:]) + '\\n'\n"
                              "p.write_text(p.read_text() + line if p.exists() else line)\n"
                              "sys.exit(3)\n")
            python.chmod(0o700)
            profile = account_config.parse_config({"accounts": [personal_account()]})[0]
            env = account_config.worker_environment(profile, {"PATH": os.defpath, "GARMIN_ACCOUNT_A_API_KEY": "synthetic-key"})
            env["PYTHON_BIN"] = str(python)
            result = subprocess.run(["bash", "run_sync.sh"], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 3)
            self.assertEqual(len(trace.read_text().splitlines()), 1)
            script = account_config.runtime_config.PROJECT_ROOT / "scripts" / "worker.py"
            self.assertEqual(Path(trace.read_text().strip()), script)

    def test_auth_check_reads_one_activity_and_closes_client_without_sync(self):
        from scripts import worker
        from scripts.config import load_worker_settings

        settings = load_worker_settings({
            "SYNC_ACCOUNT_WORKER": "1", "SYNC_ACCOUNT_ID": "account_a",
            "GARMIN_BACKEND": "personal_api", "GARMIN_AUTH_DOMAIN": "COM",
            "GARMIN_EMAIL": "a@example.invalid", "GARMIN_PERSONAL_API_KEY": "synthetic-key",
            "COROS_EMAIL": "c@example.invalid", "COROS_PASSWORD": "synthetic-password",
        })
        client = Mock()
        client.getActivities.return_value = [{"activityId": 42}]
        with patch("scripts.garmin.client.create_garmin_client", return_value=client), \
             redirect_stdout(io.StringIO()) as output:
            self.assertEqual(worker.check_auth(settings), 0)
        client.ensure_login.assert_called_once_with()
        client.getActivities.assert_called_once_with(0, 1)
        client.close_downloads.assert_called_once_with()
        self.assertIn("42", output.getvalue())

    def test_mixed_accounts_prepare_both_backends_and_personal_selection_prepares_only_personal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"accounts": [personal_account(), account_data("account_b")]}))
            for arguments, expected in (([], {"garth", "personal_api"}),
                                        (["--account", "account_a"], {"personal_api"})):
                with patch.dict(os.environ, {"GARMIN_ACCOUNT_A_API_KEY": "synthetic-key"}), \
                     patch.object(sync_accounts, "prepare_runtime") as prepare, \
                     patch.object(sync_accounts, "run_accounts", new_callable=AsyncMock, return_value=0), \
                     redirect_stdout(io.StringIO()):
                    self.assertEqual(sync_accounts.main(["--config", str(path), *arguments]), 0)
                prepare.assert_called_once_with(browser_required=False, backends=expected)

    def test_auth_check_worker_keeps_progress_and_does_not_create_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "config.json"
            data = personal_account()
            del data["garmin"]["api_key_env"]
            data["garmin"]["api_key"] = "synthetic-key"
            path.write_text(json.dumps({"accounts": [data]}))
            worker = [sys.executable, "-c", "import os; print(os.environ['GARMIN_PERSONAL_API_KEY'])"]
            with patch.dict(os.environ, {"PATH": os.defpath}, clear=True), \
                 patch.object(sync_accounts, "DEFAULT_STATE_ROOT", root / "states"), \
                 patch.object(sync_accounts, "prepare_runtime"), \
                 patch.object(sync_accounts, "worker_environment", wraps=account_config.worker_environment) as build_env, \
                 patch.object(sync_accounts, "worker_command", return_value=worker), \
                 redirect_stdout(io.StringIO()) as output:
                self.assertEqual(sync_accounts.main(["--config", str(path), "--check-auth"]), 0)
            self.assertEqual(build_env.call_count, 1)
            self.assertIn("[REDACTED]", output.getvalue())
            self.assertNotIn("synthetic-key", output.getvalue())
            state = root / "states" / "account_a"
            self.assertEqual({entry.name for entry in state.iterdir()}, {".lock"})
            self.assertEqual(sync_accounts.worker_command("--check-auth")[-3:], ["-m", "scripts.worker", "--check-auth"])

    def test_missing_personal_key_fails_before_preparing_runtime(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"accounts": [personal_account()]}))
            with patch.object(sync_accounts, "prepare_runtime") as prepare, \
                 redirect_stderr(io.StringIO()):
                self.assertEqual(sync_accounts.main(["--config", str(path)]), 2)
            prepare.assert_not_called()
