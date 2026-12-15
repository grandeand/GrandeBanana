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
        # What generate_content does call by call, before it falls back to generate_error: an exception to raise, a
        # number of seconds to hang, or (text, images) to answer with.
        self.answers = []
        self.rotate_result, self.rotate_error = "signed-in-ts-rotated", None
        self.session = []  # what client._live_client.cookies.jar holds after init
        self.clients, self.rotations, self.prompts, self.files = [], [], [], []
        self.models = []  # the model each generate_content was asked for (None: the account's default)
        self.registry = {"karbon": "gemini-karbon", "neon": "gemini-neon"}  # what _resolve_model_by_name knows
        self.cache_seen = []  # the library cache files init found in GEMINI_COOKIE_PATH
        self.usage, self.model_list = None, None  # what usage_info and list_models give (None: no such attribute)
        self.tail = 0  # seconds the stream stays open after the answer says it is complete (Karbon, 12 Dec 2026)
        self.complete_flag = True  # whether the answer's candidate says it is complete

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

            async def generate_content(self, prompt, files=None, temporary=False, model=None):
                lib.prompts.append((prompt, temporary))
                lib.files.append(files)
                lib.models.append(model)
                if model is not None and model not in lib.registry:
                    raise ValueError(f"Unknown model name: '{model}'. Available registered models: gemini-karbon")
                step = lib.answers.pop(0) if lib.answers else lib.generate_error
                if isinstance(step, (int, float)):
                    await asyncio.sleep(step)
                    step = RuntimeError("answered after its time")
                if isinstance(step, BaseException):
                    raise step
                return types.SimpleNamespace(text=step[0], images=step[1])

            async def generate_content_stream(self, prompt, files=None, temporary=False, model=None):
                """Like the library's: half the answer, then the whole one (its candidate marked complete), then the
                stream stays open for lib.tail seconds before it ends."""
                response = await self.generate_content(prompt, files=files, temporary=temporary, model=model)
                text = response.text or ""
                if len(text) > 1:
                    self._parse_candidate([None] * 8 + [[1]])
                    yield types.SimpleNamespace(text=text[: len(text) // 2], text_delta=text[: len(text) // 2])
                self._parse_candidate([None] * 8 + [[2 if lib.complete_flag else 1]])
                yield types.SimpleNamespace(text=text, text_delta=text[len(text) // 2:] if len(text) > 1 else text)
                if lib.tail:
                    await asyncio.sleep(lib.tail)
                    yield types.SimpleNamespace(text=text, text_delta="")

            def _parse_candidate(self, candidate_data, *args):
                return None

            def _resolve_model_by_name(self, name):
                return types.SimpleNamespace(model_name=lib.registry[name])

            @property
            def usage_info(self):
                if lib.usage is None:
                    raise AttributeError("usage_info")
                return lib.usage

            def list_models(self):
                if lib.model_list is None:
                    raise AttributeError("list_models")
                return [types.SimpleNamespace(model_name=name) for name in lib.model_list]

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

    def test_the_library_gets_an_empty_cache_folder_and_the_jar_folder_is_left_alone(self):
        """The library names its cache file after the value of __Secure-1PSID: it gets a folder of its own, and a
        file an earlier version left beside the jar is neither read nor touched by a check that only reads."""
        self.write_jar(SIGNED_IN)
        cache = os.path.join(self.dir, "acct", ".cached_cookies_signed-in-1.json")
        with open(cache, "w", encoding="utf-8") as handle:
            handle.write('[{"stored": "earlier"}]')
        os.utime(cache, (OLD_MTIME, OLD_MTIME))
        before = self.snapshot(), os.stat(cache).st_mtime_ns
        self.assertEqual(self.probe(), {"ok": True, "status": "AVAILABLE"})
        self.assertEqual(self.lib.cache_seen, [[]])  # an empty folder, not the jar's
        self.assertEqual((self.snapshot(), os.stat(cache).st_mtime_ns), before)
        self.assertFalse(os.path.exists(os.environ["GEMINI_COOKIE_PATH"]))  # and it is gone again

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

    def test_no_file_named_after_the_cookie_stays_beside_the_jar(self):
        self.write_jar(SIGNED_IN)
        legacy = os.path.join(self.dir, "acct", ".cached_cookies_signed-in-1.json")
        with open(legacy, "w", encoding="utf-8") as handle:
            handle.write("[]")
        self.assert_has(self.check(), ok=True)
        self.assertEqual(self.lib.cache_seen, [[]])  # the library's cache folder was an empty one of its own
        self.assertEqual(sorted(os.listdir(os.path.join(self.dir, "acct"))), ["cookies.json"])  # the old file is gone
        self.assertNotIn("GEMINI_COOKIE_PATH", os.environ)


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


class AttemptTests(Case):
    """What a request does when Gemini does not draw: asked again in a fresh session, and told apart."""
    NOTICE = "Sorry, something went wrong. Please try your request again."

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(api, "PAUSES", (0, 0, 0))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.out = os.path.join(self.dir, "out.jpg")

    def draw(self, tries=3, budget=120, files=()):
        return asyncio.run(api.draw("acct", "a cat", self.out, tries=tries, budget=budget, files=files))

    def test_the_error_notice_is_transient_and_asked_again_in_a_fresh_session(self):
        self.lib.answers = [(self.NOTICE, []), ("I encountered an error doing what you asked. Could you try again?", []),
                            ("I seem to be encountering an error. Can I try something else for you?", [])]
        result = self.draw()
        self.assert_has(result, ok=False, transient=True, tries=3, why="I seem to be encountering an error. Can I try something else for you?")
        self.assertNotIn("refused", result)
        self.assertEqual(len(self.lib.clients), 3)  # a sign-in of its own each time
        self.assertTrue(all(client.closed for client in self.lib.clients))
        self.assertEqual(self.lib.prompts, [("a cat", True)] * 3)  # always a temporary chat

    def test_an_empty_answer_is_transient(self):
        self.lib.answers = [("", [])]
        self.assert_has(self.draw(tries=1), ok=False, transient=True, why="no picture", log=["no picture"])

    def test_anything_else_gemini_says_is_a_refusal(self):
        self.lib.answers = [("I can't create images of real people.", [])] * 2
        result = self.draw(tries=2)
        self.assert_has(result, ok=False, refused=True, tries=2)
        self.assertNotIn("transient", result)

    def test_a_limit_notice_ends_at_once(self):
        self.lib.answers = [("I can create more images as soon as your limit resets. Check your usage in Settings.", []), (self.NOTICE, [])]
        self.assert_has(self.draw(), ok=False, limit=True, tries=1)
        self.assertEqual(len(self.lib.clients), 1)

    def test_a_hang_is_cut_off_and_asked_again(self):
        self.lib.answers = [30, RuntimeError("stream closed")]
        started = time.time()
        with mock.patch.object(api, "ATTEMPT_SECONDS", 0.3):
            result = self.draw(tries=2)
        self.assertLess(time.time() - started, 10)
        self.assert_has(result, ok=False, broken=True, tries=2, log=["hang", "error"])
        self.assertIn("generate: RuntimeError stream closed", result["why"])
        self.assertEqual(len(self.lib.clients), 2)

    def test_with_hang_tries_the_first_hang_ends_the_attempts(self):
        self.lib.answers = [30, (self.NOTICE, [])]
        with mock.patch.object(api, "ATTEMPT_SECONDS", 0.3):
            result = asyncio.run(api.draw("acct", "a cat", self.out, tries=3, budget=120, hang_tries=1))
        self.assert_has(result, ok=False, broken=True, tries=1, log=["hang"])
        self.lib.answers = [(self.NOTICE, []), (self.NOTICE, []), 30]  # error notices are still asked again
        with mock.patch.object(api, "ATTEMPT_SECONDS", 0.3):
            result = asyncio.run(api.draw("acct", "a cat", self.out, tries=3, budget=120, hang_tries=1))
        self.assert_has(result, ok=False, broken=True, tries=3)

    def test_a_sign_in_that_does_not_answer_in_time_is_broken_and_not_a_lost_sign_in(self):
        """Slow is not signed out: asking for fresh cookies would open the profile's Chrome for nothing."""
        async def slow_init(self, **kwargs):
            await asyncio.sleep(30)

        real_wait_for = asyncio.wait_for  # the sign-in's own limit is 90 s; here it is cut to a moment
        with mock.patch.object(sys.modules["gemini_webapi"].GeminiClient, "init", slow_init), \
                mock.patch.object(api.asyncio, "wait_for", lambda coro, limit: real_wait_for(coro, 0.2)):
            result = self.draw(tries=1, budget=60)
        self.assert_has(result, ok=False, broken=True, status="INIT_ERROR", log=["init hang"])
        self.assertNotIn("need_cookies", result)

    def test_input_pictures_get_the_longer_limit(self):
        self.lib.answers = [0.6, 0.6]
        with mock.patch.object(api, "ATTEMPT_SECONDS", 0.2), mock.patch.object(api, "ATTEMPT_SECONDS_FILES", 0.4):
            self.assertIn("no answer in", self.draw(tries=1)["why"])
            self.assertIn("no answer in", self.draw(tries=1, files=["/tmp/ref.jpg"])["why"])
        self.assertEqual(self.lib.files, [None, ["/tmp/ref.jpg"]])

    def test_no_new_attempt_without_time_for_it(self):
        self.lib.answers = [(self.NOTICE, [])] * 3
        with mock.patch.object(api, "PAUSES", (5, 5, 5)):
            result = self.draw(tries=3, budget=22)  # the pause and 20 s for an attempt no longer fit
        self.assert_has(result, ok=False, transient=True, tries=1, why=self.NOTICE)
        self.assertEqual(len(self.lib.clients), 1)

    def test_no_time_at_all(self):
        self.assert_has(self.draw(budget=5), ok=False, why="no time left", tries=0)
        self.assertEqual(self.lib.clients, [])

    def test_a_picture_after_two_error_notices(self):
        picture = types.SimpleNamespace(image_id="img-1")
        self.lib.answers = [(self.NOTICE, []), (self.NOTICE, []), ("", [picture])]

        async def full(client, image):
            return b"\xff\xd8\xff full size"

        def sips(args, **kwargs):  # stands in for /usr/bin/sips: source -> out
            if args[0] == "/usr/bin/sips":
                with open(args[-3], "rb") as source, open(args[-1], "wb") as out:
                    out.write(source.read())
            return types.SimpleNamespace(returncode=0)

        with mock.patch.object(api, "full_size", full), mock.patch.object(api.subprocess, "run", sips):
            result = self.draw()
        self.assert_has(result, ok=True, full=True, tries=3, log=[self.NOTICE[:40], self.NOTICE[:40], "ok"])
        with open(self.out, "rb") as handle:
            self.assertEqual(handle.read(), b"\xff\xd8\xff full size")

    def test_the_jar_folder_holds_only_the_jar_afterwards(self):
        legacy = os.path.join(self.dir, "acct", ".cached_cookies_signed-in-1.json")
        with open(legacy, "w", encoding="utf-8") as handle:
            handle.write("[]")
        self.lib.answers = [(self.NOTICE, [])] * 2
        self.draw(tries=2)
        self.assertEqual(self.lib.cache_seen, [[], [".cached_cookies_signed-in-1.json"]])  # the call's own folder, twice
        self.assertEqual(sorted(os.listdir(os.path.join(self.dir, "acct"))), ["cookies.json"])
        self.assertNotIn("GEMINI_COOKIE_PATH", os.environ)

    def test_answer_kinds(self):
        for text, kind in (("", "transient"), (self.NOTICE, "transient"), ("Bir hata oluştu, tekrar dener misin?", "transient"),
                           ("I encountered an error doing what you asked. Could you try again?", "transient"),
                           ("You've reached your daily limit.", "limit"), ("I can't help with that request.", "refused"),
                           ("Here is a description of a cat instead.", "refused")):
            with self.subTest(text):
                self.assertEqual(api.answer_kind(text), kind)


class ClientTests(Case):
    """new_client: the released library takes the two sign-in cookies, upstream PR 384 one jar."""

    def test_released_form_gets_both_values_and_the_whole_jar(self):
        client = api.new_client(SIGNED_IN)
        self.assertEqual((client.psid, client.psidts), ("signed-in-1", "signed-in-ts-1"))
        self.assertEqual(client._cookies.calls, [(c["name"], c["value"], c["domain"], c["path"]) for c in SIGNED_IN])

    def test_one_argument_form_gets_a_jar_with_each_cookie_on_its_own_domain(self):
        made = []

        class Jar(FakeCookies):
            pass

        class GeminiClient:
            def __init__(self, cookies=None, proxy=None, **kwargs):
                made.append((cookies, proxy))

        requests = types.ModuleType("curl_cffi.requests")
        requests.Cookies = Jar
        root = types.ModuleType("curl_cffi")
        root.requests = requests
        cookies = SIGNED_IN + [{"name": "OSID", "value": "signed-in-osid", "domain": "gemini.google.com", "path": "/"}]
        with mock.patch.dict(sys.modules, {"curl_cffi": root, "curl_cffi.requests": requests}), \
                mock.patch.object(sys.modules["gemini_webapi"], "GeminiClient", GeminiClient):
            api.new_client(cookies)
        (jar, proxy), = made
        self.assertIsInstance(jar, Jar)
        self.assertIsNone(proxy)  # the second cookie's value must never land in the proxy argument
        self.assertEqual(jar.calls, [(c["name"], c["value"], c["domain"], c["path"]) for c in cookies])


class AskTests(Case):
    """A question answered in text (12 Dec 2026): same sign-in and jar rules as a drawing, a chosen model."""
    NOTICE = "Sorry, something went wrong. Please try your request again."

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(api, "PAUSES", (0, 0, 0))
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, model="karbon", tries=3, budget=120):
        return asyncio.run(api.ask("acct", "2+2?", model, tries=tries, budget=budget))

    def test_answers_with_the_model_asked_for_in_a_temporary_chat(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("4", [])]
        result = self.ask()
        self.assert_has(result, ok=True, text="4", model="gemini-karbon", tries=1)
        self.assertEqual((self.lib.prompts, self.lib.models), ([("2+2?", True)], ["karbon"]))
        self.assertTrue(self.client().closed)

    def test_english_and_long_model_names_are_the_accounts_own(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        for name in ("carbon", "Gemini-4-Carbon", "4 karbon"):
            self.lib.answers = [("4", [])]
            self.assert_has(self.ask(name), ok=True, model="gemini-karbon")
        self.assertEqual(self.lib.models, ["karbon"] * 3)

    def test_no_model_or_default_leaves_the_pick_to_the_account(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        for name in ("", "default"):
            self.lib.answers = [("4", [])]
            self.assert_has(self.ask(name), ok=True, model="default")
        self.assertEqual(self.lib.models, [None, None])

    def test_an_unknown_model_is_said_at_once_and_not_asked_again(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        result = self.ask("gpt")
        self.assert_has(result, ok=False, bad_model=True, tries=1)
        self.assertIn("gemini-karbon", result["why"])

    def test_the_error_notice_or_nothing_is_asked_again(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [(self.NOTICE, []), ("", []), ("4", [])]
        self.assert_has(self.ask(), ok=True, text="4", tries=3)
        self.assertEqual(len(self.lib.clients), 3)

    def test_a_long_answer_is_an_answer_whatever_words_it_uses(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        text = "Your daily limit and quota: try again tomorrow if something went wrong. " * 10
        self.lib.answers = [(text, [])]
        self.assert_has(self.ask(), ok=True, text=text.strip())

    def test_a_short_limit_notice_or_the_limit_error_ends_at_once(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("You've reached your daily limit for this model.", [])]
        self.assert_has(self.ask(), ok=False, limit=True, tries=1)
        self.lib.generate_error = UsageLimitExceededError("quota")
        self.assert_has(self.ask(), ok=False, limit=True, tries=1)

    def test_a_hang_is_cut_off_and_asked_again(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [30, ("4", [])]
        with mock.patch.object(api, "ASK_SECONDS", 0.3):
            result = self.ask()
        self.assert_has(result, ok=True, text="4", tries=2, log=["hang", "ok"])

    def test_a_guest_session_needs_cookies_and_never_replaces_the_jar(self):
        before = self.write_jar(SIGNED_IN)
        self.lib.status, self.lib.session = "UNAUTHENTICATED", GUEST_SESSION
        self.assert_has(self.ask(), ok=False, need_cookies=True, status="UNAUTHENTICATED")
        self.assert_jar_kept(before)
        self.assertEqual(self.lib.prompts, [])

    def test_files_go_with_the_question_and_get_the_longer_limit(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [30, ("a blue screen, then red", [])]
        with mock.patch.object(api, "ASK_SECONDS", 0.2), mock.patch.object(api, "ASK_SECONDS_FILES", 0.4):
            started = time.time()
            result = asyncio.run(api.ask("acct", "what happens?", "karbon", tries=2, budget=120, files=["/clips/a.mp4"]))
        self.assert_has(result, ok=True, text="a blue screen, then red", log=["hang", "ok"])
        self.assertGreaterEqual(time.time() - started, 0.4)
        self.assertEqual(self.lib.files, [["/clips/a.mp4"]] * 2)

    def test_a_model_that_only_writes_text_takes_no_files(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("İsteğinizi gerçekleştirebilecek şekilde programlanmadım. Ben yalnızca metin oluşturuyorum.", [])]
        result = asyncio.run(api.ask("acct", "what happens?", "neon", files=["/clips/a.mp4"]))
        self.assert_has(result, ok=False, bad_model=True, tries=1)
        self.assertIn("takes no files", result["why"])

    def test_karbon_turning_a_video_down_is_refused_at_once_for_another_account(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        notice = "İsteğinizi gerçekleştirebilecek şekilde programlanmadım. Ben yalnızca metin oluşturuyorum."
        self.lib.answers = [(notice, []), ("the cork pops at 0:12", [])]
        result = asyncio.run(api.ask("acct", "what happens?", "karbon", tries=3, budget=120, files=["/clips/a.mp4"]))
        self.assert_has(result, ok=False, refused=True, tries=1, log=["text only"])

    def test_without_files_a_language_model_notice_is_refused_at_once(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        for notice in ("Dil modeli olarak size bu konuda yardımcı olmak üzere tasarlanmadım.",
                       "Ben bir dil modeliyim ve isteğinizi gerçekleştirebilecek şekilde tasarlanmadım.",
                       "Ben yalnızca bir dil modeli olduğum için bu isteğinize yardımcı olamıyorum."):
            self.lib.answers = [(notice, []), ("4", [])]
            self.assert_has(self.ask(), ok=False, refused=True, tries=1, log=["text only"])

    def test_the_library_waits_out_a_silent_stream_for_the_whole_attempt(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("4", [])]
        self.ask(budget=600)
        client = self.client()
        self.assertEqual(client.init_kwargs["timeout"], api.ASK_SECONDS)
        self.assertEqual(client.watchdog_timeout, api.ASK_SECONDS)

    def test_the_thinking_level_is_set_on_the_signed_in_client(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("4", [])]
        with mock.patch.object(api, "set_thinking") as setting:
            result = asyncio.run(api.ask("acct", "2+2?", "karbon", budget=120, think="Düşük"))
        self.assert_has(result, ok=True, think="low")
        ((client, level), _), = setting.call_args_list
        self.assertEqual((client, level), (self.client(), "low"))

    def test_a_level_that_could_not_be_set_is_not_claimed(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("4", [])]
        result = asyncio.run(api.ask("acct", "2+2?", "karbon", budget=120, think="low"))  # the stand-in has no stream
        self.assert_has(result, ok=True, text="4")
        self.assertNotIn("think", result)

    def test_no_thinking_level_leaves_the_librarys_own(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("4", [])]
        with mock.patch.object(api, "set_thinking") as setting:
            result = self.ask()
        self.assertNotIn("think", result)
        setting.assert_not_called()

    def test_an_unknown_thinking_level_is_said_before_signing_in(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        result = asyncio.run(api.ask("acct", "2+2?", "karbon", budget=120, think="max"))
        self.assert_has(result, ok=False, tries=0)
        self.assertIn("low, medium or high", result["why"])
        self.assertEqual(self.lib.clients, [])

    def test_the_answer_comes_back_when_it_says_it_is_complete(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers, self.lib.tail = [("İstanbul güzel bir şehir.", [])], 60
        started = time.time()
        self.assert_has(self.ask(budget=600), ok=True, text="İstanbul güzel bir şehir.", tries=1)
        self.assertLess(time.time() - started, 10)

    def test_source_marks_are_left_out_of_the_answer(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("The sky is blue[cite: 1]. The grass [cite: 1, 2] is green[cite_start].", [])]
        self.assert_has(self.ask(), ok=True, text="The sky is blue. The grass is green.")

    def test_without_the_complete_flag_the_stream_is_waited_out(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers, self.lib.tail, self.lib.complete_flag = [("dört", [])], 0.3, False
        self.assert_has(self.ask(), ok=True, text="dört", tries=1)

    def test_without_files_no_files_are_sent(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("4", [])]
        self.ask()
        self.assertEqual(self.lib.files, [None])

    def test_no_jar(self):
        self.assert_has(self.ask(), ok=False, need_cookies=True, status="NO_COOKIES")
        self.assertEqual(self.lib.clients, [])

    def test_a_signed_in_session_saves_the_merged_jar(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.session = [cookie("__Secure-1PSIDTS", "signed-in-ts-2")]
        self.lib.answers = [("4", [])]
        self.ask()
        self.assertEqual({c["name"]: c["value"] for c in self.stored()["cookies"]}["__Secure-1PSIDTS"], "signed-in-ts-2")


class ThinkingTests(unittest.TestCase):
    """The Gemini page's thinking level (12 Dec 2026), put into the library's generate request."""
    GENERATE = "https://gemini.google.com/_/BardChatUi/data/assistant.lamda.BardFrontendService/StreamGenerate"

    def request(self):
        inner = [None] * 81
        inner[0], inner[17], inner[79], inner[80] = ["2+2?"], [[0]], 8, 1
        headers = {api.MODEL_HEADER: json.dumps([1, None, "x", 3, 8, 1, "session"]), "other": "kept"}
        return headers, {"at": "token", "f.req": json.dumps([None, json.dumps(inner)])}

    @staticmethod
    def fields(headers, data):
        inner = json.loads(json.loads(data["f.req"])[1])
        return inner[80], inner[17], json.loads(headers[api.MODEL_HEADER])[-2]

    def test_names(self):
        for name, level in (("low", "low"), ("Düşük", "low"), ("dusuk", "low"), ("orta", "medium"), ("MEDIUM", "medium"),
                            ("yüksek", "high"), ("high", "high"), ("", ""), ("default", ""), (None, "")):
            self.assertEqual(api.think_level(name), level, name)
        with self.assertRaises(ValueError):
            api.think_level("max")

    def test_each_level_sets_both_fields_and_the_model_header_as_the_page_does(self):
        for level, expected in (("low", (1, [[3]], 1)), ("medium", (4, [[1]], 4)), ("high", (2, [[2]], 2))):
            headers, data = api.thinking_request(level, *self.request())
            self.assertEqual(self.fields(headers, data), expected, level)
            self.assertEqual((headers["other"], data["at"]), ("kept", "token"))
            inner = json.loads(json.loads(data["f.req"])[1])
            self.assertEqual((inner[0], inner[79]), (["2+2?"], 8))

    def test_anything_else_goes_as_it_is(self):
        headers, data = self.request()
        self.assertEqual(api.thinking_request("", headers, data), (headers, data))
        for other in ({"f.req": "[[[\"rpc\", \"[]\", null, \"generic\"]]]"}, {"f.req": "not json"}, {"x": 1}, None):
            self.assertEqual(api.thinking_request("high", headers, other), (headers, other))

    def test_set_thinking_changes_only_the_generate_request(self):
        sent = []
        live = types.SimpleNamespace(stream=lambda method, url, **kw: sent.append((url, kw)) or "response")
        client = types.SimpleNamespace(_live_client=live)
        self.assertTrue(api.set_thinking(client, "low"))
        headers, data = self.request()
        self.assertEqual(live.stream("POST", self.GENERATE, params={"p": 1}, headers=headers, data=data), "response")
        live.stream("POST", "https://gemini.google.com/upload", headers=headers, data=data)
        (url, kw), (_, upload) = sent
        self.assertEqual(self.fields(kw["headers"], kw["data"]), (1, [[3]], 1))
        self.assertEqual(kw["params"], {"p": 1})
        self.assertEqual(upload["data"], data)
        self.assertFalse(api.set_thinking(types.SimpleNamespace(_live_client=None), "low"))
        self.assertFalse(api.set_thinking(client, ""))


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

    def test_ask_prints_one_json_line(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("dört", [])]
        prompt = os.path.join(self.dir, "q.txt")
        with open(prompt, "w", encoding="utf-8") as handle:
            handle.write("2+2?")
        lines = self.run_main("--ask", "--profile", "acct", "--prompt-file", prompt, "--model", "carbon")
        self.assertEqual(len(lines), 1, lines)
        self.assert_has(json.loads(lines[0]), ok=True, text="dört", model="gemini-karbon")

    def test_ask_takes_the_thinking_level(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("dört", [])]
        prompt = os.path.join(self.dir, "q.txt")
        with open(prompt, "w", encoding="utf-8") as handle:
            handle.write("2+2?")
        with mock.patch.object(api, "set_thinking") as setting:
            (line,) = self.run_main("--ask", "--profile", "acct", "--prompt-file", prompt, "--model", "carbon", "--think", "high")
        self.assert_has(json.loads(line), ok=True, think="high")
        self.assertEqual(setting.call_args.args[1], "high")

    def test_the_accounts_credits_and_models_go_with_the_answer(self):
        self.write_jar(SIGNED_IN, rotated=time.time())
        self.lib.answers = [("dört", [])]
        self.lib.usage = {"tier": {"id": 3, "label": "ULTRA"},
                          "current_5h": {"remaining_credits": 47900, "reset_at": "2026-12-12T21:00:00+03:00"},
                          "weekly": {"remaining_credits": 967000, "reset_at": "2026-12-15T03:00:00+03:00"}}
        self.lib.model_list = ["gemini-karbon", "gemini-neon", "gemini-karbon"]
        prompt = os.path.join(self.dir, "q.txt")
        with open(prompt, "w", encoding="utf-8") as handle:
            handle.write("2+2?")
        (line,) = self.run_main("--ask", "--profile", "acct", "--prompt-file", prompt, "--model", "carbon")
        self.assertEqual(json.loads(line)["facts"], {
            "tier": "ULTRA", "left_5h": 47900, "reset_5h": "2026-12-12T21:00:00+03:00", "left_week": 967000,
            "reset_week": "2026-12-15T03:00:00+03:00", "models": ["gemini-karbon", "gemini-neon"]})
        self.lib.usage = self.lib.model_list = None  # a client that cannot say: no facts, nothing left from before
        self.lib.answers = [("dört", [])]
        (line,) = self.run_main("--ask", "--profile", "acct", "--prompt-file", prompt, "--model", "carbon")
        self.assertNotIn("facts", json.loads(line))

    def test_probe_without_jar_prints_one_json_line(self):
        lines = self.run_main("--probe", "acct")
        self.assertEqual(len(lines), 1, lines)
        self.assert_has(json.loads(lines[0]), ok=False, status="NO_COOKIES")


if __name__ == "__main__":
    unittest.main()
