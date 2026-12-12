"""Tests for grandebanana.py with a fake Chrome (fake_chrome.py), a fake API script (fake_api.py) and a fake page
script (fake_page.py, in place of gemini_web_chrome.py).

No network beyond 127.0.0.1, no real Chrome, no Google account, no real cookies: every value is made up.
Run from the repo root: python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import grandebanana as gb  # noqa: E402

FAKE_CHROME = os.path.join(HERE, "fake_chrome.py")
FAKE_API = os.path.join(HERE, "fake_api.py")
FAKE_PAGE = os.path.join(HERE, "fake_page.py")
SECRET = "SECRET-made-up-value"  # must never show up in a report or a log


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def wait_until(check, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(0.1)
    return False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="gb-test-"))
        self.port, self.chrome_port = free_port(), free_port()
        env = mock.patch.dict(os.environ, {
            "FAKE_CHROME_LOG": self.path("chrome.log"), "FAKE_API_LOG": self.path("api.log"),
            "FAKE_CHROME_MODE": "ok", "FAKE_CHROME_COOKIES": self.path("chrome-cookies.json"),
            "FAKE_API_PLAN": self.path("plan.json"), "FAKE_PAGE_PLAN": self.path("page-plan.json"),
            "FAKE_PAGE_LOG": self.path("page.log")})
        env.start()
        self.addCleanup(env.stop)
        for name in ("SSH_CONNECTION", "SSH_TTY", "FAKE_CHROME_WIPE", "FAKE_CHROME_STOP_AFTER", "FAKE_CHROME_HELPER",
                     "FAKE_CHROME_VERSION"):
            os.environ.pop(name, None)
        self.settings = {
            "GRANDEBANANA_STATE": self.tmp, "GRANDEBANANA_ACCOUNT": "acct", "GRANDEBANANA_CHROME": FAKE_CHROME,
            "GRANDEBANANA_PORT": self.port, "GRANDEBANANA_CHROME_PORT": self.chrome_port,
            "GRANDEBANANA_API_SCRIPT": FAKE_API, "GRANDEBANANA_API_PYTHON": sys.executable,
            "GRANDEBANANA_CHROME_SCRIPT": FAKE_PAGE,
            "GRANDEBANANA_NOTIFY_COMMAND": [
                sys.executable, "-c", "import sys; open(sys.argv[1], 'a').write(sys.stdin.read() + '\\n')",
                self.path("notices.jsonl")]}
        gb.configure(self.settings)
        for name, value in (("CHROME_WAIT", 3), ("CHROME_SETTLE", 0.1), ("NAVIGATE_WAIT", 0.1)):
            patcher = mock.patch.object(gb, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.chrome_cookies("signed-in-1")
        self.procs = []

    def tearDown(self):
        for proc in self.procs:  # the fakes a test started itself
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(5)
        for p in gb._processes():  # and any a test left behind (a failing one); never another user's process
            if p["uid"] == os.getuid() and self.tmp in p["command"] and p["pid"] != os.getpid():
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(p["pid"], signal.SIGKILL)
        subprocess.run(["/bin/rm", "-rf", self.tmp], check=False)

    # ---- helpers
    def path(self, *parts):
        return os.path.join(self.tmp, *parts)

    def chrome_cookies(self, psid, path=None):
        cookies = [{"name": "SID", "value": "made-up", "domain": ".google.com", "path": "/"},
                   {"name": "other", "value": "x", "domain": ".example.com", "path": "/"}]
        if psid:
            cookies.append({"name": "__Secure-1PSID", "value": psid, "domain": ".google.com", "path": "/"})
        with open(path or self.path("chrome-cookies.json"), "w", encoding="utf-8") as handle:
            json.dump(cookies, handle)
        return path

    def write_jar(self, psid, saved=None):
        os.makedirs(self.path("jar", "acct"), exist_ok=True)
        with open(self.path("jar", "acct", "cookies.json"), "w", encoding="utf-8") as handle:
            json.dump({"cookies": [{"name": "__Secure-1PSID", "value": psid, "domain": ".google.com", "path": "/"}],
                       "rotated": time.time(), "saved": saved or time.time(), "from": "chrome"}, handle)

    def jar_psid(self):
        with open(self.path("jar", "acct", "cookies.json"), encoding="utf-8") as handle:
            return {c["name"]: c["value"] for c in json.load(handle)["cookies"]}.get("__Secure-1PSID")

    def lines(self, name):
        try:
            with open(self.path(name), encoding="utf-8") as handle:
                return [json.loads(line) for line in handle if line.strip()]
        except FileNotFoundError:
            return []

    def chrome_calls(self, pid=None):
        return [e["call"] for e in self.lines("chrome.log") if "call" in e and (pid is None or e["pid"] == pid)]

    def chrome_starts(self):
        return [e for e in self.lines("chrome.log") if "start" in e]

    def api_calls(self, mode):
        return [e for e in self.lines("api.log") if e["mode"] == mode]

    def notices(self):
        return [e["kind"] for e in self.lines("notices.jsonl")]

    def plan(self, **answers):
        with open(self.path("plan.json"), "w", encoding="utf-8") as handle:
            json.dump(answers, handle)

    def page_plan(self, *answers):
        """What the page script answers, call by call; with none left it draws the picture."""
        with open(self.path("page-plan.json"), "w", encoding="utf-8") as handle:
            json.dump(list(answers), handle)

    def page_calls(self):
        return self.lines("page.log")

    def start_chrome(self, headless=True, port=True, profile=None, cookies=None, stop=False):
        """A fake Chrome that already has the profile open, as a leftover or someone else's Chrome would."""
        args = [FAKE_CHROME, f"--user-data-dir={profile or gb.PROFILE}"]
        args += ["--headless=new"] if headless else []
        args += [f"--remote-debugging-port={self.chrome_port if port else 0}"]
        env = {**os.environ, **({"FAKE_CHROME_COOKIES": cookies} if cookies else {})}
        proc = subprocess.Popen(args, env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(proc)
        if port:
            self.assertTrue(wait_until(gb._running), "the fake Chrome did not come up")
        else:
            time.sleep(0.5)
        if stop:
            os.kill(proc.pid, signal.SIGSTOP)
            self.assertTrue(wait_until(lambda: "T" in (gb._proc_stat(proc.pid) or "")))
        return proc

    def clean_env(self, **settings):
        """The environment for a real command line: none of the GRANDEBANANA_* settings of whoever runs the tests
        (a notice hook, say), only the ones given, on top of the temp state folder."""
        env = {name: value for name, value in os.environ.items() if not name.startswith("GRANDEBANANA_")}
        return {**env, "GRANDEBANANA_STATE": self.tmp, **settings}

    def cookie_store(self):
        """A profile cookie store with two sign-in cookies, and a fake Chrome that will empty it."""
        os.makedirs(os.path.join(gb.PROFILE, "Default"))
        db = sqlite3.connect(os.path.join(gb.PROFILE, "Default", "Cookies"))
        db.execute("create table cookies (host_key text, name text)")
        db.executemany("insert into cookies values (?, ?)", [(".google.com", "__Secure-1PSID"), (".google.com", "__Secure-3PSID")])
        db.commit()
        db.close()
        os.environ["FAKE_CHROME_WIPE"] = "1"
        return os.path.join(gb.PROFILE, "Default", "Cookies-journal")

    def leave_backup(self, emptied=True):
        """What a cookie copy leaves behind when the server is killed in the middle: its copy of the cookie store,
        and the store as the Chrome of that copy left it."""
        self.cookie_store()
        del os.environ["FAKE_CHROME_WIPE"]
        store = os.path.join(gb.PROFILE, "Default", "Cookies")
        shutil.copy2(store, self.path(".cookies-backup"))
        if emptied:
            db = sqlite3.connect(store)
            db.execute("delete from cookies")
            db.commit()
            db.close()

    def backups(self):
        return sorted(n for n in os.listdir(self.tmp) if n.startswith(".cookies-backup"))

    def assertNoChrome(self):
        self.assertTrue(wait_until(lambda: gb.chrome_holder() is None, 5), f"a Chrome still holds the profile: {gb.chrome_holder()}")


# ---------------------------------------------------------------- export_cookies

class ExportTests(Base):
    def test_copies_google_cookies_and_closes_the_chrome_it_started(self):
        result = gb.export_cookies()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.jar_psid(), "signed-in-1")
        with open(self.path("jar", "acct", "cookies.json"), encoding="utf-8") as handle:
            jar = json.load(handle)
        self.assertEqual(jar["from"], "chrome")
        self.assertEqual({c["domain"] for c in jar["cookies"]}, {".google.com"})
        self.assertEqual(os.stat(self.path("jar", "acct", "cookies.json")).st_mode & 0o777, 0o600)
        self.assertEqual(self.chrome_calls(), ["Storage.getCookies", "Browser.close"])
        self.assertNoChrome()

    def test_chrome_paused_at_start_is_killed_and_named(self):
        """A memory guard SIGSTOPs the Chrome just started: it must not outlive the export."""
        os.environ["FAKE_CHROME_MODE"] = "stop"
        result = gb.export_cookies()
        self.assertFalse(result["ok"])
        self.assertEqual(result["kind"], "chrome")
        self.assertIn("Chrome is stopped/unresponsive (pid ", result["why"])
        self.assertNotIn("signed out", result["why"])
        self.assertNoChrome()

    def test_chrome_that_never_answers_is_killed(self):
        os.environ["FAKE_CHROME_MODE"] = "hang"
        result = gb.export_cookies()
        self.assertEqual(result["kind"], "chrome")
        self.assertIn("unresponsive", result["why"])
        self.assertNoChrome()

    def test_chrome_that_exits_at_once(self):
        os.environ["FAKE_CHROME_MODE"] = "exit"
        result = gb.export_cookies()
        self.assertIn("exited at once (exit 3)", result["why"])
        self.assertNoChrome()

    def test_chrome_paused_after_answering_is_killed(self):
        os.environ.update(FAKE_CHROME_MODE="stop-later", FAKE_CHROME_STOP_AFTER="0.3")
        real = gb.cdp
        with mock.patch.object(gb, "CHROME_SETTLE", 0.8), \
                mock.patch.object(gb, "cdp", lambda m, p=None, timeout=20: real(m, p, min(timeout, 2))):
            result = gb.export_cookies()
        self.assertEqual(result["kind"], "chrome")
        self.assertIn("did not hand over its cookies", result["why"])
        self.assertNoChrome()

    def test_chrome_that_ignores_close_and_sigterm_gets_sigkill(self):
        os.environ["FAKE_CHROME_MODE"] = "stubborn"
        result = gb.export_cookies()
        self.assertTrue(result["ok"], result)
        self.assertNoChrome()

    def test_leftover_headless_chrome_is_restarted_not_read(self):
        stale = self.chrome_cookies("stale-1", self.path("stale.json"))
        leftover = self.start_chrome(cookies=stale)
        result = gb.export_cookies()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.jar_psid(), "signed-in-1")
        self.assertNotIn("Storage.getCookies", self.chrome_calls(leftover.pid))
        self.assertIsNotNone(leftover.poll())
        self.assertTrue(any("closing a leftover headless Chrome" in str(e.get("chrome")) for e in self.lines("log.jsonl")))
        self.assertNoChrome()

    def test_paused_leftover_is_killed_and_replaced(self):
        leftover = self.start_chrome(stop=True)
        result = gb.export_cookies()
        self.assertTrue(result["ok"], result)
        self.assertTrue(wait_until(lambda: leftover.poll() is not None))
        self.assertNoChrome()

    def test_someone_elses_stopped_chrome_is_named_and_left_alone(self):
        foreign = self.start_chrome(headless=False, port=False, stop=True)
        result = gb.export_cookies()
        self.assertEqual(result["kind"], "chrome")
        self.assertIn(f"Chrome is stopped/unresponsive (pid {foreign.pid}", result["why"])
        self.assertIn("left alone", result["why"])
        self.assertIsNone(foreign.poll())
        self.assertEqual(len(self.chrome_starts()), 1)  # only the foreign one; none started by the export

    def test_someone_elses_chrome_without_the_port(self):
        foreign = self.start_chrome(headless=False, port=False)
        result = gb.export_cookies()
        self.assertIn(f"open in another Chrome (pid {foreign.pid}", result["why"])
        self.assertIsNone(foreign.poll())

    def test_someone_elses_chrome_on_the_port_is_asked_to_load_the_app_and_left_open(self):
        foreign = self.start_chrome(headless=False)
        result = gb.export_cookies()
        self.assertTrue(result["ok"], result)
        calls = self.chrome_calls(foreign.pid)
        self.assertLess(calls.index("Target.createTarget"), calls.index("Storage.getCookies"))
        self.assertNotIn("Browser.close", calls)
        self.assertIsNone(foreign.poll())

    def test_port_taken_by_a_program_without_the_profile(self):
        self.start_chrome(profile=self.path("another-profile"))
        result = gb.export_cookies()
        self.assertIn("another program", result["why"])
        self.assertEqual(len(self.chrome_starts()), 1)

    def test_a_paused_helper_does_not_outlive_its_chrome(self):
        os.environ["FAKE_CHROME_HELPER"] = "stop"
        self.assertTrue(gb.export_cookies()["ok"])
        self.assertTrue(wait_until(lambda: not [p for p in gb._processes() if self.tmp in p["command"]], 5),
                        [p["command"][:80] for p in gb._processes() if self.tmp in p["command"]])

    def test_never_reads_another_program_on_the_port(self):
        self.start_chrome(headless=False, port=False)  # holds the profile, no debugging port
        self.start_chrome(profile=self.path("another-profile"), cookies=self.chrome_cookies("OTHER-ACCOUNT", self.path("o.json")))
        result = gb.export_cookies()
        self.assertIn("open in another Chrome", result["why"])
        self.assertFalse(os.path.exists(self.path("jar", "acct", "cookies.json")))

    def test_unreadable_chrome_version_on_a_used_profile(self):
        os.makedirs(gb.PROFILE, exist_ok=True)
        with open(os.path.join(gb.PROFILE, "Last Version"), "w", encoding="utf-8") as handle:
            handle.write("158.0.0.0")
        os.environ["FAKE_CHROME_VERSION"] = "unknown"
        result = gb.export_cookies()
        self.assertIn("could not be read", result["why"])
        self.assertEqual(self.chrome_starts(), [])

    def test_server_start_closes_a_chrome_an_earlier_server_left(self):
        leftover = self.start_chrome(stop=True)
        gb.close_leftover()
        self.assertTrue(wait_until(lambda: leftover.poll() is not None))
        self.assertNoChrome()
        foreign = self.start_chrome(headless=False, port=False)
        gb.close_leftover()
        self.assertIsNone(foreign.poll())  # not ours: left alone

    def test_only_google_cookies_go_into_the_jar(self):
        with open(self.path("chrome-cookies.json"), "w", encoding="utf-8") as handle:
            json.dump([{"name": "__Secure-1PSID", "value": "signed-in-1", "domain": ".google.com", "path": "/"},
                       {"name": "a", "value": "x", "domain": "accounts.google.com", "path": "/"},
                       {"name": "b", "value": "x", "domain": ".notgoogle.com", "path": "/"},
                       {"name": "c", "value": "x", "domain": ".google.com.evil.example", "path": "/"}], handle)
        self.assertTrue(gb.export_cookies()["ok"])
        with open(self.path("jar", "acct", "cookies.json"), encoding="utf-8") as handle:
            self.assertEqual([c["name"] for c in json.load(handle)["cookies"]], ["__Secure-1PSID", "a"])

    def test_signed_out_profile(self):
        self.chrome_cookies(None)
        result = gb.export_cookies()
        self.assertEqual(result["kind"], "login")
        self.assertIn("signed out", result["why"])
        self.assertNoChrome()

    def test_refused_over_ssh(self):
        os.environ["SSH_CONNECTION"] = "10.0.0.1 1 10.0.0.2 22"
        result = gb.export_cookies()
        self.assertIn("SSH", result["why"])
        self.assertEqual(self.chrome_starts(), [])

    def test_version_guard(self):
        os.makedirs(gb.PROFILE, exist_ok=True)
        with open(os.path.join(gb.PROFILE, "Last Version"), "w", encoding="utf-8") as handle:
            handle.write("157.0.1.2")
        result = gb.export_cookies()
        self.assertIn("last opened by Chrome 157.0.1.2", result["why"])
        self.assertIn("grandebanana login", result["why"])
        self.assertEqual(self.chrome_starts(), [])
        gb.configure({**self.settings, "GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE": True})
        self.assertTrue(gb.export_cookies()["ok"])
        gb.configure(self.settings)
        with open(os.path.join(gb.PROFILE, "Last Version"), "w", encoding="utf-8") as handle:
            handle.write("158.0.0.0")  # what the fake reports
        self.assertTrue(gb.export_cookies()["ok"])

    def test_cookie_store_is_put_back_when_the_sign_in_cookies_vanish(self):
        journal = self.cookie_store()
        gb.export_cookies()
        self.assertEqual(gb._psid_count(), 2)
        self.assertFalse(os.path.exists(journal))  # left by the Chrome that emptied the store: not for the older store
        self.assertEqual(self.backups(), [])
        self.assertEqual([n for n in os.listdir(os.path.join(gb.PROFILE, "Default")) if "restore" in n], [])
        self.assertTrue(any("was put back" in str(e.get("chrome")) for e in self.lines("log.jsonl")))

    def test_cookie_store_is_put_back_with_the_journal_it_had(self):
        journal = self.cookie_store()
        with open(journal, "w", encoding="utf-8") as handle:
            handle.write("from before")
        gb.export_cookies()
        self.assertEqual((gb._psid_count(), read(journal)), (2, "from before"))

    def test_cookie_store_is_left_alone_while_the_chrome_cannot_be_ended(self):
        journal = self.cookie_store()
        real = gb.stop_chrome
        with mock.patch.object(gb, "stop_chrome", lambda *args: real(*args) and False):
            gb.export_cookies()
        self.assertEqual((gb._psid_count(), read(journal)), (0, "left by the fake Chrome"))
        self.assertEqual(self.backups(), [".cookies-backup"])  # it stays until that Chrome is gone
        self.assertTrue(any("could not end the Chrome" in str(e.get("chrome")) for e in self.lines("log.jsonl")))
        self.assertNoChrome()  # in this test it is gone after all
        self.assertEqual((gb.settle_store_backup(), gb._psid_count(), self.backups()), ("put back", 2, []))

    def test_a_copy_left_by_an_unfinished_cookie_copy_is_put_back(self):
        self.leave_backup()
        self.assertEqual(gb._psid_count(), 0)
        self.assertEqual((gb.settle_store_backup(), gb._psid_count(), self.backups()), ("put back", 2, []))
        self.assertIsNone(gb.settle_store_backup())  # nothing left to do

    def test_a_copy_left_behind_is_only_removed_when_the_store_is_whole(self):
        self.leave_backup(emptied=False)
        before = os.stat(os.path.join(gb.PROFILE, "Default", "Cookies")).st_mtime_ns
        self.assertEqual((gb.settle_store_backup(), gb._psid_count(), self.backups()), ("removed", 2, []))
        self.assertEqual(os.stat(os.path.join(gb.PROFILE, "Default", "Cookies")).st_mtime_ns, before)

    def test_a_copy_left_behind_waits_while_a_chrome_has_the_profile(self):
        self.leave_backup()
        chrome = self.start_chrome(headless=False, port=False)
        self.assertIsNone(gb.settle_store_backup())
        self.assertEqual((gb._psid_count(), self.backups()), (0, [".cookies-backup"]))
        os.killpg(chrome.pid, signal.SIGKILL)
        chrome.wait(5)
        self.assertEqual((gb.settle_store_backup(wait=3), gb._psid_count()), ("put back", 2))

    def test_the_next_cookie_copy_settles_a_copy_left_behind_first(self):
        """It must not take a fresh copy of the emptied store in place of the good one."""
        self.leave_backup()
        self.assertTrue(gb.export_cookies()["ok"])
        self.assertEqual((gb._psid_count(), self.backups()), (2, []))

    def test_a_store_that_cannot_be_put_back_keeps_its_copy(self):
        self.leave_backup()
        with mock.patch.object(gb.os, "replace", side_effect=OSError("disk full")):
            self.assertEqual(gb.settle_store_backup(), "failed")
        self.assertEqual((gb._psid_count(), self.backups()), (0, [".cookies-backup"]))
        self.assertEqual([n for n in os.listdir(os.path.join(gb.PROFILE, "Default")) if "restore" in n], [])
        self.assertEqual((gb.settle_store_backup(), gb._psid_count()), ("put back", 2))

    def test_a_port_answered_by_another_program_is_never_read_or_closed(self):
        """Something answers on the port, but the Chrome just started is not the one listening there."""
        with mock.patch.object(gb, "_listens", return_value=False):
            result = gb.export_cookies()
        self.assertEqual(result["kind"], "chrome")
        self.assertIn("answered by another program", result["why"])
        self.assertEqual(self.chrome_calls(), [])  # no cookies asked for, no Browser.close sent to it
        self.assertFalse(os.path.exists(self.path("jar", "acct", "cookies.json")))
        self.assertNoChrome()

    def test_a_holder_that_only_names_the_port_is_not_read(self):
        foreign = self.start_chrome(headless=False)
        with mock.patch.object(gb, "_listens", return_value=False):
            result = gb.export_cookies()
        self.assertIn(f"open in another Chrome (pid {foreign.pid}", result["why"])
        self.assertEqual(self.chrome_calls(), [])
        self.assertIsNone(foreign.poll())

    def test_who_listens_on_the_port(self):
        chrome = self.start_chrome()
        self.assertIs(gb._listens(chrome.pid), True)
        self.assertIs(gb._listens(os.getpid()), False)
        with mock.patch.object(gb.subprocess, "run", side_effect=FileNotFoundError("lsof")):
            self.assertIsNone(gb._listens(chrome.pid))  # cannot be asked: the export goes on as before

    def test_another_users_process_cannot_hold_the_profile(self):
        chrome = self.start_chrome()
        mine = gb._processes()
        self.assertEqual({p["uid"] for p in mine if p["pid"] == chrome.pid}, {os.getuid()})
        self.assertEqual(gb.chrome_holder()["pid"], chrome.pid)
        with mock.patch.object(gb, "_processes", return_value=[{**p, "uid": p["uid"] + 1} for p in mine]):
            self.assertIsNone(gb.chrome_holder())


# ---------------------------------------------------------------- keepalive

class KeepaliveTests(Base):
    def test_signed_in(self):
        self.write_jar("signed-in-0")
        self.assertEqual(gb.keepalive_once(), "ok/ok")
        self.assertEqual(self.chrome_starts(), [])
        self.assertEqual(gb._read_json(gb.STATUS_FILE, {})["session"]["state"], "signed-in")

    def test_refresh_counts_only_after_a_second_check_says_signed_in(self):
        self.write_jar("guest-0")
        state = gb.keepalive_once()
        self.assertTrue(state.startswith("refreshed from Chrome (ok/"), state)
        self.assertEqual(len(self.api_calls("check")), 2)
        self.assertEqual(self.api_calls("check")[1]["psid"], "signed-in-1")
        self.assertNoChrome()

    def test_refresh_that_is_still_a_guest_is_a_failure(self):
        self.write_jar("guest-0")
        self.chrome_cookies("guest-1")
        state = gb.keepalive_once()
        self.assertIn("still not signed in", state)
        self.assertFalse(state.startswith("refreshed from Chrome (ok"))
        status = gb._read_json(gb.STATUS_FILE, {})
        self.assertFalse(status["keepalive"]["ok"])
        self.assertEqual(status["session"]["state"], "guest")
        self.assertEqual(self.notices(), [])  # the first failure only marks it
        gb.keepalive_once()
        self.assertEqual(self.notices(), ["login"])

    def test_stopped_chrome_is_reported_as_such_not_as_signed_out(self):
        self.write_jar("guest-0")
        os.environ["FAKE_CHROME_MODE"] = "stop"
        state = gb.keepalive_once()
        self.assertIn("Chrome is stopped/unresponsive (pid ", state)
        self.assertNotIn("SIGNED OUT", state)
        self.assertNoChrome()
        gb.keepalive_once()
        self.assertEqual(self.notices(), ["chrome"])

    def test_a_good_check_clears_the_pending_failure(self):
        self.write_jar("guest-0")
        self.chrome_cookies("guest-1")
        gb.keepalive_once()
        self.write_jar("signed-in-2")
        self.assertEqual(gb.keepalive_once(), "ok/ok")
        self.write_jar("guest-3")
        gb.keepalive_once()
        self.assertEqual(self.notices(), [])

    def test_a_failed_check_after_a_fresh_copy_is_an_error_not_a_sign_out(self):
        self.write_jar("guest-0")
        failed = {"ok": False, "need_cookies": True, "status": "INIT_ERROR", "why": "init: ConnectError"}
        self.plan(check=[{"ok": False, "need_cookies": True, "status": "UNAUTHENTICATED"}, failed] * 2)
        self.assertIn("the check failed", gb.keepalive_once())
        gb.keepalive_once()
        self.assertEqual(self.notices(), ["error"])

    def test_broken_check(self):
        self.plan(check=[{"ok": False, "broken": True, "why": "timed out"}] * 2)
        self.assertEqual(gb.keepalive_once(), "check failed (timed out)")
        gb.keepalive_once()
        self.assertEqual(self.notices(), ["error"])
        self.assertEqual(self.chrome_starts(), [])

    def test_waits_for_no_draw(self):
        with gb.DRAW_LOCK:
            self.assertEqual(gb.keepalive_once(), "busy")
        self.assertEqual(self.api_calls("check"), [])


# ---------------------------------------------------------------- draw

class DrawTests(Base):
    def draw(self, **kwargs):
        return gb.draw("a red fox", out=self.path("out", "fox.jpg"), label="test", **kwargs)

    def test_draws(self):
        self.write_jar("signed-in-0")
        result = self.draw(aspect="9:16")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["path"], self.path("out", "fox.jpg"))
        with open(result["path"], "rb") as handle:
            self.assertEqual(handle.read(3), b"\xff\xd8\xff")
        status = gb._read_json(gb.STATUS_FILE, {})
        self.assertEqual(status["good_draw"]["label"], "test")
        self.assertEqual(status["session"]["state"], "signed-in")

    def test_guest_session_gets_fresh_cookies_and_draws(self):
        self.write_jar("guest-0")
        result = self.draw()
        self.assertTrue(result["ok"], result)
        self.assertEqual([c["psid"] for c in self.api_calls("draw")], ["guest-0", "signed-in-1"])
        self.assertNoChrome()

    def test_still_a_guest_after_fresh_cookies_sends_the_login_notice(self):
        """Draws that were still a guest after a refresh used to fail without any notice."""
        self.write_jar("guest-0")
        self.chrome_cookies("guest-1")
        result = self.draw()
        self.assertFalse(result["ok"])
        self.assertIn("still not signed in after a fresh copy from Chrome", result["why"])
        self.assertEqual(self.notices(), ["login"])
        self.assertEqual(len(self.chrome_starts()), 1)
        for _ in range(3):
            self.draw()
        self.assertEqual(self.notices(), ["login"])  # one per kind per notice gap
        self.assertEqual(gb._read_json(gb.STATUS_FILE, {})["session"]["state"], "guest")

    def test_a_failed_sign_in_after_a_fresh_copy_sends_the_error_notice(self):
        self.write_jar("guest-0")
        self.plan(draw=[{"ok": False, "need_cookies": True, "status": "UNAUTHENTICATED"},
                        {"ok": False, "need_cookies": True, "broken": True, "status": "INIT_ERROR", "why": "init: ConnectError"}])
        result = self.draw(via="api")  # the library alone; by default the page draws it (PageDrawTests)
        self.assertIn("the sign-in failed after a fresh copy", result["why"])
        self.assertEqual(self.notices(), ["error"])
        self.assertEqual(gb._read_json(gb.STATUS_FILE, {})["session"]["state"], "error")

    def test_chrome_trouble_sends_the_chrome_notice(self):
        self.write_jar("guest-0")
        os.environ["FAKE_CHROME_MODE"] = "stop"
        result = self.draw()
        self.assertIn("Chrome is stopped/unresponsive", result["why"])
        self.assertEqual(self.notices(), ["chrome"])
        self.assertNoChrome()

    def test_no_jar_exports_once_then_draws(self):
        self.assertTrue(self.draw()["ok"])
        self.assertEqual(len(self.chrome_starts()), 1)

    def test_no_jar_and_still_a_guest_exports_only_once(self):
        self.chrome_cookies("guest-1")
        result = self.draw()
        self.assertIn("still not signed in", result["why"])
        self.assertEqual(len(self.chrome_starts()), 1)
        self.assertEqual(self.notices(), ["login"])

    def test_limit_rests(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[{"ok": False, "limit": True, "why": "limit: quota"}])
        self.assertTrue(self.draw()["limit"])
        self.assertTrue(gb.limited())
        again = self.draw()
        self.assertEqual(again["why"], "image limit reached, resting")
        self.assertEqual(len(self.api_calls("draw")), 1)
        self.assertEqual(self.notices(), ["limit"])

    def outside(self):
        """A folder that is not in the state folder (the tests' temp folder is the state folder itself)."""
        folder = os.path.realpath(tempfile.mkdtemp(prefix="gb-ref-"))
        self.addCleanup(subprocess.run, ["/bin/rm", "-rf", folder], check=False)
        return folder

    def test_missing_reference(self):
        result = self.draw(files=[os.path.join(self.outside(), "nope.jpg")])
        self.assertIn("reference not found", result["why"])
        self.assertEqual(self.api_calls("draw"), [])

    def test_an_input_picture_is_a_picture_and_inside_the_state_folder_only_from_out(self):
        """The path comes with the request and the file is uploaded to Gemini: never the settings, the jar or the
        profile, under whatever name; out_problem's mirror."""
        self.write_jar("signed-in-0")
        outside = self.outside()
        os.makedirs(self.path("out", "bot"))
        os.makedirs(self.path("chrome-profile", "Default"))
        os.symlink("out", self.path("pictures"))  # another name for the pictures folder, as an install may have
        with open(self.path("config.json"), "w", encoding="utf-8") as handle:
            handle.write("{}")
        pictures = [self.path("x.jpg"), self.path("chrome-profile", "Default", "x.png"), self.path("jar", "acct", "x.jpg"),
                    self.path("out", "a.jpg"), self.path("out", "bot", "b.PNG"), os.path.join(outside, "c.jpeg"),
                    os.path.join(outside, "d.webp"), os.path.join(outside, "e.heic"), os.path.join(outside, "f.gif")]
        for name in pictures + [os.path.join(outside, "notes.txt"), os.path.join(outside, "plain")]:
            with open(name, "wb") as handle:
                handle.write(b"\xff\xd8\xff")
        os.symlink(self.path("jar", "acct", "cookies.json"), os.path.join(outside, "link.jpg"))  # a picture's name on the jar
        os.symlink(self.path("jar"), os.path.join(outside, "folder"))
        os.symlink(self.path("x.jpg"), os.path.join(outside, "inside.jpg"))  # a picture, but one in the state folder
        os.symlink(os.path.join(outside, "notes.txt"), os.path.join(outside, "notes.jpg"))
        refused = [self.path("config.json"), self.path("jar", "acct", "cookies.json"), self.path("x.jpg"),
                   self.path("jar", "acct", "x.jpg"), self.path("chrome-profile", "Default", "x.png"),
                   self.path("out", "..", "jar", "acct", "x.jpg"), self.path("jar", "acct", "nope.jpg"),
                   os.path.join(outside, "link.jpg"), os.path.join(outside, "folder", "acct", "x.jpg"),
                   os.path.join(outside, "inside.jpg"), os.path.join(outside, "notes.jpg"),
                   os.path.join(outside, "notes.txt"), os.path.join(outside, "plain"), os.path.join(gb.HOME, "grandebanana.py")]
        for ref in refused:
            with self.subTest(ref):
                result = self.draw(files=[os.path.join(outside, "c.jpeg"), ref])  # one bad file refuses the request
                self.assertFalse(result["ok"])
                self.assertRegex(result["why"], "an input picture must be a .jpg|inside the state folder an input picture")
        self.assertEqual((self.api_calls("draw"), self.page_calls()), ([], []))
        self.assertNotIn("not found", " ".join(row.get("why", "") for row in self.lines("log.jsonl")))  # nothing about what exists
        allowed = [self.path("out", "a.jpg"), self.path("out", "bot", "b.PNG"), self.path("pictures", "bot", "b.PNG"),
                   os.path.join(outside, "c.jpeg"), os.path.join(outside, "d.webp"), os.path.join(outside, "e.heic"),
                   os.path.join(outside, "f.gif")]
        for ref in allowed:
            with self.subTest(ref):
                self.assertTrue(self.draw(files=[ref])["ok"])
        self.assertEqual(len(self.api_calls("draw")), len(allowed))
        self.assertEqual(self.jar_psid(), "signed-in-0")

    def test_the_page_gets_no_input_picture_from_the_state_folder_either(self):
        self.write_jar("signed-in-0")
        self.assertIn("inside the state folder", self.draw(files=[self.path("jar", "acct", "cookies.jpg")], via="chrome")["why"])
        self.assertEqual((self.page_calls(), self.chrome_starts()), ([], []))

    def test_the_output_is_a_jpg_and_inside_the_state_folder_only_under_out(self):
        """The path comes with the request: it must not reach the settings, the jar, the profile or the program."""
        self.write_jar("signed-in-0")
        outside = os.path.realpath(tempfile.mkdtemp(prefix="gb-out-"))
        self.addCleanup(subprocess.run, ["/bin/rm", "-rf", outside], check=False)
        os.makedirs(self.path("out"))
        os.symlink("out", self.path("pictures"))  # another name for the pictures folder, as an install may have
        os.symlink(self.path("jar", "acct", "cookies.json"), os.path.join(outside, "link.jpg"))
        os.symlink(self.path("jar"), os.path.join(outside, "folder"))
        refused = [self.path("config.json"), self.path("x.jpg"), self.path("jar", "acct", "x.jpg"),
                   self.path("chrome-profile", "Default", "x.jpg"), self.path("out", "..", "jar", "x.jpg"),
                   os.path.join(outside, "link.jpg"), os.path.join(outside, "folder", "x.jpg"),
                   os.path.join(outside, "x.png"), os.path.join(outside, "x"), os.path.join(gb.HOME, "grandebanana.py")]
        for out in refused:
            with self.subTest(out):
                result = gb.draw("a red fox", out=out)
                self.assertFalse(result["ok"])
                self.assertRegex(result["why"], "must be a .jpg or .jpeg file|inside the state folder")
                self.assertFalse(os.path.lexists(out) and not os.path.islink(out) and out != os.path.join(gb.HOME, "grandebanana.py"))
        self.assertEqual((self.api_calls("draw"), self.jar_psid()), ([], "signed-in-0"))
        self.assertFalse(os.path.exists(self.path("chrome-profile")))  # not even its folder was made
        allowed = [self.path("out", "a.jpg"), self.path("out", "sub", "b.JPG"), self.path("pictures", "bot", "c.jpg"),
                   os.path.join(outside, "d.jpeg")]
        for out in allowed:
            with self.subTest(out):
                self.assertEqual(gb.draw("a red fox", out=out), {"ok": True, "path": out, "full": True, "tries": 1})
                self.assertTrue(os.path.isfile(out))
        self.assertTrue(os.path.isfile(self.path("out", "bot", "c.jpg")))  # where the other name leads
        default = gb.draw("a red fox", label="proj")
        self.assertEqual((default["ok"], os.path.dirname(default["path"])), (True, self.path("out")))

    def test_cookie_values_stay_out_of_logs_and_answers(self):
        self.write_jar(SECRET)
        answer = self.draw()
        gb.keepalive_once()
        report = gb.status_report()
        for text in (json.dumps(answer), json.dumps(report), read(self.path("log.jsonl")), read(gb.STATUS_FILE)):
            self.assertNotIn(SECRET, text)


# ---------------------------------------------------------------- the real page, when the library cannot draw

NOTICE = {"ok": False, "transient": True, "why": "Sorry, something went wrong. Please try your request again.", "tries": 3}
HANG = {"ok": False, "broken": True, "why": "generate: no answer in 75 s", "tries": 2}


class AskTests(Base):
    """A question answered in text (12 Dec 2026): through the library only, in the drawings' queue."""

    def test_answers_with_the_model_and_counts_no_picture(self):
        self.write_jar("signed-in-0")
        result = gb.ask("2+2?", "karbon", label="test")
        self.assertEqual(result, {"ok": True, "text": "an answer from acct", "model": "karbon", "tries": 1})
        (call,) = self.api_calls("ask")
        self.assertEqual(call["model"], "karbon")
        self.assertEqual(self.api_calls("draw"), [])
        self.assertEqual(gb.usage()["requests"], 0)
        self.assertEqual(gb._read_json(gb.STATUS_FILE, {})["session"]["state"], "signed-in")
        self.assertEqual(self.lines("log.jsonl")[-1]["kind"], "ask")

    def test_the_accounts_credits_from_its_last_request_are_in_the_status(self):
        self.write_jar("signed-in-0")
        self.assertIsNone(gb.status_report(probe=False)["credits"])
        soon, later = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + 3600)), "2099-01-01T00:00:00"
        facts = {"tier": "ULTRA", "left_5h": 47000, "reset_5h": soon, "left_week": 900000, "reset_week": later,
                 "models": ["gemini-karbon"]}
        self.plan(ask=[{"ok": True, "text": "4", "facts": facts}])
        result = gb.ask("2+2?", "karbon")
        self.assertNotIn("facts", result)
        credits = gb.status_report(probe=False)["credits"]
        self.assertEqual({k: credits[k] for k in ("tier", "left", "left_week", "models")},
                         {"tier": "ULTRA", "left": 47000, "left_week": 900000, "models": ["gemini-karbon"]})
        facts["reset_5h"] = "2000-01-01T00:00:00"  # the 5-hour window has been reset since: only the week is known
        gb.remember(credits=facts)
        self.assertEqual(gb.status_report(probe=False)["credits"]["left"], 900000)
        facts["reset_week"] = "2000-01-01T00:00:00"
        gb.remember(credits=facts)
        self.assertIsNone(gb.status_report(probe=False)["credits"]["left"])  # unknown, not empty

    def test_requests_take_their_turns_in_the_order_they_came(self):
        order = []

        def one(n):
            with gb._turn(lambda: False) as turn:
                self.assertTrue(turn)
                order.append(n)

        threads = []
        with gb._turn() as turn:
            self.assertTrue(turn)
            for n in range(5):
                threads.append(threading.Thread(target=one, args=(n,)))
                threads[-1].start()
                self.assertTrue(wait_until(lambda: len(gb.LINE) == n + 1))
        for thread in threads:
            thread.join(10)
        self.assertEqual(order, [0, 1, 2, 3, 4])

    def test_questions_share_the_turn_up_to_asks_at_once(self):
        self.addCleanup(setattr, gb, "ASKS_AT_ONCE", gb.ASKS_AT_ONCE)
        gb.ASKS_AT_ONCE = 2
        inside, leave, drew = [], threading.Event(), []

        def question(n):
            with gb._ask_turn(lambda: False) as turn:
                self.assertTrue(turn)
                inside.append(n)
                leave.wait(10)

        def drawing():
            with gb._turn(lambda: False) as turn:
                drew.append((turn, list(inside), gb.ASKING[0]))

        threads = [threading.Thread(target=question, args=(n,)) for n in range(3)] + [threading.Thread(target=drawing)]
        for thread in threads[:2]:
            thread.start()
        self.assertTrue(wait_until(lambda: len(inside) == 2))  # two questions at once
        threads[2].start()
        self.assertTrue(wait_until(lambda: len(gb.LINE) == 1))  # the third waits: no room
        threads[3].start()
        self.assertTrue(wait_until(lambda: len(gb.LINE) == 2))
        self.assertEqual(drew, [])  # the drawing waits for the questions
        leave.set()
        for thread in threads:
            thread.join(10)
        self.assertEqual((sorted(inside), drew, gb.ASKING[0], gb.LINE), ([0, 1, 2], [(True, [0, 1, 2], 0)], 0, []))
        self.assertFalse(gb.DRAW_LOCK.locked())

    def test_one_question_at_a_time_by_default(self):
        self.assertEqual(gb.ASKS_AT_ONCE, 1)
        with gb._ask_turn() as turn:
            self.assertTrue(turn and gb.DRAW_LOCK.locked())
            gone = threading.Event()
            answers = []
            thread = threading.Thread(target=lambda: answers.append(gb._ask_turn(gone.is_set).__enter__()))
            thread.start()
            self.assertTrue(wait_until(lambda: len(gb.LINE) == 1))  # the second question waits
            gone.set()
            thread.join(5)
        self.assertEqual((answers, gb.LINE, gb.DRAW_LOCK.locked()), ([False], [], False))

    def test_a_request_called_off_while_it_waits_leaves_the_line(self):
        gone = threading.Event()
        answers = []

        def one():
            with gb._turn(gone.is_set) as turn:
                answers.append(turn)

        with gb._turn():
            thread = threading.Thread(target=one)
            thread.start()
            self.assertTrue(wait_until(lambda: len(gb.LINE) == 1))
            gone.set()
            thread.join(5)
        self.assertEqual((answers, gb.LINE), ([False], []))
        with gb._turn() as turn:
            self.assertTrue(turn)

    def test_the_image_limit_does_not_stop_a_question(self):
        self.write_jar("signed-in-0")
        gb._write_json(gb.LIMIT_FILE, {"until": time.time() + 600})
        self.assertTrue(gb.ask("2+2?", "karbon")["ok"])

    def test_a_guest_session_gets_fresh_cookies_and_answers(self):
        self.write_jar("guest-0")
        result = gb.ask("2+2?", "karbon")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.jar_psid(), "signed-in-1")
        self.assertEqual(len(self.api_calls("ask")), 2)

    def test_still_a_guest_after_fresh_cookies_is_a_sign_in_problem(self):
        self.write_jar("guest-0")
        self.chrome_cookies("guest-1")
        result = gb.ask("2+2?", "karbon")
        self.assertTrue(result["login"], result)
        self.assertEqual(self.notices(), ["login"])

    def test_the_thinking_level_goes_to_the_library(self):
        self.write_jar("signed-in-0")
        self.plan(ask=[{"ok": True, "text": "4", "think": "low"}, {"ok": True, "text": "4"}])
        self.assertEqual(gb.ask("2+2?", "karbon", think="low")["think"], "low")
        self.assertNotIn("think", gb.ask("2+2?", "karbon"))
        first, second = self.api_calls("ask")
        self.assertEqual((first.get("think"), second.get("think")), ("low", None))
        self.assertEqual(self.lines("log.jsonl")[-2]["think"], "low")

    def test_a_video_goes_with_the_question(self):
        self.write_jar("signed-in-0")
        folder = os.path.realpath(tempfile.mkdtemp(prefix="gb-clip-"))
        self.addCleanup(subprocess.run, ["/bin/rm", "-rf", folder], check=False)
        clip = os.path.join(folder, "clip.mp4")
        with open(clip, "wb") as handle:
            handle.write(b"not really a video")
        self.assertTrue(gb.ask("what happens?", "karbon", files=[clip])["ok"])
        self.assertEqual(self.api_calls("ask")[0]["files"], [clip])

    def test_a_question_takes_no_settings_jar_or_unknown_file(self):
        self.write_jar("signed-in-0")
        for path, said in ((self.path("jar", "acct", "cookies.json"), "an input file must be"),
                           (self.path("config.json"), "an input file must be"),
                           (self.path("notes.mp4"), "inside the state folder"),
                           ("/nowhere/clip.mp4", "file not found on the server machine")):
            if said == "inside the state folder":
                with open(path, "wb") as handle:
                    handle.write(b"x")
            result = gb.ask("what happens?", "karbon", files=[path])
            self.assertFalse(result["ok"])
            self.assertIn(said, result["why"])
        self.assertEqual(self.api_calls("ask"), [])

    def test_an_unknown_model_or_a_limit_is_passed_on(self):
        self.write_jar("signed-in-0")
        self.plan(ask=[{"ok": False, "bad_model": True, "why": "Unknown model name: 'gpt'"},
                       {"ok": False, "limit": True, "why": "limit: quota"}])
        self.assertEqual(gb.ask("2+2?", "gpt"), {"ok": False, "bad_model": True, "why": "Unknown model name: 'gpt'"})
        self.assertEqual(gb.ask("2+2?", "karbon"), {"ok": False, "limit": True, "why": "limit: quota"})
        self.assertFalse(gb.limited())  # a question's limit is not the picture rest


class PageDrawTests(Base):
    def draw(self, **kwargs):
        return gb.draw("a red fox", out=self.path("out", "fox.jpg"), label="test", **kwargs)

    def test_the_page_draws_what_the_library_answered_with_its_error_notice(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE)])
        result = self.draw(aspect="9:16")
        self.assertEqual(result, {"ok": True, "path": self.path("out", "fox.jpg"), "full": True, "tries": 1, "via": "chrome"})
        with open(result["path"], "rb") as handle:
            self.assertEqual(handle.read(3), b"\xff\xd8\xff")
        call, = self.page_calls()
        self.assertEqual((call["port"], call["tries"], call["files"]), (self.chrome_port, gb.CHROME_TRIES, []))
        self.assertIn("a red fox", call["prompt"])
        self.assertIn("aspect ratio 9:16", call["prompt"])
        self.assertEqual(len(self.chrome_starts()), 1)
        self.assertNoChrome()  # started for this one request, ended after it
        row = self.lines("log.jsonl")[-1]
        self.assertEqual((row["ok"], row["via"]), (True, "chrome"))
        self.assertIn("something went wrong", row["library"])
        status = gb._read_json(gb.STATUS_FILE, {})
        self.assertEqual((status["draw"]["via"], status["good_draw"]["via"]), ("chrome", "chrome"))

    def test_the_page_draws_what_hung_in_the_library(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(HANG)])
        self.assertEqual(self.draw().get("via"), "chrome")
        self.assertNoChrome()

    def test_the_page_draws_when_the_library_cannot_sign_in_with_fresh_cookies(self):
        self.write_jar("guest-0")
        self.plan(draw=[{"ok": False, "need_cookies": True, "status": "UNAUTHENTICATED"},
                        {"ok": False, "need_cookies": True, "broken": True, "status": "INIT_ERROR", "why": "init: APIError 400"}])
        result = self.draw()
        self.assertEqual((result["ok"], result.get("via")), (True, "chrome"))
        self.assertEqual(len(self.chrome_starts()), 2)  # the cookie copy, then the page
        self.assertNoChrome()

    def test_input_pictures_go_to_the_page(self):
        self.write_jar("signed-in-0")
        folder = os.path.realpath(tempfile.mkdtemp(prefix="gb-ref-"))  # not in the state folder: refused from there
        self.addCleanup(subprocess.run, ["/bin/rm", "-rf", folder], check=False)
        ref = os.path.join(folder, "ref.jpg")
        with open(ref, "wb") as handle:
            handle.write(b"\xff\xd8\xff")
        self.plan(draw=[dict(NOTICE)])
        self.assertTrue(self.draw(files=[ref])["ok"])
        self.assertEqual(self.page_calls()[0]["files"], [ref])
        self.assertIn("attached picture", self.page_calls()[0]["prompt"])

    def test_the_jar_gets_the_cookies_of_the_chrome_that_drew(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE)])
        self.assertTrue(self.draw()["ok"])
        self.assertEqual(self.jar_psid(), "signed-in-1")  # what the fake Chrome holds

    def test_a_refusal_or_a_limit_is_not_taken_to_the_page(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[{"ok": False, "refused": True, "why": "I can't help with that.", "tries": 3},
                        {"ok": False, "limit": True, "why": "limit: quota"}])
        refused = self.draw()
        self.assertEqual((refused["ok"], refused.get("refused")), (False, True))
        self.assertTrue(self.draw()["limit"])
        self.assertEqual((self.page_calls(), self.chrome_starts()), ([], []))
        self.assertEqual([row["via"] for row in self.lines("log.jsonl") if "via" in row], ["api", "api"])

    def test_a_signed_out_library_session_is_not_taken_to_the_page(self):
        self.write_jar("guest-0")
        self.chrome_cookies("guest-1")
        self.assertIn("still not signed in", self.draw()["why"])
        self.assertEqual(self.page_calls(), [])

    def test_via_api_never_opens_the_page(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE)])
        result = self.draw(via="api")
        self.assertEqual((result["ok"], result["why"]), (False, NOTICE["why"]))
        self.assertEqual((self.page_calls(), self.chrome_starts()), ([], []))

    def test_via_chrome_never_asks_the_library(self):
        self.write_jar("signed-in-0")
        result = self.draw(via="chrome")
        self.assertEqual((result["ok"], result.get("via")), (True, "chrome"))
        self.assertEqual(self.api_calls("draw"), [])
        self.assertNoChrome()

    def test_the_library_gives_up_at_its_first_hang_only_when_the_page_comes_next(self):
        self.write_jar("signed-in-0")
        self.draw()
        self.draw(via="api")
        gb.configure({**self.settings, "GRANDEBANANA_CHROME_DRAW": False})
        self.draw()
        self.assertEqual([call.get("hang_tries") for call in self.api_calls("draw")], ["1", None, None])

    def test_an_unknown_via_is_refused(self):
        result = self.draw(via="vertex")
        self.assertFalse(result["ok"])
        self.assertIn("via must be one of", result["why"])
        self.assertEqual(self.api_calls("draw"), [])

    def test_the_page_can_be_switched_off(self):
        gb.configure({**self.settings, "GRANDEBANANA_CHROME_DRAW": False})
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE)])
        self.assertFalse(self.draw()["ok"])
        self.assertEqual(self.page_calls(), [])

    def test_both_failing_says_what_each_said_and_ends_chrome(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE)])
        self.page_plan({"ok": False, "broken": True, "why": "no answer on the page", "tries": 2})
        result = self.draw()
        self.assertFalse(result["ok"])
        self.assertIn("library: Sorry, something went wrong", result["why"])
        self.assertIn("page: no answer on the page", result["why"])
        self.assertNoChrome()
        self.assertEqual(self.lines("log.jsonl")[-1]["via"], "chrome")

    def test_a_limit_on_the_page_rests(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE)])
        self.page_plan({"ok": False, "limit": True, "why": "I can create more images as soon as your limit resets."})
        self.assertTrue(self.draw()["limit"])
        self.assertTrue(gb.limited())
        self.assertEqual(self.notices(), ["limit"])

    def test_a_signed_out_page_sends_the_login_notice(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE)])
        self.page_plan({"ok": False, "login": True, "why": "the Chrome profile is signed out of Gemini"})
        result = self.draw()
        self.assertIn("page: the Chrome profile is signed out of Gemini", result["why"])
        self.assertEqual(self.notices(), ["login"])
        self.assertNoChrome()

    def test_a_chrome_that_does_not_come_up_sends_the_chrome_notice(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE)])
        os.environ["FAKE_CHROME_MODE"] = "stop"
        result = self.draw()
        self.assertIn("Chrome is stopped/unresponsive", result["why"])
        self.assertEqual((self.notices(), self.page_calls()), (["chrome"], []))
        self.assertNoChrome()

    def test_someone_elses_chrome_on_the_profile_is_not_driven(self):
        self.write_jar("signed-in-0")
        other = self.start_chrome(headless=False)
        self.plan(draw=[dict(NOTICE)])
        result = self.draw()
        self.assertIn("the profile is open in another Chrome", result["why"])
        self.assertEqual(self.page_calls(), [])
        self.assertIsNone(other.poll())  # left alone

    def test_a_leftover_headless_chrome_is_closed_first(self):
        self.write_jar("signed-in-0")
        left = self.start_chrome()
        self.plan(draw=[dict(NOTICE)])
        self.assertTrue(self.draw()["ok"])
        self.assertTrue(wait_until(lambda: left.poll() is not None, 5))
        self.assertNoChrome()

    def test_not_from_an_ssh_shell(self):
        self.write_jar("signed-in-0")
        os.environ["SSH_CONNECTION"] = "1.2.3.4 1 5.6.7.8 22"
        self.plan(draw=[dict(NOTICE)])
        self.assertIn("not from an SSH shell", self.draw()["why"])
        self.assertEqual((self.page_calls(), self.chrome_starts()), ([], []))

    def test_a_page_script_that_cannot_be_read_fails_and_ends_chrome(self):
        gb.configure({**self.settings, "GRANDEBANANA_CHROME_SCRIPT": self.path("nope.py")})
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE)])
        result = self.draw()
        self.assertFalse(result["ok"])
        self.assertIn("page: ", result["why"])
        self.assertNoChrome()

    def test_status_does_not_call_the_working_chrome_a_leftover(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE)])
        self.page_plan({"ok": True, "sleep": 2})
        seen = {}
        worker = threading.Thread(target=lambda: seen.update(result=self.draw()))
        worker.start()
        self.assertTrue(wait_until(lambda: gb.chrome_holder() is not None, 10), "the page's Chrome did not start")
        info = gb.chrome_info()
        worker.join(30)
        self.assertTrue(seen["result"]["ok"], seen)
        self.assertEqual((info["holds_profile"], info.get("leftover")), (True, None))
        self.assertNoChrome()


# ---------------------------------------------------------------- status

class StatusTests(Base):
    def test_ready_after_a_real_check(self):
        self.write_jar("signed-in-0", saved=time.time() - 600)
        report = gb.status_report()
        self.assertTrue(report["ready"], report["summary"])
        self.assertEqual(report["summary"], "ready")
        self.assertEqual([report[name] for name in ("ok", "busy", "limited", "account")], [True, False, False, "acct"])
        self.assertEqual((report["session"]["state"], report["session"]["source"]), ("signed-in", "probe"))
        self.assertEqual(len(self.api_calls("probe")), 1)
        self.assertEqual(report["jar"]["from"], "chrome")
        self.assertGreaterEqual(report["jar"]["age_s"], 599)
        self.assertEqual(report["account"], "acct")
        self.assertEqual(report["chrome"]["holds_profile"], False)

    def test_guest_is_not_ready(self):
        self.write_jar("guest-0")
        report = gb.status_report()
        self.assertEqual((report["ok"], report["ready"]), (True, False))  # the server answers; it cannot draw as it is
        self.assertIn("session: guest", report["summary"])
        self.assertIn("copies fresh cookies from Chrome", report["summary"])
        self.assertEqual(report["session"]["status"], "UNAUTHENTICATED")

    def test_no_cookies_is_not_ready(self):
        report = gb.status_report()
        self.assertFalse(report["ready"])
        self.assertIn("no signed-in cookies stored", report["summary"])
        self.assertEqual(report["session"]["state"], "no-cookies")

    def test_a_fresh_check_is_reused_unless_forced(self):
        self.write_jar("signed-in-0")
        gb.status_report()
        gb.status_report()
        self.assertEqual(len(self.api_calls("probe")), 1)
        gb.status_report(force=True)
        self.assertEqual(len(self.api_calls("probe")), 2)
        gb.status_report(probe=False, force=True)
        self.assertEqual(len(self.api_calls("probe")), 2)

    def test_does_not_check_or_wait_while_a_draw_runs(self):
        self.write_jar("signed-in-0")
        with gb.DRAW_LOCK:
            started = time.time()
            report = gb.status_report(force=True)
        self.assertLess(time.time() - started, 2)
        self.assertEqual(self.api_calls("probe"), [])
        self.assertTrue(report["server"]["busy"] and report["busy"])
        self.assertIn("a draw is running", report["session"]["note"])

    def test_reports_last_draws_keepalive_export_and_limit(self):
        self.write_jar("guest-0")
        gb.draw("a fox", out=self.path("out", "fox.jpg"), label="proj")
        gb.keepalive_once()
        gb._write_json(gb.LIMIT_FILE, {"until": time.time() + 600})
        report = gb.status_report()
        self.assertEqual(report["last_good_draw"]["label"], "proj")
        self.assertIn("at", report["last_good_draw"])
        self.assertTrue(report["last_draw"]["ok"])
        self.assertTrue(report["keepalive"]["ok"])
        self.assertTrue(report["last_export"]["ok"])
        self.assertTrue(report["limit"]["resting"] and report["limited"])
        self.assertFalse(report["ready"])
        self.assertIn("image limit reached", report["summary"])

    def test_an_old_signed_in_record_is_not_ready(self):
        self.write_jar("signed-in-0")
        gb._write_json(gb.STATUS_FILE, {"session": {"at": time.time() - 5 * 3600, "state": "signed-in", "status": "AVAILABLE"}})
        for report in (gb.status_report(probe=False), self.busy_report()):
            self.assertFalse(report["ready"])
            self.assertIn("not checked since", report["summary"])

    def busy_report(self):
        with gb.DRAW_LOCK:
            return gb.status_report()

    def test_a_slow_check_does_not_overwrite_newer_news(self):
        self.write_jar("signed-in-0")
        self.plan(probe=[{"ok": False, "status": "UNAUTHENTICATED", "why": "old news", "sleep": 1.5}])
        worker = threading.Thread(target=gb.status_report, kwargs={"force": True})
        worker.start()
        time.sleep(0.5)
        gb.remember(session=gb.session_from({"ok": True}, "draw"))
        worker.join(10)
        self.assertEqual(gb._read_json(gb.STATUS_FILE, {})["session"]["source"], "draw")

    def test_checks_asked_for_at_once_share_one(self):
        """A caller that waited behind a check takes its result, forced or not, instead of starting another."""
        self.write_jar("signed-in-0")
        self.plan(probe=[{"ok": True, "status": "AVAILABLE", "sleep": 1}])
        worker = threading.Thread(target=gb.status_report, kwargs={"force": True})
        worker.start()
        time.sleep(0.4)
        report = gb.status_report(force=True)
        worker.join(10)
        self.assertEqual((report["session"]["state"], len(self.api_calls("probe"))), ("signed-in", 1))

    def test_a_check_that_cannot_run_is_an_error(self):
        self.write_jar("signed-in-0")
        gb.configure({**self.settings, "GRANDEBANANA_API_PYTHON": self.path("no-such-python")})
        report = gb.status_report()
        self.assertEqual(report["session"]["state"], "error")
        self.assertIn("cannot run", report["session"]["why"])

    def test_a_failing_report_is_an_answer(self):
        self.serve()
        with mock.patch.object(gb, "status_report", side_effect=RuntimeError("boom")):
            code, report = self.run_cli()
        self.assertEqual((code, report["ok"], report["ready"], report["server"]["up"]), (0, True, False, True))
        self.assertIn("the status report failed", report["summary"])

    def test_failed_keepalive_is_a_warning(self):
        self.write_jar("guest-0")
        os.environ["FAKE_CHROME_MODE"] = "stop"
        gb.keepalive_once()
        report = gb.status_report(probe=False)
        self.assertTrue(any("last keep-alive failed: refresh failed: Chrome is stopped" in w for w in report["warnings"]))

    def test_shows_a_chrome_that_holds_the_profile(self):
        self.write_jar("signed-in-0")
        leftover = self.start_chrome()
        chrome = gb.status_report(probe=False)["chrome"]
        self.assertEqual((chrome["holds_profile"], chrome["state"], chrome["pid"]), (True, "running", leftover.pid))
        self.assertTrue(chrome["leftover"] and chrome["answers"])
        os.kill(leftover.pid, signal.SIGSTOP)
        self.assertTrue(wait_until(lambda: "T" in (gb._proc_stat(leftover.pid) or "")))
        report = gb.status_report(probe=False)
        self.assertEqual(report["chrome"]["state"], "stopped")
        self.assertTrue(any("stopped" in w for w in report["warnings"]))

    def test_shows_a_chrome_version_the_guard_would_refuse(self):
        os.makedirs(gb.PROFILE, exist_ok=True)
        with open(os.path.join(gb.PROFILE, "Last Version"), "w", encoding="utf-8") as handle:
            handle.write("157.0.1.2")
        report = gb.status_report(probe=False)
        self.assertEqual((report["chrome"]["version"], report["chrome"]["version_ok"]), ("158.0.0.0", False))
        self.assertTrue(any("cookie refresh is refused" in w for w in report["warnings"]))

    def serve(self):
        server = ThreadingHTTPServer(("127.0.0.1", self.port), gb.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def run_cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gb.status_command(list(argv))
        return code, json.loads(out.getvalue())

    def test_command_exit_codes_and_the_fields_of_the_first_version(self):
        """Exit 0 when the server answered, 2 when it did not; "ok", "busy", "limited", "account" (and "why") as before."""
        self.write_jar("signed-in-0")
        code, report = self.run_cli()
        self.assertEqual((code, report["ok"], report["ready"], report["server"]["up"]), (2, False, False, False))
        self.assertTrue(report["why"].startswith("server: "), report["why"])
        self.assertIn("the server is not running", report["summary"])
        self.assertEqual(self.api_calls("probe"), [])  # with the server down nothing is checked
        self.serve()
        code, report = self.run_cli()
        self.assertEqual((code, report["summary"]), (0, "ready"))
        self.assertEqual([report[name] for name in ("ok", "busy", "limited", "account")], [True, False, False, "acct"])
        self.assertNotIn("why", report)
        self.write_jar("guest-0")
        code, report = self.run_cli("--check")
        self.assertEqual((code, report["ok"], report["ready"]), (0, True, False))
        code, report = self.run_cli("--fast")  # no check: the last one (guest) stands
        self.assertEqual((code, report["ready"], len(self.api_calls("probe"))), (0, False, 2))

    def test_turkish_names(self):
        self.write_jar("signed-in-0")
        self.serve()
        self.assertEqual(self.run_cli("--yokla")[1]["summary"], "ready")
        self.write_jar("guest-0")
        self.assertEqual(self.run_cli("--hizli")[1]["summary"], "ready")  # not checked again
        self.assertEqual(len(self.api_calls("probe")), 1)
        import urllib.request
        report = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/durum?hizli=1", timeout=5).read())
        self.assertEqual((report["summary"], len(self.api_calls("probe"))), ("ready", 1))
        report = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/durum?yokla=1", timeout=30).read())
        self.assertEqual((report["ready"], len(self.api_calls("probe"))), (False, 2))

    def test_an_older_server_without_status_is_named(self):
        class Old(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                found = self.path == "/health"
                body = json.dumps({"ok": True, "busy": True, "limited": False, "account": "acct"} if found else {"ok": False}).encode()
                self.send_response(200 if found else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", self.port), Old)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        code, report = self.run_cli()
        self.assertEqual((code, report["ok"], report["busy"]), (0, True, True))
        self.assertIn("older server", report["server"]["note"])

    def test_health_is_unchanged(self):
        self.serve()
        import urllib.request
        health = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=5).read())
        self.assertEqual(health, {"ok": True, "busy": False, "limited": False, "account": "acct"})

    def test_real_command_line_with_settings_from_the_file_and_the_environment(self):
        env = self.clean_env(GRANDEBANANA_CHROME=FAKE_CHROME, GRANDEBANANA_CHROME_PORT=str(self.chrome_port))
        with open(self.path("config.json"), "w", encoding="utf-8") as handle:
            json.dump({"GRANDEBANANA_ACCOUNT": "acct", "GRANDEBANANA_PORT": str(self.port), "GRANDEBANANA_CHROME": "/nowhere"}, handle)
        for command in ("status", "durum"):
            run = subprocess.run([sys.executable, os.path.join(os.path.dirname(HERE), "grandebanana.py"), command],
                                 env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 2, run.stderr)
            self.assertEqual(len(run.stdout.splitlines()), 1)  # one JSON line when it is not a terminal
            report = json.loads(run.stdout)
            self.assertEqual((report["ok"], report["account"], report["server"]["port"]), (False, "acct", self.port))
            self.assertEqual(report["chrome"]["binary"], FAKE_CHROME)  # the environment wins over the file


# ---------------------------------------------------------------- notices

class NotifyTests(Base):
    def test_command_hook_gets_the_notice_once_per_gap(self):
        gb.notify("login", "the profile is signed out")
        gb.notify("login", "again")
        gb.notify("limit", "")
        notices = self.lines("notices.jsonl")
        self.assertEqual([n["kind"] for n in notices], ["login", "limit"])
        self.assertEqual(notices[0]["title"], "GrandeBanana: Gemini sign-in dropped")
        self.assertIn("The acct Gemini session cannot sign in: the profile is signed out", notices[0]["body"])
        self.assertEqual((notices[0]["tag"], notices[0]["urgent"]), ("grandebanana-login", True))

    def test_command_hook_environment(self):
        gb.configure({**self.settings, "GRANDEBANANA_NOTIFY_COMMAND": [
            sys.executable, "-c", "import os, sys; open(sys.argv[1], 'w').write(os.environ['GRANDEBANANA_NOTICE_KIND'] + '|' "
            "+ os.environ['GRANDEBANANA_NOTICE_TITLE'])", self.path("env.txt")]})
        gb.notify("chrome", "pid 1")
        self.assertEqual(read(self.path("env.txt")), "chrome|GrandeBanana: Chrome does not answer")

    def test_command_hook_as_one_string_is_split_like_a_shell_line(self):
        gb.configure({**self.settings, "GRANDEBANANA_NOTIFY_COMMAND":
                      f"/bin/sh -c 'cat > \"$0\"' '{self.path('one notice.json')}'"})
        gb.notify("error", "init: ConnectError")
        with open(self.path("one notice.json"), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["kind"], "error")

    def test_url_hook_posts_json_with_the_secret_header(self):
        got = []

        class Hook(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                got.append((self.headers.get("X-Test-Key") or self.headers.get("Authorization"),
                            json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        hook = ThreadingHTTPServer(("127.0.0.1", 0), Hook)
        threading.Thread(target=hook.serve_forever, daemon=True).start()
        self.addCleanup(hook.server_close)
        self.addCleanup(hook.shutdown)
        with open(self.path("key"), "w", encoding="utf-8") as handle:
            handle.write("made-up-key\n")
        url = {"GRANDEBANANA_NOTIFY_COMMAND": "", "GRANDEBANANA_NOTIFY_URL": f"http://127.0.0.1:{hook.server_address[1]}/n",
               "GRANDEBANANA_NOTIFY_KEY_FILE": self.path("key")}
        gb.configure({**self.settings, **url, "GRANDEBANANA_NOTIFY_KEY_HEADER": "X-Test-Key"})
        gb.notify("limit", "")
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][1]["body"], "The acct account hit its image limit. Resting for 60 minutes.")
        self.assertEqual(got[0][1]["title"], "GrandeBanana: image limit reached")
        self.assertEqual(got[0][0], "made-up-key")
        self.assertEqual(sorted(got[0][1]), ["body", "tag", "title", "urgent"])
        gb.configure({**self.settings, **url})  # the default header: Authorization: Bearer <key>
        gb.notify("login", "x")
        self.assertEqual((len(got), got[1][0]), (2, "Bearer made-up-key"))

    def test_status_warns_when_the_key_file_cannot_be_read(self):
        gb.configure({**self.settings, "GRANDEBANANA_NOTIFY_URL": "http://127.0.0.1:9/n",
                      "GRANDEBANANA_NOTIFY_KEY_FILE": self.path("missing.key"), "GRANDEBANANA_NOTIFY_KEY_HEADER": "X-Test-Key"})
        report = gb.status_report(probe=False)
        self.assertEqual(report["notices"], ["GRANDEBANANA_NOTIFY_URL", "GRANDEBANANA_NOTIFY_COMMAND"])
        self.assertTrue(any("cannot be read" in w for w in report["warnings"]))
        with open(self.path("missing.key"), "w", encoding="utf-8") as handle:
            handle.write("made-up")
        self.assertFalse(any("cannot be read" in w for w in gb.status_report(probe=False)["warnings"]))

    def test_without_a_hook_it_is_only_logged(self):
        gb.configure({**self.settings, "GRANDEBANANA_NOTIFY_COMMAND": ""})
        gb.notify("login", "x")
        self.assertTrue(any(e.get("notice") == "login" and e.get("sent") == [] for e in self.lines("log.jsonl")))
        self.assertEqual(gb.status_report(probe=False)["notices"], "log only")

    def test_a_failing_hook_is_tried_again_next_time(self):
        gb.configure({**self.settings, "GRANDEBANANA_NOTIFY_COMMAND": [sys.executable, "-c", "raise SystemExit(1)"]})
        gb.notify("login", "x")
        gb.notify("login", "x")
        failures = [e for e in self.lines("log.jsonl") if e.get("notice") == "login"]
        self.assertEqual([f["errors"] for f in failures], [["command: CalledProcessError"]] * 2)


# ---------------------------------------------------------------- settings

class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="gb-cfg-"))
        self.addCleanup(subprocess.run, ["/bin/rm", "-rf", self.tmp], check=False)
        self.addCleanup(gb.configure, {"GRANDEBANANA_STATE": self.tmp, "GRANDEBANANA_ACCOUNT": "acct",
                                       "GRANDEBANANA_PORT": 1, "GRANDEBANANA_CHROME_PORT": 1})
        self.file = os.path.join(self.tmp, "config.json")

    def write(self, text):
        with open(self.file, "w", encoding="utf-8") as handle:
            handle.write(text if isinstance(text, str) else json.dumps(text))

    def load(self, **env):
        return gb.load_settings({"GRANDEBANANA_STATE": self.tmp, **env})

    def test_defaults_without_any_settings(self):
        gb.configure(self.load())
        self.assertEqual(gb.STATE, self.tmp)
        self.assertEqual((gb.ACCOUNT, gb.PORT, gb.CHROME_PORT), ("default", 18820, 18821))
        self.assertEqual(gb.PROFILE, os.path.join(self.tmp, "chrome-profile"))
        self.assertEqual(gb.JAR_DIR, os.path.join(self.tmp, "jar"))
        self.assertEqual(gb.OUT, os.path.join(self.tmp, "out"))
        self.assertEqual(gb.CHROME, gb.DEFAULT_CHROME)
        self.assertEqual((gb.KEEPALIVE, gb.LIMIT_REST, gb.NOTICE_GAP), (1800, 3600, 6 * 3600))
        self.assertEqual((gb.NOTIFY_URL, gb.NOTIFY_KEY_HEADER, gb.NOTIFY_COMMAND), ("", "Authorization", ""))
        self.assertEqual((gb.API_SCRIPT, gb.API_PYTHON), (os.path.join(gb.HOME, "gemini_web_api.py"), sys.executable))
        self.assertIs(gb.ALLOW_VERSION_CHANGE, False)

    def test_state_is_beside_the_program_unless_set(self):
        with mock.patch.object(gb.os.path, "isfile", return_value=False):  # whatever config.json an install has
            settings = gb.load_settings({})
        self.assertEqual(settings["GRANDEBANANA_STATE"], os.path.realpath(os.path.join(gb.HOME, "state")))

    def test_state_through_a_symlink_is_the_real_folder(self):
        """The server and the command line must name the profile alike, whichever way each reaches the folder."""
        link = os.path.join(self.tmp, "link")
        os.makedirs(os.path.join(self.tmp, "real"))
        os.symlink("real", link)
        gb.configure(gb.load_settings({"GRANDEBANANA_STATE": link}))
        self.assertEqual(gb.PROFILE, os.path.join(self.tmp, "real", "chrome-profile"))

    def test_file_then_environment(self):
        self.write({"GRANDEBANANA_ACCOUNT": "my-account", "GRANDEBANANA_PORT": "1111",  # numbers may be strings
                    "GRANDEBANANA_CHROME": "~/Chrome/Google Chrome", "GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE": True,
                    "GRANDEBANANA_NOTIFY_COMMAND": ["notify", "--x"], "GRANDEBANANA_NOTIFY_KEY_FILE": "~/key",
                    "GRANDEBANANA_KEEPALIVE_MINUTES": 5})
        settings = self.load()
        self.assertEqual((settings["GRANDEBANANA_PORT"], settings["GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE"]), (1111, True))
        self.assertEqual(settings["GRANDEBANANA_NOTIFY_COMMAND"], ["notify", "--x"])
        self.assertEqual(settings["_file"], self.file)
        gb.configure(settings)
        self.assertEqual((gb.ACCOUNT, gb.KEEPALIVE), ("my-account", 300))
        self.assertEqual(gb.CHROME, os.path.expanduser("~/Chrome/Google Chrome"))
        self.assertEqual(gb.NOTIFY_KEY_FILE, os.path.expanduser("~/key"))
        self.assertEqual(self.load(GRANDEBANANA_PORT="2222")["GRANDEBANANA_PORT"], 2222)
        self.assertEqual(self.load(GRANDEBANANA_PORT="")["GRANDEBANANA_PORT"], 1111)  # empty counts as not set
        self.assertIs(self.load(GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE="no")["GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE"], False)
        self.assertIs(self.load(GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE="1")["GRANDEBANANA_ALLOW_CHROME_VERSION_CHANGE"], True)

    def test_empty_values_in_the_file_count_as_not_set(self):
        self.write({"GRANDEBANANA_ACCOUNT": "", "GRANDEBANANA_PORT": None, "GRANDEBANANA_NOTIFY_KEY_HEADER": ""})
        settings = self.load()
        self.assertEqual((settings["GRANDEBANANA_ACCOUNT"], settings["GRANDEBANANA_PORT"],
                          settings["GRANDEBANANA_NOTIFY_KEY_HEADER"]), ("default", 18820, "Authorization"))

    def test_bad_settings_stop_with_a_message(self):
        for text in ("{not json", "[1, 2]", '{"GRANDEBANANA_PORT": "many"}'):
            self.write(text)
            with self.subTest(text), self.assertRaises(SystemExit) as stopped:
                self.load()
            self.assertIn(self.file, str(stopped.exception))
        self.write("{}")
        with self.assertRaises(SystemExit) as stopped:
            self.load(GRANDEBANANA_PORT="x")
        self.assertIn("GRANDEBANANA_PORT in the environment", str(stopped.exception))
        for account in ("../escape", "a/b", ".hidden", "-x"):
            with self.subTest(account), self.assertRaises(SystemExit):
                gb.configure(self.load(GRANDEBANANA_ACCOUNT=account))

    def test_settings_out_of_range_stop_with_a_message(self):
        for name, value in (("KEEPALIVE_MINUTES", 0.5), ("KEEPALIVE_MINUTES", 0), ("PORT", 70000), ("PORT", 0),
                            ("PORT", True), ("LIMIT_REST_MINUTES", -1)):
            self.write({f"GRANDEBANANA_{name}": value})
            with self.subTest(name=name, value=value), self.assertRaises(SystemExit):
                self.load()
        self.write({"GRANDEBANANA_NOTICE_GAP_HOURS": 0, "GRANDEBANANA_KEEPALIVE_MINUTES": 1.0})
        self.assertEqual((self.load()["GRANDEBANANA_NOTICE_GAP_HOURS"], self.load()["GRANDEBANANA_KEEPALIVE_MINUTES"]), (0, 1))

    def test_the_api_script_and_its_python_come_from_the_environment_only(self):
        """config.json must not be able to name a program for the server to run."""
        self.write({"GRANDEBANANA_API_SCRIPT": "/tmp/other.py", "GRANDEBANANA_API_PYTHON": "/tmp/other-python",
                    "GRANDEBANANA_PORT": 1111})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            settings = self.load()
        self.assertEqual((settings["GRANDEBANANA_API_SCRIPT"], settings["GRANDEBANANA_API_PYTHON"], settings["GRANDEBANANA_PORT"]),
                         ("", "", 1111))
        self.assertIn("GRANDEBANANA_API_SCRIPT is read from the environment only", err.getvalue())
        self.assertIn("GRANDEBANANA_API_PYTHON is read from the environment only", err.getvalue())
        gb.configure(settings)
        self.assertEqual((gb.API_SCRIPT, gb.API_PYTHON), (os.path.join(gb.HOME, "gemini_web_api.py"), sys.executable))
        with contextlib.redirect_stderr(io.StringIO()):
            gb.configure(self.load(GRANDEBANANA_API_SCRIPT="~/fake.py", GRANDEBANANA_API_PYTHON="/usr/bin/python3"))
        self.assertEqual((gb.API_SCRIPT, gb.API_PYTHON), (os.path.expanduser("~/fake.py"), "/usr/bin/python3"))

    def test_unknown_setting_is_named_and_ignored(self):
        self.write({"GRANDEBANANA_COLOUR": 1})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            settings = self.load()
        self.assertIn("unknown setting 'GRANDEBANANA_COLOUR'", err.getvalue())
        self.assertNotIn("GRANDEBANANA_COLOUR", settings)

    def test_usage_names_every_command(self):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["grandebanana"]), contextlib.redirect_stdout(out):
            self.assertEqual(gb.main(), 2)
        for word in ("draw", "status", "login", "serve", "ciz", "durum"):
            self.assertIn(word, out.getvalue())


# ---------------------------------------------------------------- server, client and the DevTools client

class ServerTests(Base):
    def serve(self):
        server = ThreadingHTTPServer(("127.0.0.1", self.port), gb.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def test_client_draws_through_the_server(self):
        self.write_jar("signed-in-0")
        self.serve()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gb.client(["a fox", "--out", self.path("out", "p", "fox.jpg"), "--ratio", "16:9", "--label", "proj"])
        answer = json.loads(out.getvalue())
        self.assertEqual((code, answer["ok"], answer["path"]), (0, True, self.path("out", "p", "fox.jpg")))
        self.assertEqual(self.lines("log.jsonl")[-1]["label"], "proj")

    def test_turkish_names_and_the_prompt_on_stdin(self):
        self.write_jar("signed-in-0")
        self.serve()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(sys, "stdin", io.StringIO("a fox\n")):
            code = gb.client(["--etiket", "bot", "--cikti", self.path("out", "p", "fox.jpg"), "--oran", "9:16"])
        answer = json.loads(out.getvalue())
        self.assertEqual((code, answer["ok"], answer["path"]), (0, True, self.path("out", "p", "fox.jpg")))
        self.assertEqual(self.lines("log.jsonl")[-1]["label"], "bot")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gb.client(["a fox", "--referans", self.path("out", "nope.jpg"), "--etiket", "bot"])  # out/: allowed, missing
        self.assertEqual(code, 1)
        self.assertIn("reference not found", json.loads(out.getvalue())["why"])
        self.assertEqual(len(self.api_calls("draw")), 1)

    def test_a_refused_output_path_is_an_answer(self):
        self.write_jar("signed-in-0")
        self.serve()
        with open(self.path("config.json"), "w", encoding="utf-8") as handle:
            handle.write("{}")
        for argv in (["a fox", "--out", self.path("config.json")], ["a fox", "--cikti", self.path("jar", "acct", "cookies.jpg")]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = gb.client(argv)
            answer = json.loads(out.getvalue())
            self.assertEqual((code, answer["ok"]), (1, False), answer)
        self.assertEqual((read(self.path("config.json")), self.api_calls("draw")), ("{}", []))

    def test_empty_prompt_is_refused(self):
        self.serve()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gb.client([" "])
        self.assertEqual((code, json.loads(out.getvalue())), (1, {"ok": False, "why": "empty prompt"}))

    def post(self, headers, body=b'{"prompt": "a fox"}', path="/draw"):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("POST" if body is not None else "GET", path, body=body, headers=headers)
            return conn.getresponse().status
        finally:
            conn.close()

    def test_requests_from_web_pages_are_refused(self):
        self.write_jar("signed-in-0")
        self.serve()
        json_type = {"Content-Type": "application/json"}
        self.assertEqual(self.post({**json_type, "Origin": "https://example.com"}), 403)
        self.assertEqual(self.post({**json_type, "Sec-Fetch-Site": "cross-site"}), 403)
        self.assertEqual(self.post({**json_type, "Host": f"rebound.example:{self.port}"}), 403)
        self.assertEqual(self.post({"Content-Type": "text/plain"}), 415)  # what a no-cors fetch can send
        self.assertEqual(self.post({**json_type, "Origin": "https://example.com"}, path="/ciz"), 403)
        self.assertEqual(self.post({**json_type, "Origin": "https://example.com"}, body=None, path="/status?fast=1"), 403)
        self.assertEqual(self.post({"Sec-Fetch-Site": "same-site"}, body=None, path="/health"), 403)
        self.assertEqual(self.post({**json_type, "Content-Length": str(2 << 20)}, body=b"{}"), 413)
        self.assertEqual(self.post(json_type, body=b"[1]"), 400)
        self.assertEqual(self.post({**json_type, "Content-Length": "-1"}, body=b"{}"), 400)
        self.assertEqual(self.post(json_type, path="/nowhere"), 404)
        self.assertEqual(self.api_calls("draw"), [])
        self.assertEqual(self.post(json_type), 200)  # a local program
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.putrequest("GET", "/health", skip_host=True)  # no Host at all (HTTP/1.0 style): not a browser
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 200)
        self.assertEqual(self.post({"Content-Type": "application/json; charset=utf-8", "Host": f"localhost:{self.port}"}, path="/ciz"), 200)
        self.assertEqual(len(self.api_calls("draw")), 2)

    def test_devtools_client(self):
        many = [{"name": f"c{i}", "value": "v" * 300, "domain": ".google.com", "path": "/"} for i in range(400)]
        with open(self.path("chrome-cookies.json"), "w", encoding="utf-8") as handle:
            json.dump(many, handle)
        self.start_chrome()
        self.assertEqual(len(gb.cdp("Storage.getCookies")["cookies"]), 400)  # 120 KB, sent in fragments
        with self.assertRaises(RuntimeError):
            gb.cdp("No.suchMethod")

    def health(self):
        try:
            return self.post({}, body=None, path="/health") == 200
        except OSError:
            return False

    def start_server(self):
        """The real server as its own process, with the fakes and nothing else from this environment."""
        env = self.clean_env(GRANDEBANANA_ACCOUNT="acct", GRANDEBANANA_PORT=str(self.port), GRANDEBANANA_CHROME=FAKE_CHROME,
                             GRANDEBANANA_CHROME_PORT=str(self.chrome_port), GRANDEBANANA_API_SCRIPT=FAKE_API,
                             GRANDEBANANA_API_PYTHON=sys.executable)
        server = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(HERE), "grandebanana.py"), "serve"], env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.procs.append(server)
        self.assertTrue(wait_until(lambda: self.health() or server.poll() is not None))
        self.assertIsNone(server.poll(), "the server did not start")
        return server

    def draw_in_the_background(self):
        def draw():
            with contextlib.suppress(OSError):
                self.post({"Content-Type": "application/json"})

        threading.Thread(target=draw, daemon=True).start()
        self.assertTrue(wait_until(lambda: gb.chrome_holder() is not None), "no export started")

    def test_the_server_process_takes_no_settings_from_the_tests_environment(self):
        os.environ["GRANDEBANANA_NOTIFY_URL"] = "http://127.0.0.1:9/a-real-hook"
        os.environ["GRANDEBANANA_NOTIFY_COMMAND"] = "/usr/bin/true"
        self.start_server()
        started = [e for e in self.lines("log.jsonl") if e.get("server") == "started"]
        self.assertEqual([e["notices"] for e in started], ["log only"])

    def test_stopping_the_server_ends_the_chrome_of_a_running_export(self):
        os.environ["FAKE_CHROME_MODE"] = "hang"
        server = self.start_server()
        self.draw_in_the_background()
        server.send_signal(signal.SIGTERM)
        self.assertEqual(server.wait(10), 0)
        self.assertNoChrome()
        self.assertTrue(any(e.get("server") == "stopped" for e in self.lines("log.jsonl")))

    def test_stopping_the_server_in_a_cookie_copy_puts_the_cookie_store_back(self):
        """The cookie copy's own clean-up never runs when the server exits under it."""
        self.cookie_store()  # the fake Chrome empties it at start, then hangs
        os.environ["FAKE_CHROME_MODE"] = "hang"
        server = self.start_server()
        self.draw_in_the_background()
        self.assertTrue(wait_until(lambda: gb._psid_count() == 0), "the fake Chrome did not empty the store")
        self.assertEqual(self.backups(), [".cookies-backup"])
        server.send_signal(signal.SIGTERM)
        self.assertEqual(server.wait(15), 0)
        self.assertNoChrome()
        self.assertEqual((gb._psid_count(), self.backups()), (2, []))
        self.assertTrue(any("was put back" in str(e.get("chrome")) for e in self.lines("log.jsonl")))

    def test_server_start_puts_back_a_store_that_an_unfinished_cookie_copy_left(self):
        """A server that was killed outright (SIGKILL, a crash) in a cookie copy: the next start settles it."""
        self.leave_backup()
        self.start_server()
        self.assertTrue(wait_until(lambda: self.backups() == []))
        self.assertEqual(gb._psid_count(), 2)
        self.assertTrue(any("was put back" in str(e.get("chrome")) for e in self.lines("log.jsonl")))

    def test_login_refuses_over_ssh_and_while_a_chrome_holds_the_profile(self):
        def login():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                return gb.login(), out.getvalue()

        holder = self.start_chrome(headless=False, port=False)
        code, said = login()
        self.assertEqual(code, 2)
        self.assertIn(f"already has the profile open (pid {holder.pid}", said)
        os.killpg(holder.pid, signal.SIGKILL)
        holder.wait(5)
        os.environ["SSH_CONNECTION"] = "10.0.0.1 1 10.0.0.2 22"
        code, said = login()
        self.assertEqual(code, 2)
        self.assertIn("SSH", said)
        self.assertEqual(len(self.chrome_starts()), 1)  # only the one this test started

    def test_devtools_client_keeps_one_deadline_for_the_call(self):
        """A peer that trickles one byte at a time cannot stretch a call past its timeout."""
        listener = socket.create_server(("127.0.0.1", self.chrome_port))
        self.addCleanup(listener.close)

        def trickle():
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                request = conn.recv(4096)
                if b"Upgrade" not in request:
                    body = json.dumps({"webSocketDebuggerUrl": f"ws://127.0.0.1:{self.chrome_port}/devtools/browser/x"}).encode()
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)
                    conn.close()
                    continue
                conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n\x81\x7e\xff")
                with contextlib.suppress(OSError):
                    for _ in range(100):
                        time.sleep(0.2)
                        conn.sendall(b" ")
                conn.close()

        threading.Thread(target=trickle, daemon=True).start()
        started = time.time()
        with self.assertRaises(TimeoutError):
            gb.cdp("Storage.getCookies", timeout=1)
        self.assertLess(time.time() - started, 2.5)

    def test_devtools_client_gives_up_on_time(self):
        os.environ["FAKE_CHROME_MODE"] = "stubborn"
        self.start_chrome()
        started = time.time()
        with self.assertRaises(TimeoutError):
            gb.cdp("Browser.close", timeout=1)
        self.assertLess(time.time() - started, 3)


if __name__ == "__main__":
    unittest.main()
