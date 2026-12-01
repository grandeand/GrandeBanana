"""Tests for gemini_web_api.py against a stand-in gemini_webapi package: no network, no Chrome, temp jars only.

The real library is not needed, and is not used when it is installed: each test puts a stand-in into sys.modules
(and takes it out again afterwards). Its client signs in the way the test sets: AVAILABLE, a guest (UNAUTHENTICATED),
or an exception from init. The jar folder is a temp dir. Every cookie value here is made up.
"""
import asyncio
import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import gemini_web_api as api  # noqa: E402


# The library's exceptions, as gemini_web_api imports them from gemini_webapi.exceptions.
AuthError = type("AuthError", (Exception,), {})
TemporarilyBlockedError = type("TemporarilyBlockedError", (Exception,), {})
UsageLimitExceededError = type("UsageLimitExceededError", (Exception,), {})


def cookie(name, value, domain=".google.com", path="/"):
    """A cookie as a session's jar yields it: an object with a name, a value, a domain and a path."""
    return types.SimpleNamespace(name=name, value=value, domain=domain, path=path)


SIGNED_IN = [
    {"name": "__Secure-1PSID", "value": "signed-in-1", "domain": ".google.com", "path": "/"},
    {"name": "__Secure-1PSIDTS", "value": "signed-in-ts-1", "domain": ".google.com", "path": "/"},
    {"name": "NID", "value": "signed-in-nid-1", "domain": ".google.com", "path": "/"},
]
GUEST_SESSION = [cookie("__Secure-1PSID", "guest-1"), cookie("__Secure-1PSIDTS", "guest-ts-1")]
OLD_MTIME = 1_600_000_000  # stored jars get this mtime, so any rewrite of them shows


class FakeCookies:
    def __init__(self):
        self.calls = []

    def set(self, name, value, domain=None, path=None):
        self.calls.append((name, value, domain, path))


class FakeLibrary:
    """How the fake gemini_webapi behaves (set per test) and what it was asked to do."""

    def __init__(self):
        self.status = "AVAILABLE"  # account_status.name after init
        self.init_error = None  # raised by init instead of signing in
        self.generate_error = RuntimeError("no drawing in these tests")  # raised by generate_content
        self.rotate_result, self.rotate_error = "signed-in-ts-rotated", None
        self.session = []  # what client._live_client.cookies.jar holds after init
        self.clients, self.rotations, self.prompts = [], [], []
        self.cache_seen = []  # the library cache files init found in GEMINI_COOKIE_PATH

    def modules(self):
        lib = self

        class GeminiClient:
            def __init__(self, secure_1psid, secure_1psidts=None):
                self.psid, self.psidts = secure_1psid, secure_1psidts
                self._cookies, self._live_client = FakeCookies(), None
                self.account_status, self.init_kwargs, self.closed = None, None, False
                lib.clients.append(self)

            async def init(self, **kwargs):
                self.init_kwargs = kwargs
                cache = os.environ.get("GEMINI_COOKIE_PATH")
                lib.cache_seen.append(sorted(os.listdir(cache)) if cache and os.path.isdir(cache) else None)
                if lib.init_error:
                    raise lib.init_error
                self.account_status = types.SimpleNamespace(name=lib.status)
                self._live_client = types.SimpleNamespace(cookies=types.SimpleNamespace(jar=list(lib.session)))

            async def generate_content(self, prompt, files=None, temporary=False):
                lib.prompts.append((prompt, temporary))
                raise lib.generate_error

            async def close(self):
                """Like the library: a session that signed in leaves its cookies in the cache folder."""
                self.closed = True
                cache = os.environ.get("GEMINI_COOKIE_PATH")
                if cache and self.account_status and self.account_status.name != "UNAUTHENTICATED":
                    with open(os.path.join(cache, f".cached_cookies_{self.psid}.json"), "w", encoding="utf-8") as handle:
                        handle.write("[]")

        async def rotate_1psidts(live_client):
            lib.rotations.append(live_client)
            if lib.rotate_error:
                raise lib.rotate_error
            return lib.rotate_result

        def module(name, **attrs):
            mod = types.ModuleType(name)
            mod.__dict__.update(attrs)
            return mod

        exceptions = module("gemini_webapi.exceptions", AuthError=AuthError, UsageLimitExceededError=UsageLimitExceededError,
                            TemporarilyBlockedError=TemporarilyBlockedError)
        rotate = module("gemini_webapi.utils.rotate_1psidts", rotate_1psidts=rotate_1psidts)
        utils = module("gemini_webapi.utils", __path__=[], rotate_1psidts=rotate)
        client = module("gemini_webapi.client", Field=types.SimpleNamespace(GENERATED_IMAGES="generated_images"),
                        get_rich_content_field=lambda candidate, field, *rest: None,
                        get_nested_value=lambda data, path, default=None: default)
        root = module("gemini_webapi", __path__=[], GeminiClient=GeminiClient, exceptions=exceptions, utils=utils, client=client)
        return {mod.__name__: mod for mod in (root, exceptions, utils, rotate, client)}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="gemini-web-api-test-")
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        for patcher in (mock.patch.object(api, "STATE_DIR", self.dir), mock.patch.dict(os.environ)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.lib = FakeLibrary()
        modules = self.lib.modules()
        saved = {name: sys.modules.get(name) for name in modules}
        sys.modules.update(modules)
        self.addCleanup(self.restore_modules, saved)

    @staticmethod
    def restore_modules(saved):
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old

    def write_jar(self, cookies, rotated=0.0):
        """Store a jar for the profile "acct" and return its snapshot."""
        path = api.jar_file("acct")
        os.makedirs(os.path.dirname(path), mode=0o700)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"cookies": cookies, "rotated": rotated}, handle)
        os.chmod(path, 0o600)
        os.utime(path, (OLD_MTIME, OLD_MTIME))
        return self.snapshot()

    def snapshot(self):
        """The jar's bytes and mtime, and what else is in its folder."""
        path = api.jar_file("acct")
        with open(path, "rb") as handle:
            return handle.read(), os.stat(path).st_mtime_ns, sorted(os.listdir(os.path.dirname(path)))

    def stored(self):
        with open(api.jar_file("acct"), encoding="utf-8") as handle:
            return json.load(handle)

    def client(self):
        self.assertEqual(len(self.lib.clients), 1)
        return self.lib.clients[0]

    def assert_has(self, result, **expected):
        self.assertEqual({key: result.get(key) for key in expected}, expected, result)

    def assert_jar_kept(self, before):
        self.assertEqual(self.snapshot(), before, "the stored jar was rewritten")


class JarTests(Case):
    def test_load_jar_missing_or_broken_is_empty(self):
        self.assertEqual(api.load_jar("acct"), ([], 0.0))
        os.makedirs(os.path.dirname(api.jar_file("acct")))
        with open(api.jar_file("acct"), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertEqual(api.load_jar("acct"), ([], 0.0))

    def test_save_jar_writes_0600_and_loads_back(self):
        api.save_jar("acct", SIGNED_IN, 123.5)
        path = api.jar_file("acct")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
        self.assertEqual(api.load_jar("acct"), (SIGNED_IN, 123.5))
        self.assertEqual(os.listdir(os.path.dirname(path)), ["cookies.json"])

    def test_save_jar_replaces_from_a_full_0600_temp_file(self):
        self.write_jar(SIGNED_IN)
        seen, real_replace = [], os.replace

        def replace(src, dst):
            with open(src, encoding="utf-8") as handle:
                seen.append((src, dst, stat.S_IMODE(os.stat(src).st_mode), json.load(handle)["cookies"]))
            real_replace(src, dst)

        new = [dict(SIGNED_IN[0], value="signed-in-2")]
        with mock.patch.object(os, "replace", replace):
            api.save_jar("acct", new, 1.0)
        [(src, dst, mode, cookies)] = seen
        self.assertEqual(dst, api.jar_file("acct"))
        self.assertEqual(os.path.dirname(src), os.path.dirname(dst))
        self.assertEqual((mode, cookies), (0o600, new))

    def test_failed_save_leaves_the_old_jar(self):
        before = self.write_jar(SIGNED_IN)
        with self.assertRaises(TypeError):
            api.save_jar("acct", [{"name": "x", "value": object()}], 1.0)
        self.assert_jar_kept(before)  # bytes, mtime, and no half-written temp file beside it

    def test_only_google_and_its_subdomains_count_as_google(self):
        for domain in ("google.com", ".google.com", "accounts.google.com", ".Gemini.Google.com"):
            self.assertTrue(api.is_google(domain), domain)
        for domain in ("notgoogle.com", ".google.com.example.org", "example.org", "", None):
            self.assertFalse(api.is_google(domain), domain)
        self.assertEqual(api.merged([], [cookie("SID", "elsewhere-1", domain=".notgoogle.com")]), [])

    def test_merged_overlays_session_values_by_name_domain_path(self):
        old = SIGNED_IN + [{"name": "NID", "value": "accounts-nid-1", "domain": "accounts.google.com", "path": "/"}]
        session = [cookie("__Secure-1PSIDTS", "signed-in-ts-2"),
                   cookie("NID", "accounts-nid-2", domain="accounts.google.com"),
                   cookie("SIDCC", "signed-in-sidcc-1", path=None),
                   cookie("__Secure-1PSID", "elsewhere-1", domain="example.org"),
                   cookie("NID", "nodomain-1", domain=None)]
        out = api.merged(old, session)
        values = {(c["name"], c["domain"], c["path"]): c["value"] for c in out}
        self.assertEqual(len(out), len(values))
        self.assertEqual(values, {
            ("__Secure-1PSID", ".google.com", "/"): "signed-in-1",
            ("__Secure-1PSIDTS", ".google.com", "/"): "signed-in-ts-2",
            ("NID", ".google.com", "/"): "signed-in-nid-1",
            ("NID", "accounts.google.com", "/"): "accounts-nid-2",
            ("SIDCC", ".google.com", "/"): "signed-in-sidcc-1",
        })
        self.assertEqual(SIGNED_IN[1]["value"], "signed-in-ts-1")  # the stored list itself is not changed


class ProbeTests(Case):
    def probe(self):
        return asyncio.run(api.probe("acct"))

    def assert_read_only(self, before):
        self.assert_jar_kept(before)
        self.assertEqual(self.lib.rotations, [])
        self.assertTrue(self.client().closed)
        self.assertIs(self.client().init_kwargs["auto_refresh"], False)  # no background rotation either

    def test_no_jar(self):
        self.assert_has(self.probe(), ok=False, status="NO_COOKIES")
        self.assertEqual(self.lib.clients, [])
        self.assertFalse(os.path.exists(api.jar_file("acct")))

    def test_available(self):
        before = self.write_jar(SIGNED_IN)
        self.lib.session = [cookie("__Secure-1PSIDTS", "signed-in-ts-2")]
        self.assertEqual(self.probe(), {"ok": True, "status": "AVAILABLE"})
        self.assert_read_only(before)
        self.assertEqual((self.client().psid, self.client().psidts), ("signed-in-1", "signed-in-ts-1"))
        self.assertEqual(self.client()._cookies.calls, [(c["name"], c["value"], c["domain"], c["path"]) for c in SIGNED_IN])

    def test_reads_the_library_cache_without_touching_it(self):
        self.write_jar(SIGNED_IN)
        cache = os.path.join(self.dir, "acct", ".cached_cookies_signed-in-1.json")
        with open(cache, "w", encoding="utf-8") as handle:
            handle.write('[{"stored": "earlier"}]')
        os.utime(cache, (OLD_MTIME, OLD_MTIME))
        before = self.snapshot(), os.stat(cache).st_mtime_ns
        self.assertEqual(self.probe(), {"ok": True, "status": "AVAILABLE"})
        self.assertEqual(self.lib.cache_seen, [[".cached_cookies_signed-in-1.json"]])  # the probe saw a copy
        self.assertEqual((self.snapshot(), os.stat(cache).st_mtime_ns), before)
        with open(cache, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), '[{"stored": "earlier"}]')
        self.assertFalse(os.path.exists(os.environ["GEMINI_COOKIE_PATH"]))  # the scratch copy is gone

    def test_guest(self):
        before = self.write_jar(SIGNED_IN)
        self.lib.status, self.lib.session = "UNAUTHENTICATED", GUEST_SESSION
        self.assert_has(self.probe(), ok=False, status="UNAUTHENTICATED")
        self.assert_read_only(before)

    def test_auth_error(self):
        before = self.write_jar(SIGNED_IN)
        self.lib.init_error = AuthError("refused")
        self.assert_has(self.probe(), ok=False, status="AUTH_ERROR")
        self.assert_read_only(before)

    def test_other_init_error(self):
        before = self.write_jar(SIGNED_IN)
        self.lib.init_error = RuntimeError("page changed")
        self.assert_has(self.probe(), ok=False, status="INIT_ERROR")
        self.assert_read_only(before)


class CheckTests(Case):
    def check(self):
        return asyncio.run(api.check("acct"))

    def test_guest_session_never_replaces_the_jar(self):
        before = self.write_jar(SIGNED_IN)
        self.lib.status, self.lib.session = "UNAUTHENTICATED", GUEST_SESSION
        self.assert_has(self.check(), ok=False, need_cookies=True, status="UNAUTHENTICATED")
        self.assert_jar_kept(before)
        self.assertEqual(self.lib.rotations, [])
        self.assertTrue(self.client().closed)

    def test_available_rotates_and_saves_the_merged_jar(self):
        self.write_jar(SIGNED_IN, rotated=5.0)
        self.lib.session = [cookie("__Secure-1PSIDTS", "signed-in-ts-2"), cookie("SIDCC", "signed-in-sidcc-1"),
                            cookie("TRACK", "elsewhere-1", domain="example.org")]
        start = time.time()
        self.assertEqual(self.check(), {"ok": True, "status": "AVAILABLE", "rotation": "ok"})
        self.assertEqual(self.lib.rotations, [self.client()._live_client])
        jar = self.stored()
        self.assertEqual({c["name"]: c["value"] for c in jar["cookies"]}, {
            "__Secure-1PSID": "signed-in-1", "__Secure-1PSIDTS": "signed-in-ts-2",
            "NID": "signed-in-nid-1", "SIDCC": "signed-in-sidcc-1"})
        self.assertGreaterEqual(jar["rotated"], start)
        self.assertEqual(stat.S_IMODE(os.stat(api.jar_file("acct")).st_mode), 0o600)
        self.assertTrue(self.client().closed)

    def test_failed_rotation_still_saves_and_keeps_the_old_stamp(self):
        self.write_jar(SIGNED_IN, rotated=5.0)
        self.lib.rotate_error = RuntimeError("rotate refused")
        self.lib.session = [cookie("__Secure-1PSIDTS", "signed-in-ts-2")]
        self.assertEqual(self.check(), {"ok": True, "status": "AVAILABLE", "rotation": "RuntimeError"})
        jar = self.stored()
        self.assertEqual(jar["rotated"], 5.0)
        self.assertIn({"name": "__Secure-1PSIDTS", "value": "signed-in-ts-2", "domain": ".google.com", "path": "/"},
                      jar["cookies"])

    def test_init_error(self):
        before = self.write_jar(SIGNED_IN)
        self.lib.init_error = RuntimeError("400 hang")
        self.assert_has(self.check(), ok=False, need_cookies=True, status="INIT_ERROR")
        self.assert_jar_kept(before)
        self.assertTrue(self.client().closed)


class DrawTests(Case):
    def draw(self):
        return asyncio.run(api.draw("acct", "a cat", os.path.join(self.dir, "out.jpg"), tries=2, budget=120))

    def assert_signed_out(self, before, **expected):
        self.assert_has(self.draw(), ok=False, need_cookies=True, **expected)
        self.assert_jar_kept(before)
        self.assertEqual((self.lib.rotations, self.lib.prompts), ([], []))
        self.assertTrue(self.client().closed)

    def test_no_jar(self):
        self.assert_has(self.draw(), ok=False, need_cookies=True, status="NO_COOKIES")
        self.assertEqual(self.lib.clients, [])

    def test_guest_after_init_never_replaces_the_jar(self):
        before = self.write_jar(SIGNED_IN)
        self.lib.status, self.lib.session = "UNAUTHENTICATED", GUEST_SESSION
        self.assert_signed_out(before, status="UNAUTHENTICATED")

    def test_auth_error(self):
        before = self.write_jar(SIGNED_IN)
        self.lib.init_error = AuthError("refused")
        self.assert_signed_out(before, status="AUTH_ERROR")

    def test_init_error(self):
        before = self.write_jar(SIGNED_IN)
        self.lib.init_error = RuntimeError("400 hang")
        self.assert_signed_out(before, status="INIT_ERROR", broken=True)

    def test_limit_on_a_signed_in_session_saves_the_jar(self):
        recent = time.time()
        self.write_jar(SIGNED_IN, rotated=recent)
        self.lib.generate_error = UsageLimitExceededError("daily limit")
        self.lib.session = [cookie("__Secure-1PSIDTS", "signed-in-ts-2")]
        result = self.draw()
        self.assert_has(result, ok=False, limit=True, tries=1, log=["limit"])
        self.assertEqual(self.lib.prompts, [("a cat", True)])  # one ask, in a temporary chat
        self.assertEqual(self.lib.rotations, [])  # the jar was rotated moments ago
        jar = self.stored()
        self.assertEqual({c["name"]: c["value"] for c in jar["cookies"]},
                         {"__Secure-1PSID": "signed-in-1", "__Secure-1PSIDTS": "signed-in-ts-2", "NID": "signed-in-nid-1"})
        self.assertEqual(jar["rotated"], recent)
        self.assertEqual(stat.S_IMODE(os.stat(api.jar_file("acct")).st_mode), 0o600)
        self.assertTrue(self.client().closed)


class MainTests(Case):
    def run_main(self, *argv):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["gemini_web_api.py", *argv]), contextlib.redirect_stdout(out):
            self.assertIsNone(api.main())
        return out.getvalue().splitlines()

    def test_probe_prints_one_json_line(self):
        before = self.write_jar(SIGNED_IN)
        lines = self.run_main("--probe", "acct")
        self.assertEqual(len(lines), 1, lines)
        self.assertEqual(json.loads(lines[0]), {"ok": True, "status": "AVAILABLE"})
        self.assert_jar_kept(before)

    def test_probe_without_jar_prints_one_json_line(self):
        lines = self.run_main("--probe", "acct")
        self.assertEqual(len(lines), 1, lines)
        self.assert_has(json.loads(lines[0]), ok=False, status="NO_COOKIES")


if __name__ == "__main__":
    unittest.main()
