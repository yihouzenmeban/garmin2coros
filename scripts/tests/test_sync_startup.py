import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ShellLauncherTest(unittest.TestCase):
    def test_external_scripts_package_cannot_shadow_launcher_or_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            cwd = Path(directory)
            (cwd / "scripts").mkdir()
            (cwd / "scripts" / "__init__.py").touch()
            config = cwd / "local group.json"
            config.write_text(json.dumps({"accounts": [
                {"id": "external", "enabled": False, "garmin": {}, "coros": {}},
            ]}))
            for worker, args, marker in (
                ("0", ["--config", config.name, "--list"], "external: 停用"),
                ("1", ["--help"], "--headless-only"),
            ):
                with self.subTest(worker=worker):
                    result = subprocess.run(
                        ["/bin/bash", str(PROJECT_ROOT / "run_sync.sh"), *args], cwd=cwd,
                        env={"PYTHON_BIN": sys.executable, "SYNC_ACCOUNT_WORKER": worker},
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(marker, result.stdout)

    def test_launcher_preserves_paths_and_arguments_with_minimal_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / "project with spaces"
            project.mkdir()
            launcher = project / "run_sync.sh"
            launcher.write_bytes((PROJECT_ROOT / "run_sync.sh").read_bytes())
            launcher.chmod(0o700)
            (root / "bash").symlink_to("/bin/bash")
            python = root / "explicit python"
            python.write_text('#!/bin/bash\nprintf \'%s\\0\' "$PWD" "$PYTHONPATH" "$@"\nexit 23\n')
            python.chmod(0o700)
            env = {"PATH": str(root), "PYTHON_BIN": str(python)}
            arguments = ["--synthetic", "two words", "", "*", "quote'\"", "line\nbreak"]
            for command, cwd in (
                (["/bin/bash", "run_sync.sh"], project),
                ([str(launcher)], root),
            ):
                with self.subTest(command=command):
                    result = subprocess.run(
                        [*command, *arguments], cwd=cwd, env=env,
                        capture_output=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, 23, result.stderr.decode())
                    self.assertEqual(result.stderr, b"")
                    self.assertEqual(
                        result.stdout.split(b"\0")[:-1],
                        [os.fsencode(value) for value in (
                            cwd, project, project / "scripts" / "sync_accounts.py", *arguments,
                        )],
                    )


class SyncStartupTest(unittest.TestCase):
    def test_sync_entrypoints_defer_optional_upload_and_browser_dependencies(self):
        code = '''
import importlib, importlib.abc, json, sys
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        optional = {"oss2", "boto3", "playwright"}
        if fullname.split(".")[0] in optional or fullname.endswith(("browser_login", "token_generator")):
            raise RuntimeError("Optional dependency loaded before it is needed: " + fullname)
sys.meta_path.insert(0, Guard())
importlib.import_module(sys.argv[1])
print(json.dumps({"ready": True}))
'''
        env = {**os.environ, "GARTH_TELEMETRY_ENABLED": "false", "GARTH_TELEMETRY_SEND_TO_LOGFIRE": "false"}
        for module in ("scripts.worker", "scripts.sync.service"):
            with self.subTest(module=module):
                result = subprocess.run([sys.executable, "-c", code, module], cwd=PROJECT_ROOT, env=env,
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(json.loads(result.stdout)["ready"])

    def test_storage_creation_loads_only_the_selected_region_sdk(self):
        code = '''
import importlib.abc, json, sys, types
from unittest.mock import patch
region = int(sys.argv[1])
blocked = {"boto3", "botocore"} if region == 2 else {"oss2"}
other_provider = "scripts.oss.aws" if region == 2 else "scripts.oss.aliyun"
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == other_provider or fullname.split(".")[0] in blocked:
            raise RuntimeError("Unselected storage SDK loaded: " + fullname)
sys.meta_path.insert(0, Guard())
from scripts.oss import storage
from scripts.oss.sts import StsTokenError
with patch.object(storage, "build_http_client"), patch.object(
    storage, "fetch_sts_credentials", side_effect=StsTokenError("offline")
) as fetch:
    try:
        storage.create_storage_client(types.SimpleNamespace(regionId=region, accessToken="synthetic-token"))
    except StsTokenError:
        pass
fetch.assert_called_once()
sdk = "oss2" if region == 2 else "boto3"
print(json.dumps({"region_id": fetch.call_args.kwargs["region_id"],
                  "service": fetch.call_args.kwargs["service"], "sdk_loaded": sdk in sys.modules}))
'''
        for region in (1, 2, 3):
            with self.subTest(region=region):
                result = subprocess.run([sys.executable, "-c", code, str(region)], cwd=PROJECT_ROOT,
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                options = json.loads(result.stdout)
                self.assertEqual(options["region_id"], region)
                self.assertEqual(options["service"], "aliyun" if region == 2 else "aws")
                self.assertTrue(options["sdk_loaded"])
