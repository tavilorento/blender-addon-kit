"""Security, threading, updater and JSON tests for the vendored updater.

Plain Python with fake bpy + mocked HTTP only: never touches Blender config or
the network.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
UPDATER_DIR = KIT / "runtime" / "updater"


class FakeTimers:
    """Mimic bpy.app.timers semantics (register/unregister/is_registered/tick)."""

    def __init__(self):
        self.callbacks = []

    def register(self, fn, first_interval=0, persistent=False):
        if not self.is_registered(fn):
            self.callbacks.append(fn)

    def unregister(self, fn):
        self.callbacks = [f for f in self.callbacks if f != fn]

    def is_registered(self, fn):
        return fn in self.callbacks

    def tick(self):
        for fn in list(self.callbacks):
            if not self.is_registered(fn):
                continue
            result = fn()
            if result is None:
                self.unregister(fn)
            elif isinstance(result, (int, float)) and result < 0:
                self.unregister(fn)


class FakeLayout:
    def __init__(self, labels=None):
        self.labels = labels if labels is not None else []

    def box(self):
        return self

    def row(self, **kw):
        return self

    def column(self, **kw):
        return self

    def split(self, **kw):
        return self

    def label(self, text="", icon=None):
        self.labels.append(text)

    def prop(self, *a, **kw):
        return self

    def operator(self, *a, **kw):
        return types.SimpleNamespace(url="")

    def alert(self, value):
        pass


def make_fake_bpy(config_dir, background=False):
    timers = FakeTimers()
    depsgraph = []
    load_post = []

    bpy = types.ModuleType("bpy")
    bpy.__path__ = []
    app = types.ModuleType("bpy.app")
    app.background = background
    app.version = (4, 5, 0)
    app.timers = timers

    handlers = types.ModuleType("bpy.app.handlers")
    handlers.persistent = lambda f: f
    handlers.depsgraph_update_post = depsgraph
    handlers.load_post = load_post
    app.handlers = handlers

    def user_resource(kind, path="", create=False):
        assert kind == "CONFIG", kind
        target = Path(config_dir) if not path else Path(config_dir) / path
        if create:
            target.mkdir(parents=True, exist_ok=True)
        return str(target)

    utils = types.ModuleType("bpy.utils")
    utils.user_resource = user_resource
    utils._registered = []
    utils._unregistered = []

    def register_class(cls):
        utils._registered.append(cls)

    def unregister_class(cls):
        utils._unregistered.append(cls)

    utils.register_class = register_class
    utils.unregister_class = unregister_class
    utils.refresh_script_paths = lambda: None

    props = types.ModuleType("bpy.props")
    props._PropertyDeferred = type("_PropertyDeferred", (), {})
    for name in ("BoolProperty", "EnumProperty", "StringProperty"):
        setattr(props, name, lambda **kw: ("prop", kw))

    types_mod = types.ModuleType("bpy.types")
    types_mod.Operator = type("Operator", (), {})
    types_mod.Panel = type("Panel", (), {})

    bpy.app = app
    bpy.utils = utils
    bpy.props = props
    bpy.types = types_mod
    bpy.ops = types.SimpleNamespace(wm=types.SimpleNamespace(url_open=lambda **kw: None))
    bpy.data = types.SimpleNamespace(window_managers=[])
    bpy.context = types.SimpleNamespace(
        preferences=types.SimpleNamespace(addons={}), window=None)

    modules = {
        "bpy": bpy,
        "bpy.app": app,
        "bpy.app.handlers": handlers,
        "bpy.types": types_mod,
        "bpy.props": props,
        "bpy.utils": utils,
    }
    return modules, bpy


class UpdaterTestBase(unittest.TestCase):
    background = False

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kit-updater-test-"))
        self.config_dir = self.tmp / "blender_config"
        self.config_dir.mkdir()
        self.modules_map, self.bpy = make_fake_bpy(self.config_dir, self.background)
        self.addon_utils = types.ModuleType("addon_utils")
        self.addon_utils.modules = lambda refresh=True: []
        self._patcher = mock.patch.dict(
            sys.modules, {**self.modules_map, "addon_utils": self.addon_utils})
        self._patcher.start()

        pkg_name = f"fake_pkg_{id(self)}"
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(UPDATER_DIR)]
        pkg.__package__ = pkg_name
        constants = types.ModuleType(f"{pkg_name}.constants")
        constants.ADDON_ID = "demo"
        constants.GITHUB_USER = "testuser"
        constants.GITHUB_REPO = "testrepo"
        constants.GITHUB_BRANCH = "main"
        self.pkg_name = pkg_name
        sys.modules[pkg_name] = pkg
        sys.modules[f"{pkg_name}.constants"] = constants

        import importlib
        self.au = importlib.import_module(f"{pkg_name}.addon_updater")
        self.updater = self.au.Updater

        # Isolate the addon install dir and updater state dir per test.
        self.addon_root = self.tmp / "pkg_parent" / "demo"
        self.addon_root.mkdir(parents=True)
        (self.addon_root / "__init__.py").write_text("# v1 init\n")
        (self.addon_root / "core.py").write_text("# v1 core\n")
        self.updater._addon_root = str(self.addon_root)
        self.updater._updater_path_explicit = False
        self.updater.stage_path = str(self.config_dir / "demo" / "demo_updater")
        # Reset defaults so tests are independent of execution order.
        self.updater.set_check_interval(enabled=True, days=7)
        self.updater.clear_state()
        self.updater._json = {}
        self.updater._json_loaded = False
        self.updater.backup_current = True
        self.updater.auto_reload_post_update = False
        self.updater.overwrite_patterns = ["*.py", "*.pyc"]
        self.updater.remove_pre_update_patterns = []

    def tearDown(self):
        try:
            self.updater.shutdown_async()
        except Exception:
            pass
        self._patcher.stop()
        for key in list(sys.modules):
            if key == self.pkg_name or key.startswith(self.pkg_name + "."):
                del sys.modules[key]
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_zip(self, files, wrapper="demo-1.0.0/"):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, content in files.items():
                zf.writestr(wrapper + name, content)
        return buf.getvalue()


class PathAndMergeTests(UpdaterTestBase):
    def test_updater_state_defaults_under_config_user_resource_not_package(self):
        u = self.au.SingletonUpdater()
        self.assertTrue(
            str(Path(u._updater_path).resolve()).startswith(
                str(self.config_dir.resolve())),
            u._updater_path)
        self.assertFalse(str(Path(u._updater_path).resolve()).startswith(
            str(Path(u._addon_root).resolve())))
        self.assertTrue(u._updater_path.endswith(u._addon + "_updater"))
        u.addon = "other_id"
        self.assertEqual(os.path.basename(u._updater_path), "other_id_updater")

    def test_clean_true_with_nonidentical_path_string_never_deletes_state_or_source(self):
        # _updater_path INSIDE base, expressed with a non-normalized path string
        # so raw string identity/equality with os.path.join(base, name) fails.
        state_dir = self.addon_root / "demo_updater"
        source_dir = state_dir / "source"
        source_dir.mkdir(parents=True)
        (state_dir / "backup").mkdir()
        (state_dir / "backup" / "precious.txt").write_text("backup-data")
        (state_dir / "keep_state.json").write_text("{}")
        (source_dir / "__init__.py").write_text("# v2 init\n")
        (source_dir / "new_file.py").write_text("# v2 new\n")

        # Non-normalized spelling: same resolved dir, different string.
        messy_state = str(state_dir) + os.sep + "." + os.sep + "sub" + os.sep + ".."
        self.updater._updater_path = messy_state
        self.updater._updater_path_explicit = True
        (self.addon_root / "obsolete.py").write_text("# remove me\n")

        rc = self.updater.deep_merge_directory(
            str(self.addon_root), str(source_dir), clean=True)

        self.assertEqual(rc, 0)
        self.assertTrue((self.addon_root / "demo_updater").is_dir())
        self.assertTrue((state_dir / "keep_state.json").is_file())
        self.assertEqual((state_dir / "backup" / "precious.txt").read_text(), "backup-data")
        self.assertTrue((source_dir / "new_file.py").is_file(), "merge source deleted")
        self.assertFalse((self.addon_root / "obsolete.py").exists(), "clean left old file")
        self.assertEqual((self.addon_root / "new_file.py").read_text(), "# v2 new\n")
        self.assertEqual((self.addon_root / "__init__.py").read_text(), "# v2 init\n")

    def test_deep_merge_failure_before_swap_leaves_base_and_merger_untouched(self):
        merger = self.tmp / "merger_src"
        merger.mkdir()
        (merger / "__init__.py").write_text("# v2\n")
        (merger / "core.py").write_text("# v2 core\n")
        (merger / "extra.py").write_text("# v2 extra\n")
        self.updater.remove_pre_update_patterns = ["*.py"]

        original_copy = shutil.copyfile
        calls = []

        def failing_copy(src, dst, **kwargs):
            calls.append(str(src))
            if "merger_src" in str(src):
                raise OSError("simulated disk full")
            return original_copy(src, dst, **kwargs)

        with mock.patch.object(shutil, "copyfile", side_effect=failing_copy):
            rc = self.updater.deep_merge_directory(
                str(self.addon_root), str(merger), clean=False)

        self.assertNotEqual(rc, 0)
        self.assertEqual((self.addon_root / "__init__.py").read_text(), "# v1 init\n")
        self.assertEqual((self.addon_root / "core.py").read_text(), "# v1 core\n")
        self.assertTrue((merger / "extra.py").is_file(), "merger files must not be consumed")
        # No leftover staging/swap folders in the parent directory.
        leftovers = [p.name for p in self.addon_root.parent.iterdir()
                     if "merge_" in p.name or "updater_swap_" in p.name]
        self.assertEqual(leftovers, [])

    def test_atomic_swap_rolls_back_to_previous_on_second_rename_failure(self):
        merger = self.tmp / "merger_src2"
        merger.mkdir()
        (merger / "__init__.py").write_text("# v2\n")
        merger_norm = self.updater._norm_path(merger)

        real_rename = os.rename
        injected = {"done": False}

        def flaky_rename(src, dst):
            # Fail only the candidate -> base rename (not rollback rename).
            if (not injected["done"]
                    and Path(src).name == "candidate"
                    and Path(dst).resolve() == self.addon_root.resolve()):
                injected["done"] = True
                raise OSError("simulated rename failure")
            return real_rename(src, dst)

        with mock.patch.object(os, "rename", side_effect=flaky_rename):
            rc = self.updater.deep_merge_directory(
                str(self.addon_root), str(merger), clean=True)

        self.assertTrue(injected["done"])
        self.assertNotEqual(rc, 0)
        self.assertEqual((self.addon_root / "__init__.py").read_text(), "# v1 init\n")
        self.assertEqual((self.addon_root / "core.py").read_text(), "# v1 core\n")
        self.assertTrue(Path(merger_norm).is_dir())

    def test_unpack_and_run_update_propagate_nonzero_merge_errors(self):
        self.updater._source_zip = str(self.tmp / "src.zip")
        Path(self.updater._source_zip).write_bytes(
            self.make_zip({"__init__.py": "# zipped\n", "new.py": "x = 1\n"}))
        with mock.patch.object(self.updater, "deep_merge_directory", return_value=-1):
            rc = self.updater.unpack_staged_zip(clean=True)
        self.assertNotEqual(rc, 0)
        self.assertEqual((self.addon_root / "__init__.py").read_text(), "# v1 init\n")

        # run_update must propagate non-zero too.
        self.updater._update_ready = True
        self.updater._update_link = "https://example.invalid/a.zip"
        with mock.patch.object(self.updater, "stage_repository", return_value=True), \
                mock.patch.object(self.updater, "unpack_staged_zip", return_value=-1):
            run_rc = self.updater.run_update(force=False)
        self.assertNotEqual(run_rc, 0)

    def test_end_to_end_unpack_clean_zip_preserves_backup_and_json(self):
        self.updater._source_zip = str(self.tmp / "src2.zip")
        Path(self.updater._source_zip).write_bytes(
            self.make_zip({"__init__.py": "# v3\n", "fresh.py": "y = 2\n"}))
        rc = self.updater.unpack_staged_zip(clean=True)
        self.assertEqual(rc, 0, self.updater._error_msg)
        self.assertEqual((self.addon_root / "__init__.py").read_text(), "# v3\n")
        self.assertTrue((self.addon_root / "fresh.py").exists())
        self.assertFalse((self.addon_root / "core.py").exists())
        self.assertTrue(updater_state_dir(self.updater).is_dir())
        self.assertTrue(Path(self.updater.get_json_path()).is_file())


def updater_state_dir(updater):
    return Path(updater._updater_path)


class NetworkAndZipLimitTests(UpdaterTestBase):
    def test_open_update_url_enforces_timeout_and_https(self):
        captured = {}

        class FakeOpener:
            def open(self, request, **kwargs):
                captured["timeout"] = kwargs.get("timeout")
                return io.BytesIO(b"{}")

        with mock.patch.object(urllib.request, "build_opener", return_value=FakeOpener()) as build:
            req = urllib.request.Request("https://api.github.com/x")
            with self.au._open_update_url(req) as r:
                self.assertEqual(r.read(), b"{}")
        self.assertEqual(captured["timeout"], self.au.REQUEST_TIMEOUT)
        handler_types = [type(arg) for call in build.call_args_list for arg in call.args]
        self.assertIn(self.au._HTTPSOnlyRedirectHandler, handler_types)

        with mock.patch.object(urllib.request, "build_opener", return_value=FakeOpener()):
            with self.assertRaises(urllib.error.URLError):
                self.au._open_update_url(urllib.request.Request("http://api.github.com/x"))

    def test_get_raw_caps_api_size_and_closes_response(self):
        class FakeResponse(io.BytesIO):
            closed_flag = False

            def close(self):
                self.closed_flag = True
                super().close()

        resp = FakeResponse(b"0123456789abcdef" * 10)
        with mock.patch.object(self.au, "MAX_API_BYTES", 32), \
                mock.patch.object(self.au, "_open_update_url", return_value=resp) as opened:
            result = self.updater.get_raw("https://api.github.com/tags")
        self.assertIsNone(result)
        self.assertTrue(resp.closed_flag)
        self.assertEqual(self.updater.error, "API response too large")
        # opener.open must receive explicit timeout through _open_update_url (mocked here)
        self.assertTrue(opened.called)

    def test_url_retrieve_uses_context_and_bounds_download(self):
        dest = self.tmp / "download.bin"
        with self.assertRaises(ValueError):
            self.updater.url_retrieve(io.BytesIO(b"x" * 500), str(dest), max_bytes=100)
        # File is closed and never exceeds cap (raises before writing over-limit chunk).
        self.assertTrue(dest.exists())

        with mock.patch.object(self.au, "MAX_ZIP_BYTES", 64):
            with self.assertRaises(ValueError):
                self.updater.url_retrieve(io.BytesIO(b"a" * 200), str(dest))

    def test_stage_repository_enforces_zip_download_cap_and_nonzero(self):
        class FakeResponse(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.close()

        self.updater.backup_current = False
        big = FakeResponse(b"PK\x03\x04" + b"z" * 500)
        with mock.patch.object(self.au, "MAX_ZIP_BYTES", 50), \
                mock.patch.object(self.au, "_open_update_url", return_value=big):
            ok = self.updater.stage_repository("https://example.invalid/src.zip")
        self.assertFalse(ok)
        self.assertIsNotNone(self.updater.error)

    def test_zip_bomb_member_count_and_cumulative_uncompressed_caps(self):
        # Member-count cap (cumulative sizes tiny).
        files = {f"f{i}.py": "x" for i in range(10)}
        zpath = self.tmp / "many.zip"
        zpath.write_bytes(self.make_zip(files))
        self.updater._source_zip = str(zpath)
        with mock.patch.object(self.au, "MAX_ZIP_MEMBERS", 5):
            self.assertEqual(self.updater.unpack_staged_zip(clean=False), -1)
        self.assertFalse((self.addon_root / "f0.py").exists())

        # Cumulative uncompressed cap: each file under cap, sum over cap.
        big_files = {"a.py": "a" * 80, "b.py": "b" * 80}
        zpath2 = self.tmp / "bomb.zip"
        zpath2.write_bytes(self.make_zip(big_files))
        self.updater._source_zip = str(zpath2)
        with mock.patch.object(self.au, "MAX_UNCOMPRESSED_BYTES", 100):
            rc = self.updater.unpack_staged_zip(clean=False)
        self.assertNotEqual(rc, 0)
        self.assertIn("uncompressed size", self.updater.error_msg.lower())
        self.assertFalse((self.addon_root / "a.py").exists())
        self.assertEqual((self.addon_root / "__init__.py").read_text(), "# v1 init\n")


class JsonAndRedirectTests(UpdaterTestBase):
    def test_corrupt_json_recovers_with_defaults_and_atomic_file(self):
        self.updater.set_updater_json()
        jpath = Path(self.updater.get_json_path())
        jpath.write_text('{"last_check": broken-json', encoding="utf-8")

        data = self.updater.set_updater_json()
        for key in ("last_check", "backup_date", "update_ready", "ignore",
                    "just_restored", "just_updated", "version_text"):
            self.assertIn(key, data)
        reloaded = json.loads(jpath.read_text(encoding="utf-8"))
        self.assertEqual(reloaded["last_check"], "")
        self.assertFalse(list(jpath.parent.glob("*.tmp")))
        self.assertFalse(list(jpath.parent.glob(".updater_json_*")))

        # Partial valid JSON merges over defaults too.
        jpath.write_text(json.dumps({"ignore": True}), encoding="utf-8")
        self.updater._json_loaded = False
        data2 = self.updater.set_updater_json()
        self.assertTrue(data2["ignore"])
        self.assertEqual(data2["last_check"], "")

    def test_atomic_json_concurrent_writes_and_failed_replace_keeps_old_file(self):
        self.updater.set_updater_json()
        jpath = Path(self.updater.get_json_path())

        errors = []

        def writer(n):
            try:
                for i in range(20):
                    with self.updater._json_lock:
                        self.updater.json["backup_date"] = f"{n}-{i}"
                    self.updater.save_updater_json()
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(errors, [])
        loaded = json.loads(jpath.read_text(encoding="utf-8"))
        self.assertIn("backup_date", loaded)

        # os.replace failure must leave the previous valid file intact.
        before = jpath.read_text(encoding="utf-8")
        with mock.patch.object(os, "replace", side_effect=OSError("locked")):
            ok = self.updater.save_updater_json()
        self.assertFalse(ok)
        self.assertEqual(jpath.read_text(encoding="utf-8"), before)

    def test_last_check_parsing_handles_missing_dot_and_garbage(self):
        self.updater.set_updater_json()
        for bad in ("2026-01-02 10:20:30", "2026-01-02", "garbage", ""):
            self.updater._json["last_check"] = bad
            self.assertTrue(self.updater.past_interval_timestamp())

        # Recent valid ISO timestamp -> interval not reached yet.
        self.updater._json["last_check"] = str(datetime.now())
        self.assertFalse(self.updater.past_interval_timestamp())

    def test_jsondecode_error_uses_str_e_not_e_reason(self):
        with mock.patch.object(self.updater, "get_raw", return_value="<html>not json</html>"):
            result = self.updater.get_api("https://api.github.com/repos/x/y/tags")
        self.assertIsNone(result)
        self.assertEqual(self.updater.error, "API response has invalid JSON format")
        self.assertIsInstance(self.updater.error_msg, str)
        self.assertTrue(self.updater.error_msg)
        self.assertIn("Expecting value", self.updater.error_msg)

    def test_cross_origin_redirect_strips_tokens_but_same_origin_keeps(self):
        handler = self.au._HTTPSOnlyRedirectHandler()
        req = urllib.request.Request("https://gitlab.com/api/v4/projects/1/archive.zip")
        req.add_header("PRIVATE-TOKEN", "super-secret")
        req.add_header("Authorization", "Bearer super-secret")
        req.add_header("X-Custom", "keep-me")

        cross = handler.redirect_request(
            req, None, 302, "Found", {}, "https://cdn.other-host.example.com/a.zip")
        self.assertIsNotNone(cross)
        header_names = {k.lower() for k in cross.headers}
        self.assertNotIn("private-token", header_names)
        self.assertNotIn("authorization", header_names)
        self.assertIn("x-custom", header_names)

        same = handler.redirect_request(
            req, None, 302, "Found", {}, "https://gitlab.com/api/v4/projects/1/download")
        self.assertIsNotNone(same)
        self.assertIn("private-token", {k.lower() for k in same.headers})

        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(
                req, None, 302, "Found", {}, "http://gitlab.com/insecure.zip")


class AsyncAndOpsTests(UpdaterTestBase):
    def _load_ops(self):
        import importlib
        return importlib.import_module(f"{self.pkg_name}.addon_updater_ops")

    def test_register_overwrite_patterns_include_blend_and_license(self):
        ops = self._load_ops()
        self.addCleanup(ops.unregister)
        ops.register({"version": (1, 0, 0)})

        patterns = self.updater.overwrite_patterns
        self.assertIn("*.blend", patterns)
        self.assertIn("LICENSE", patterns)

        # Verify those patterns actually overwrite existing non-.py files.
        merger = self.tmp / "blend_license_src"
        merger.mkdir()
        (merger / "__init__.py").write_text("# v2 init\n")
        (merger / "assets.blend").write_bytes(b"new-blend")
        (merger / "LICENSE").write_text("new-license")
        (self.addon_root / "assets.blend").write_bytes(b"old-blend")
        (self.addon_root / "LICENSE").write_text("old-license")

        self.updater.overwrite_patterns = patterns
        rc = self.updater.deep_merge_directory(
            str(self.addon_root), str(merger), clean=False)
        self.assertEqual(rc, 0, self.updater.error_msg)
        self.assertEqual((self.addon_root / "assets.blend").read_bytes(), b"new-blend")
        self.assertEqual((self.addon_root / "LICENSE").read_text(), "new-license")

    def test_select_link_function_matches_addon_prefixed_zip_asset(self):
        ops = self._load_ops()
        tag = {
            "zipball_url": "https://example.invalid/source.zip",
            "assets": [
                {"name": "other_addon-1.2.3.zip",
                 "browser_download_url": "https://example.invalid/other.zip"},
                {"name": "checksums.txt",
                 "browser_download_url": "https://example.invalid/checksums.txt"},
                {"name": "demo-1.2.3.zip",
                 "browser_download_url": "https://example.invalid/demo.zip"},
            ],
        }
        self.assertEqual(ops.select_link_function(None, tag),
                         "https://example.invalid/demo.zip")

        # Falls back to zipball_url when no matching asset is attached.
        fallback_tag = {
            "zipball_url": "https://example.invalid/source.zip",
            "assets": [tag["assets"][0], {"name": "demo.zip",
                       "browser_download_url": "https://example.invalid/plain.zip"}],
        }
        self.assertEqual(ops.select_link_function(None, fallback_tag),
                         "https://example.invalid/source.zip")
        self.assertEqual(
            ops.select_link_function(None, {"zipball_url": tag["zipball_url"]}),
            tag["zipball_url"])

    def test_worker_never_calls_callback_or_touches_bpy_main_only_data(self):
        bpy_data_access_threads = []
        updater_obj = self.updater

        class GuardedData:
            def __getattr__(self, name):
                bpy_data_access_threads.append(threading.current_thread())
                raise AssertionError(f"bpy.data.{name} touched off main thread")

        self.bpy.data = GuardedData()
        finished = threading.Event()
        called_threads = []

        def fake_check(now=False):
            time.sleep(0.05)
            # Simulate a worker touching state without bpy.data.
            updater_obj._update_ready = True
            updater_obj._update_version = (2, 0, 0)
            updater_obj._update_link = "https://example.invalid/v2.zip"
            finished.set()

        with mock.patch.object(self.updater, "check_for_update", side_effect=fake_check):
            self.assertTrue(finished.is_set() is False)
            self.updater.check_for_update_now(callback=lambda ready: called_threads.append(
                (threading.current_thread(), ready)))

        # Let the background worker finish; timer has NOT run yet.
        deadline = time.time() + 2.0
        while not finished.is_set() and time.time() < deadline:
            time.sleep(0.01)
        # Wait on the actual thread reference captured from updater.
        check_thread = self.updater._check_thread
        if check_thread is not None:
            check_thread.join(timeout=2.0)
        time.sleep(0.1)
        self.assertEqual(called_threads, [], "callback fired from worker thread")

        # Run main-thread timers now.
        for _ in range(5):
            self.bpy.app.timers.tick()
        self.assertEqual(len(called_threads), 1)
        self.assertIs(called_threads[0][0], threading.main_thread())
        self.assertTrue(called_threads[0][1])
        self.assertEqual(bpy_data_access_threads, [])

    def test_run_update_async_downloads_off_ui_and_completes_on_main_timer(self):
        threads = {"download": None, "unpack": None, "reload": None, "cb": None}
        cb_args = []

        def fake_stage(url):
            threads["download"] = threading.current_thread()
            self.updater._source_zip = str(self.tmp / "never-read.zip")
            return True

        def fake_unpack(clean):
            threads["unpack"] = threading.current_thread()
            return 0

        def fake_reload():
            threads["reload"] = threading.current_thread()

        def cb(*args):
            threads["cb"] = threading.current_thread()
            cb_args.append(args)

        with mock.patch.object(self.updater, "stage_repository", side_effect=fake_stage), \
                mock.patch.object(self.updater, "unpack_staged_zip", side_effect=fake_unpack), \
                mock.patch.object(self.updater, "reload_addon", side_effect=fake_reload):
            self.updater._update_ready = True
            self.updater._update_link = "https://example.invalid/a.zip"
            self.assertTrue(self.updater.run_update_async(force=False, callback=cb))
            # Second concurrent run is refused.
            self.assertFalse(self.updater.run_update_async(force=False, callback=cb))
            self.updater._update_thread.join(timeout=3)
            self.assertEqual(cb_args, [])
            self.bpy.app.timers.tick()

        self.assertIsNot(threads["download"], threading.main_thread())
        self.assertIsNot(threads["unpack"], threading.main_thread())
        self.assertIs(threads["reload"], threading.main_thread())
        self.assertIs(threads["cb"], threading.main_thread())
        self.assertEqual(cb_args, [(self.updater._addon_package,)])

    def test_ops_auto_check_main_thread_timer_and_clean_unregister(self):
        ops = self._load_ops()
        settings = types.SimpleNamespace(
            auto_check_update=True,
            updater_interval_months=0, updater_interval_days=3,
            updater_interval_hours=1, updater_interval_minutes=5)
        self.bpy.context.preferences.addons[self.pkg_name] = types.SimpleNamespace(
            preferences=settings)

        # Block worker check on an event so unregister happens mid-check.
        worker_started = threading.Event()
        release_worker = threading.Event()
        worker_threads = []

        def slow_check_for_update(now=False):
            worker_threads.append(threading.current_thread())
            worker_started.set()
            release_worker.wait(timeout=5)
            self.updater._update_ready = True
            return (True, (9, 9, 9), "https://example.invalid/v9.zip")

        set_json_calls = []
        orig_set_json = self.updater.set_updater_json

        def spy_set_json():
            set_json_calls.append(threading.current_thread())
            return orig_set_json()

        with mock.patch.object(self.updater, "set_updater_json", side_effect=spy_set_json), \
                mock.patch.object(ops, "get_user_preferences", return_value=settings), \
                mock.patch.object(self.updater, "check_for_update", side_effect=slow_check_for_update):
            ops.register({"version": (1, 0, 0)})
            self.assertEqual(len(set_json_calls), 1, "state not loaded once in register()")
            self.assertTrue(self.bpy.app.timers.is_registered(ops._auto_check_timer))

            # Tick auto-check timer -> starts worker thread.
            self.bpy.app.timers.tick()
            self.assertTrue(worker_started.wait(timeout=2))
            self.assertIsNot(worker_threads[0], threading.main_thread())

            # Put popup handlers in handler lists multiple times.
            handlers = ops._update_handlers()
            handlers.extend([ops.updater_run_install_popup_handler,
                             ops.updater_run_install_popup_handler,
                             ops.updater_run_success_popup_handler])
            self.bpy.app.handlers.load_post.append(ops.updater_run_install_popup_handler)

            # Preferences draw while async running must NOT re-read JSON.
            layout = FakeLayout()
            fake_self = types.SimpleNamespace(layout=layout)
            ops.update_settings_ui(fake_self, self.bpy.context)
            self.assertEqual(len(set_json_calls), 1, "Preferences.draw() reloaded state")

            ops.unregister()

            # Timer and handlers all removed idempotently.
            self.assertFalse(self.bpy.app.timers.is_registered(ops._auto_check_timer))
            self.assertFalse(self.bpy.app.timers.is_registered(self.updater._timer_callback))
            self.assertNotIn(ops.updater_run_install_popup_handler, handlers)
            self.assertNotIn(ops.updater_run_success_popup_handler, handlers)
            self.assertNotIn(ops.updater_run_install_popup_handler,
                             self.bpy.app.handlers.load_post)

            # Even after worker finishes, timer never fires and no popup handlers added.
            release_worker.set()
            for t in threading.enumerate():
                if t is not threading.main_thread() and t.daemon:
                    t.join(timeout=2)
            self.bpy.app.timers.tick()
            self.assertEqual(ops._update_handlers().count(ops.updater_run_install_popup_handler), 0)
            self.assertEqual(len(self.bpy.utils._unregistered), len(ops.classes))

        # Calling unregister a second time must also be safe (guarded classes),
        # and even if every unregister_class raises, all classes are attempted.
        attempted = []

        def raising_unreg(cls):
            attempted.append(cls)
            raise RuntimeError(f"cannot unregister {cls}")

        with mock.patch.object(self.bpy.utils, "unregister_class", side_effect=raising_unreg):
            ops.unregister()
        self.assertEqual(len(attempted), len(ops.classes))

    def test_ui_refresh_only_runs_on_main_thread_via_timer_and_last_check_ui_guards(self):
        ops = self._load_ops()
        redraw_threads = []
        area = types.SimpleNamespace(tag_redraw=lambda: redraw_threads.append(threading.current_thread()))
        window = types.SimpleNamespace(screen=types.SimpleNamespace(areas=[area]))
        self.bpy.data = types.SimpleNamespace(
            window_managers=[types.SimpleNamespace(windows=[window])])

        finished = threading.Event()

        def fake_check(now=False):
            time.sleep(0.03)
            self.updater._update_ready = False
            finished.set()

        with mock.patch.object(self.updater, "check_for_update", side_effect=fake_check):
            self.updater.check_for_update_now(callback=ops.ui_refresh)
        thread = self.updater._check_thread
        if thread:
            thread.join(timeout=2)
        self.assertEqual(redraw_threads, [])
        self.bpy.app.timers.tick()
        self.assertEqual(redraw_threads, [threading.main_thread()])

        # last_check without '.' must not raise in condensed UI.
        settings = types.SimpleNamespace(
            auto_check_update=True, updater_interval_months=0, updater_interval_days=7,
            updater_interval_hours=0, updater_interval_minutes=0)
        self.updater._json["last_check"] = "2026-01-01 12:00:00"
        self.updater.json["last_check"] = "2026-01-01 12:00:00"
        with mock.patch.object(ops, "get_user_preferences", return_value=settings):
            ops.update_settings_ui_condensed(types.SimpleNamespace(layout=FakeLayout()), self.bpy.context)
            ops.update_settings_ui(types.SimpleNamespace(layout=FakeLayout()), self.bpy.context)
            self.updater.json["last_check"] = "not-a-date"
            ops.update_settings_ui(types.SimpleNamespace(layout=FakeLayout()), self.bpy.context)


class AutoLoadAndHumanizeTests(unittest.TestCase):
    def test_auto_load_unregister_guards_each_step(self):
        import importlib.util
        order = []
        fake_bpy = types.ModuleType("bpy")
        fake_bpy.app = types.SimpleNamespace(version=(4, 5, 0))

        def unreg_cls(cls):
            order.append(("cls", cls.__name__))
            if cls.__name__ == "B":
                raise RuntimeError("B already unregistered")

        fake_bpy.utils = types.SimpleNamespace(unregister_class=unreg_cls)
        with mock.patch.dict(sys.modules, {"bpy": fake_bpy}):
            spec = importlib.util.spec_from_file_location("guarded_auto_load", KIT / "runtime" / "auto_load.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

        class A:
            pass

        class B:
            pass

        def mod(name, raises=False):
            def hook():
                order.append(("mod", name))
                if raises:
                    raise RuntimeError(f"{name} unregister failed")
            return types.SimpleNamespace(__name__=name, unregister=hook)

        module.ordered_classes = [A, B]
        module.modules = [mod("first"), mod("second", raises=True)]
        module.unregister()  # must not raise
        self.assertEqual(order, [
            ("mod", "second"), ("mod", "first"), ("cls", "B"), ("cls", "A")
        ])

    def test_vendored_humanize_has_no_stale_humanize_lazy_modules(self):
        import importlib
        vendor_root = str(UPDATER_DIR)
        pkg_name = "kit_humanize_vendor_test"
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [vendor_root]
        sys.modules[pkg_name] = pkg
        try:
            for name in ("__init__.py", "time.py", "filesize.py"):
                text = (UPDATER_DIR / "vendor" / "humanize" / name).read_text()
                self.assertNotIn("__lazy_modules__", text, name)
            time_mod = importlib.import_module(f"{pkg_name}.vendor.humanize.time")
            self.assertTrue(hasattr(time_mod, "naturaldelta"))
        finally:
            for key in list(sys.modules):
                if key == pkg_name or key.startswith(pkg_name + "."):
                    del sys.modules[key]


if __name__ == "__main__":
    unittest.main()
