"""Build/test-harness and sync_kit security regression tests.

Uses custom fake Blender executables (plain scripts, never real Blender).
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from test_kit import make_repo, build, PASSING_TEST, sync

KIT = Path(__file__).resolve().parents[1]


def load_build_module(root):
    spec = importlib.util.spec_from_file_location("kit_build_under_test", root / "build.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_fake_blender(root, body):
    script = root / "fake_blender_exec.py"
    script.write_text("#!" + sys.executable + "\n" + body, encoding="utf-8")
    script.chmod(0o755)
    return script


ARGV_LOGGER = '''
import json, os, subprocess, sys, time, zipfile
from pathlib import Path

args = sys.argv[1:]
log = Path(os.environ["FAKE_ARGV_LOG"])
with log.open("a") as fh:
    fh.write(json.dumps(args) + "\\n")

for name in ("SCRIPTS", "CONFIG", "DATAFILES", "EXTENSIONS"):
    folder = os.environ.get(f"BLENDER_USER_{name}")
    assert folder and Path(folder).is_dir(), f"missing BLENDER_USER_{name}"

if "--command" in args:
    rest = args[args.index("--command") + 1:]
    if rest[1] == "install-file":
        archive = Path(rest[-1])
        repo = rest[rest.index("-r") + 1]
        manifest = zipfile.ZipFile(archive).read("blender_manifest.toml").decode()
        addon_id = [l for l in manifest.splitlines() if l.startswith("id")][0].split('"')[1]
        target = Path(os.environ["BLENDER_USER_EXTENSIONS"]) / repo / addon_id
        target.mkdir(parents=True, exist_ok=True)
        zipfile.ZipFile(archive).extractall(target)
        sys.exit(0)
    if rest[1] == "server-generate":
        Path(rest[rest.index("--repo-dir") + 1], "index.json").write_text("{\\"data\\": []}")
        sys.exit(0)
    sys.exit(2)

test_path = args[-1]
stem = Path(test_path).stem

if stem == "hang_with_child":
    # Spawn a child that inherits stdout pipe and outlives a naive kill.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path(os.environ["FAKE_GRANDCHILD_PID"]).write_text(str(child.pid))
    time.sleep(60)
    sys.exit(0)

if stem == "exit7":
    Path(os.environ["ADDON_RESULT"]).write_text(
        json.dumps({"test": "exit7.py", "status": "passed", "passes": 1, "error": ""}))
    sys.exit(7)

Path(os.environ["ADDON_RESULT"]).write_text(
    json.dumps({"test": Path(test_path).name, "status": "passed", "passes": 1, "error": ""}))
sys.exit(0)
'''


class BuildHarnessSecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp_dirs = []

    def tearDown(self):
        for d in self.tmp_dirs:
            shutil.rmtree(d, ignore_errors=True)

    def track(self, path):
        self.tmp_dirs.append(path)
        return path

    def run_with_fake(self, root, args=(), env_extra=None):
        env = dict(os.environ, FAKE_ARGV_LOG=str(root / "argv.jsonl"))
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "build.py", "--blender", str(root / "fake_blender_exec.py"), *args],
            cwd=root, capture_output=True, text=True, timeout=40, env=env)

    def test_factory_startup_passed_to_tests_and_extension_commands(self):
        for kind in ("legacy", "extension"):
            root = make_repo(kind, tests={"a.py": PASSING_TEST})
            self.track(root)
            write_fake_blender(root, ARGV_LOGGER)
            result = self.run_with_fake(root, ["--headless", "--repo"] if kind == "extension" else ["--headless"])
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            calls = [json.loads(line) for line in (root / "argv.jsonl").read_text().splitlines()]
            self.assertTrue(calls)
            for call in calls:
                self.assertIn("--factory-startup", call, f"missing --factory-startup in {call}")
                if "--python" in call:
                    self.assertIn("--background", call)
                    self.assertIn("--python-exit-code", call)
                if "--command" in call:
                    self.assertIn("--background", call)

    def test_exit_nonzero_even_with_passed_result_json_fails_build(self):
        root = self.track(make_repo(tests={"exit7.py": PASSING_TEST}))
        write_fake_blender(root, ARGV_LOGGER)
        result = self.run_with_fake(root, ["--headless"])
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse((root / "dist").exists())
        self.assertIn("non-zero code 7", result.stdout)

    def test_hanging_blender_with_pipe_holding_child_killed_as_group(self):
        root = self.track(make_repo(tests={"hang_with_child.py": PASSING_TEST}))
        write_fake_blender(root, ARGV_LOGGER)
        pid_file = root / "grandchild.pid"
        started = time.monotonic()
        result = self.run_with_fake(
            root, ["--headless", "--timeout", "2"], env_extra={"FAKE_GRANDCHILD_PID": str(pid_file)})
        elapsed = time.monotonic() - started

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Timed out after 2 s", result.stdout)
        self.assertFalse((root / "dist").exists())
        self.assertLess(elapsed, 20, f"process-group timeout deadlocked ({elapsed:.1f}s)")

        # Grandchild (inherited stdout pipe) must have been killed too.
        self.assertTrue(pid_file.exists(), "fake blender never recorded grandchild pid")
        gpid = int(pid_file.read_text().strip())
        deadline = time.time() + 3
        alive = True
        while time.time() < deadline:
            try:
                os.kill(gpid, 0)
            except ProcessLookupError:
                alive = False
                break
            except PermissionError:
                alive = False
                break
            time.sleep(0.05)
        self.assertFalse(alive, f"grandchild process {gpid} survived timeout")

    def test_collect_files_skips_symlinks_and_updater_dirs(self):
        root = self.track(make_repo(tests={"a.py": PASSING_TEST}))
        addon = root / "demo"
        (addon / "demo_updater" / "source").mkdir(parents=True)
        (addon / "demo_updater" / "source" / "staged.py").write_text("staged")
        (addon / "custom_updater").mkdir()
        (addon / "custom_updater" / "state.json").write_text("{}")

        outside = self.track(Path(tempfile.mkdtemp(prefix="kit-outside-")))
        secret = outside / "secret.txt"
        secret.write_text("outside-secret")
        (addon / "symlink_dir").symlink_to(outside, target_is_directory=True)
        (addon / "symlink_file.py").symlink_to(secret)
        (root / "LICENSE").unlink()
        (root / "LICENSE").symlink_to(secret)

        result = build(root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        names = zipfile.ZipFile(root / "dist" / "demo-1.2.3.zip").namelist()
        self.assertIn("demo/__init__.py", names)
        for bad in ("staged.py", "state.json", "symlink", "secret.txt", "LICENSE"):
            self.assertFalse(any(bad in n for n in names), f"{bad} leaked in {names}")
        # Verify content of zip contains no outside-secret bytes.
        with zipfile.ZipFile(root / "dist" / "demo-1.2.3.zip") as zf:
            for name in zf.namelist():
                self.assertNotIn(b"outside-secret", zf.read(name))

    def test_plain_tests_have_explicit_timeout_and_timeout_failure(self):
        root = self.track(make_repo())
        (root / "tests" / "plain" / "slow.py").write_text("import time; time.sleep(30)\n")
        build_mod = load_build_module(root)
        build_mod.PLAIN_TESTS_TIMEOUT = 1
        with self.assertRaises(SystemExit) as caught:
            with mock.patch("builtins.print") as fake_print:
                build_mod.run_plain_tests()
        self.assertNotEqual(caught.exception.code, 0)
        printed = " ".join(str(a) for call in fake_print.call_args_list for a in call.args)
        self.assertIn("plain tests timed out", printed)

        # _run_all.py handles per-file TimeoutExpired cleanly with exit 1.
        runner_path = root / "tests" / "plain" / "_run_all.py"
        spec = importlib.util.spec_from_file_location("plain_runner", runner_path)
        runner = importlib.util.module_from_spec(spec)
        import contextlib
        import io
        with mock.patch.object(subprocess, "run",
                               side_effect=subprocess.TimeoutExpired(cmd="x", timeout=120)), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught2:
                spec.loader.exec_module(runner)
        self.assertEqual(caught2.exception.code, 1)

    def test_sync_kit_updater_parity_and_rerun_check(self):
        root = self.track(make_repo())
        # Remove tools so sync owns everything cleanly.
        (root / "build.py").unlink()
        shutil.rmtree(root / "tests")
        first = sync(root, "--with", "updater")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        check = sync(root, "--with", "updater", "--check")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("Up to date", check.stdout)

        # Stale hardcoded humanize.* __lazy_modules__ must not be in synced copies.
        for rel in ("vendor/humanize/__init__.py", "vendor/humanize/time.py",
                    "vendor/humanize/filesize.py"):
            text = (root / "demo" / rel).read_text(encoding="utf-8")
            self.assertNotIn("__lazy_modules__", text)


if __name__ == "__main__":
    unittest.main()
