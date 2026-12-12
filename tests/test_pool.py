"""Tests for several accounts in grandebanana.py: the pool file, the dispatcher, --account, the first sign-in of a new
instance, the counts per account and the guard that keeps one Google account in one instance.

Same fakes as test_grandebanana.py (no network beyond 127.0.0.1, no real Chrome, no Google account, no real
cookies), plus small fake servers that stand in for other accounts' servers.
Run from the repo root: python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from test_grandebanana import FAKE_API, FAKE_CHROME, Base, free_port, wait_until

import grandebanana as gb


class FakeInstance:
    """Another account's server: /status?fast=1 answers self.status, POST /draw takes self.answers one by one
    (a picture when none are left), after self.delay seconds."""

    def __init__(self, test, name, **status):
        self.name, self.port, self.chrome_port = name, free_port(), free_port()
        self.status = {"ok": True, "busy": False, "limited": False, "account": name, "queue": 0,
                       "usage": {"pictures_5h": 0}, "summary": "ready", "ready": True, **status}
        self.answers, self.draws, self.delay, self.paths = [], [], 0, []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, data):
                body = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                self._send(fake.status)

            def do_POST(self):  # noqa: N802
                request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                fake.draws.append(request)
                fake.paths.append(self.path)
                time.sleep(fake.delay)
                default = ({"ok": True, "text": f"an answer from {fake.name}", "model": "gemini-karbon"} if self.path == "/ask"
                           else {"ok": True, "path": f"/pictures/{fake.name}.jpg"})
                self._send(fake.answers.pop(0) if fake.answers else default)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)


class PoolBase(Base):
    """A pool file in the temp folder; this test's own state folder (the "acct" instance) is its first entry."""

    def setUp(self):
        super().setUp()
        self.pool_path = self.path("pool.json")
        env = mock.patch.dict(os.environ, {"GRANDEBANANA_POOL": self.pool_path})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GRANDEBANANA_STATE", None)
        self.config(self.tmp, "acct", self.port, self.chrome_port)

    def config(self, state, account, port, chrome_port):
        os.makedirs(state, exist_ok=True)
        with open(os.path.join(state, "config.json"), "w", encoding="utf-8") as handle:
            json.dump({"GRANDEBANANA_ACCOUNT": account, "GRANDEBANANA_PORT": port, "GRANDEBANANA_CHROME_PORT": chrome_port},
                      handle)
        return state

    def instance(self, name, **status):
        """A fake server for another account, with its state folder in the temp folder."""
        fake = FakeInstance(self, name, **status)
        fake.state = self.config(os.path.join(self.others, f"state-{name}"), name, fake.port, fake.chrome_port)
        return fake

    @property
    def others(self):
        """A folder beside this test's state folder for the other accounts' state folders, as they lie side by side
        in an install."""
        folder = f"{self.tmp}-others"
        if not os.path.isdir(folder):
            os.makedirs(folder)
            self.addCleanup(subprocess.run, ["/bin/rm", "-rf", folder], check=False)
        return folder

    def pool(self, *states):
        with open(self.pool_path, "w", encoding="utf-8") as handle:
            json.dump({"instances": [os.path.relpath(s, self.tmp) for s in states]}, handle)

    def signed_in(self, profile, *emails):
        """A profile's Preferences as Chrome writes them once Google accounts are signed in."""
        os.makedirs(os.path.join(profile, "Default"), exist_ok=True)
        with open(os.path.join(profile, "Default", "Preferences"), "w", encoding="utf-8") as handle:
            json.dump({"account_info": [{"email": e, "gaia": "made-up"} for e in emails]}, handle)

    def cli(self, function, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = function(list(argv))
        return code, json.loads(out.getvalue().strip().splitlines()[-1])

    def serve(self):
        """This test's own instance as a real server, in this process."""
        server = ThreadingHTTPServer(("127.0.0.1", self.port), gb.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)


# ---------------------------------------------------------------- the pool file

class PoolFileTests(PoolBase):
    def test_instances_in_order_with_their_own_settings(self):
        other = self.config(self.path("second"), "Second@Gmail.com", 18900, 18901)
        self.pool(self.tmp, other)
        os.environ["GRANDEBANANA_PORT"] = "1"  # the caller's environment is not an instance's setting
        pool = gb.load_pool()
        self.assertEqual([(i["name"], i["state"], i["port"], i["chrome_port"]) for i in pool],
                         [("acct", self.tmp, self.port, self.chrome_port), ("Second@Gmail.com", other, 18900, 18901)])
        self.assertEqual(gb.pool_states(), [self.tmp, other])

    def test_no_pool_file_is_no_pool(self):
        self.assertIsNone(gb.load_pool())
        self.assertEqual(gb.pool_states(), [])
        self.assertEqual(gb.pool_for(), (None, None))

    def test_one_account_one_instance(self):
        """Two instances that share an account (whatever its case or @domain), a state folder or a port stop."""
        for account, port, chrome_port, same in (("ACCT@gmail.com", 18900, 18901, False), ("other", self.port, 18901, False),
                                                 ("other", 18900, self.port, False), ("other", 18900, 18901, True)):
            other = self.tmp if same else self.config(self.path("second"), account, port, chrome_port)
            self.pool(self.tmp, other)
            with self.assertRaises(SystemExit) as caught:
                gb.load_pool()
            self.assertIn("one account, one instance", str(caught.exception))

    def test_a_file_that_is_not_a_pool(self):
        for text in ("[]", '{"instances": []}', '{"instances": [1]}', "not json"):
            with open(self.pool_path, "w", encoding="utf-8") as handle:
                handle.write(text)
            with self.assertRaises(SystemExit):
                gb.load_pool()
            self.assertEqual(gb.pool_states(), [])

    def test_who_the_command_line_talks_to(self):
        fake = self.instance("second")
        self.pool(self.tmp, fake.state)
        pool, chosen = gb.pool_for()
        self.assertEqual(([i["name"] for i in pool], chosen), (["acct", "second"], None))  # the dispatcher
        self.assertEqual(gb.pool_for("SECOND")[1]["port"], fake.port)
        with self.assertRaises(SystemExit) as caught:
            gb.pool_for("nobody")
        self.assertIn("there: acct, second", str(caught.exception))
        with mock.patch.dict(os.environ, {"GRANDEBANANA_STATE": self.tmp}):  # a state named outright: that server only
            self.assertEqual(gb.pool_for(), (None, None))
            self.assertEqual(gb.pool_for("second")[1]["name"], "second")
        self.pool(fake.state)  # this command line's own state folder is not in the pool: its own server only
        self.assertEqual(gb.pool_for(), (None, None))

    def test_a_server_whose_account_an_earlier_instance_has_does_not_start(self):
        first = self.config(self.path("first"), "ACCT", 18900, 18901)
        self.pool(first, self.tmp)
        self.assertIn("one account, one instance", gb._account_clash())
        self.pool(self.tmp, first)  # the first one in the pool keeps running
        self.assertIsNone(gb._account_clash())

    def test_the_real_server_refuses_to_start_on_an_account_clash(self):
        first = self.config(self.path("first"), "acct", 18900, 18901)
        self.pool(first, self.tmp)
        env = self.clean_env(GRANDEBANANA_POOL=self.pool_path, GRANDEBANANA_CHROME=FAKE_CHROME, GRANDEBANANA_API_SCRIPT=FAKE_API,
                             GRANDEBANANA_API_PYTHON=sys.executable)
        run = subprocess.run([sys.executable, os.path.join(os.path.dirname(gb.__file__), "grandebanana.py"), "serve"],
                             env=env, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("one account, one instance", run.stderr)
        self.assertTrue(any(e.get("server") == "refused" for e in self.lines("log.jsonl")))

    def test_no_picture_goes_into_another_accounts_state_folder_outside_its_out(self):
        fake = self.instance("second")
        self.pool(self.tmp, fake.state)
        for name in ("config.jpg", os.path.join("jar", "second", "x.jpg"), os.path.join("chrome-profile", "x.jpg")):
            self.assertIn("state folder of another account", gb.out_problem(os.path.join(fake.state, name)))
        self.assertIsNone(gb.out_problem(os.path.join(fake.state, "out", "chat", "x.jpg")))
        self.assertIn("state folder of another account", gb.ref_problem(os.path.join(fake.state, "jar", "x.png")))
        self.assertIsNone(gb.ref_problem(os.path.join(fake.state, "out", "x.png")))
        self.write_jar("signed-in-0")
        result = gb.draw("a fox", out=os.path.join(fake.state, "config.jpg"))
        self.assertFalse(result["ok"])
        self.assertEqual(self.api_calls("draw"), [])


# ---------------------------------------------------------------- the dispatcher and --account

class DispatchTests(PoolBase):
    """This test's own instance has no server here (it does not answer); two fake accounts do."""

    def setUp(self):
        super().setUp()
        self.a, self.b = self.instance("a"), self.instance("b")
        self.pool(self.tmp, self.a.state, self.b.state)

    def draw(self, *argv):
        return self.cli(gb.client, "a fox", "--label", "proj", *argv)

    def test_an_idle_account_with_the_fewest_recent_pictures(self):
        self.a.status["usage"] = {"pictures_5h": 5}
        self.b.status["usage"] = {"pictures_5h": 2}
        code, answer = self.draw()
        self.assertEqual((code, answer["ok"], answer["account"], answer["path"]), (0, True, "b", "/pictures/b.jpg"))
        self.assertEqual((len(self.a.draws), len(self.b.draws)), (0, 1))
        self.assertEqual(self.b.draws[0]["label"], "proj")

    def test_the_pool_order_breaks_a_tie(self):
        self.assertEqual(self.draw()[1]["account"], "a")

    def test_a_busy_account_is_passed_over(self):
        self.a.status.update(busy=True, queue=1)
        self.b.status["usage"] = {"pictures_5h": 40}
        self.assertEqual(self.draw()[1]["account"], "b")

    def later(self, seconds, change):
        timer = threading.Timer(seconds, change)
        timer.start()
        self.addCleanup(timer.cancel)

    def test_with_all_busy_the_request_waits_for_the_first_account_that_is_free(self):
        self.a.status.update(busy=True, queue=1)
        self.b.status.update(busy=True, queue=3)
        self.later(1.5, lambda: self.b.status.update(busy=False, queue=0))  # b ends first, though its queue was longer
        with mock.patch.object(gb, "LINE_POLL", 0.2):
            started = time.time()
            self.assertEqual(self.draw()[1]["account"], "b")
        self.assertGreater(time.time() - started, 1.4)
        self.assertEqual(gb._read_json(os.path.join(self.tmp, ".pool-line.json"), None), [])

    def test_after_line_max_the_request_queues_on_the_best_busy_account(self):
        self.a.status.update(busy=True, queue=2)
        self.b.status.update(busy=True, queue=1)
        with mock.patch.object(gb, "LINE_POLL", 0.2), mock.patch.object(gb, "LINE_MAX", 0.5):
            self.assertEqual(self.draw()[1]["account"], "b")

    def test_requests_waiting_in_the_line_get_the_free_accounts_in_the_order_they_came(self):
        self.a.status.update(busy=True, queue=1)
        self.b.status.update(busy=True, queue=1)
        got = []

        def one(prompt):
            got.append((prompt, gb.dispatch(gb.load_pool(), json.dumps({"prompt": prompt}).encode())[0]["account"]))

        with mock.patch.object(gb, "LINE_POLL", 0.1):
            first = threading.Thread(target=one, args=("first",))
            first.start()
            path = os.path.join(self.tmp, ".pool-line.json")
            self.assertTrue(wait_until(lambda: len(gb._read_json(path, [])) == 1))
            second = threading.Thread(target=one, args=("second",))
            second.start()
            self.assertTrue(wait_until(lambda: len(gb._read_json(path, [])) == 2))
            time.sleep(0.5)
            self.b.delay = 3  # b stays taken while the first request runs on it
            self.b.status.update(busy=False, queue=0)  # one free account: the request that came first gets it
            claims = os.path.join(self.tmp, ".pool-claims.json")
            self.assertTrue(wait_until(lambda: "b" in gb._read_json(claims, {})))
            self.assertEqual(self.b.draws[0]["prompt"], "first")
            self.a.status.update(busy=False, queue=0)
            first.join(10)
            second.join(10)
        self.assertEqual(sorted(got), [("first", "b"), ("second", "a")])

    def test_the_account_with_the_most_credits_left_first(self):
        self.a.status["credits"] = {"tier": "PRO", "left": 2300}
        self.b.status["credits"] = {"tier": "ULTRA", "left": 47000}
        self.assertEqual(self.draw()[1]["account"], "b")
        self.b.status["credits"] = {"tier": "ULTRA", "left": None}  # unknown: after an Ultra, before a Pro
        self.assertEqual(self.draw()[1]["account"], "b")
        self.a.status["credits"] = {"tier": "ULTRA", "left": 47500}
        self.assertEqual(self.draw()[1]["account"], "a")

    def test_an_account_short_of_credits_is_used_only_when_no_other_can_take_the_request(self):
        self.a.status["credits"] = {"left": 20}
        self.b.status.update(busy=True, queue=1, credits={"left": 30000})
        self.later(1, lambda: self.b.status.update(busy=False, queue=0))
        with mock.patch.object(gb, "LINE_POLL", 0.2):
            self.assertEqual(self.draw()[1]["account"], "b")  # a picture (25 credits) waits for b
        self.b.status.update(busy=True, queue=1)
        self.assertEqual(self.ask("--model", "hydrogen")[1]["account"], "a")  # a question (10) does not wait
        self.b.status.update(busy=False, queue=0)
        self.b.status["credits"] = {"left": 10}
        self.assertEqual(self.draw()[1]["account"], "a")  # all short: still tried, Gemini says the last word

    def test_a_question_goes_only_to_accounts_with_its_model(self):
        self.a.status["credits"] = {"left": 2400, "models": ["gemini-4-hydrogen", "gemini-neon", "gemini-otomatik"]}
        self.b.status["credits"] = {"left": 100, "models": ["gemini-4-hydrogen", "gemini-karbon"]}
        self.assertEqual(self.ask()[1]["account"], "b")  # karbon by default
        self.assertEqual(self.ask("--model", "Gemini 4 Carbon")[1]["account"], "b")
        self.assertEqual(self.ask("--model", "auto")[1]["account"], "a")
        self.assertEqual(self.a.paths, ["/ask"])
        self.b.status.update(busy=True, queue=1)
        self.later(1, lambda: self.b.status.update(busy=False, queue=0))
        with mock.patch.object(gb, "LINE_POLL", 0.2):
            self.assertEqual(self.ask()[1]["account"], "b")  # waits for the account with Karbon
        self.assertEqual(self.a.paths, ["/ask"])
        self.b.status["credits"]["models"] = ["gemini-neon"]  # no account says it has it: the library decides
        self.assertEqual(self.ask()[1]["account"], "a")

    def test_has_model(self):
        names = ["gemini-otomatik", "gemini-4-hydrogen", "gemini-neon", "gemini-karbon"]
        for wanted in ("karbon", "carbon", "gemini-4-karbon", "4 Carbon", "neon", "gemini-4-neon", "hydrogen",
                       "gemini-4-hydrogen", "auto", "otomatik", "", "default"):
            self.assertTrue(gb.has_model(names, wanted), wanted)
        self.assertFalse(gb.has_model(["gemini-neon", "gemini-otomatik"], "karbon"))
        self.assertTrue(gb.has_model(None, "karbon"))

    def test_an_older_server_without_a_queue_counts_busy_as_one(self):
        del self.a.status["queue"]
        self.a.status["busy"] = True
        del self.b.status["queue"]
        self.assertEqual(self.draw()[1]["account"], "b")

    def test_a_limit_or_a_sign_out_sends_the_request_to_the_next_account(self):
        for flag in ("limit", "login"):
            self.a.answers = [{"ok": False, flag: True, "why": f"{flag} on a"}]
            code, answer = self.draw()
            self.assertEqual((code, answer["ok"], answer["account"]), (0, True, "b"), flag)
        self.assertEqual((len(self.a.draws), len(self.b.draws)), (2, 2))

    def ask(self, *argv):
        return self.cli(gb.ask_client, "2+2?", *argv)

    def test_a_question_goes_to_an_idle_account_with_karbon_by_default(self):
        self.a.status.update(busy=True, queue=1)
        code, answer = self.ask()
        self.assertEqual((code, answer), (0, {"ok": True, "text": "an answer from b", "model": "gemini-karbon", "account": "b"}))
        self.assertEqual((self.b.paths, self.b.draws[0]["model"]), (["/ask"], "karbon"))

    def test_a_resting_image_limit_does_not_keep_a_question_out(self):
        self.a.status.update(limited=True, limit={"until": "2026-12-12 23:00:00"})
        self.assertEqual(self.ask("--model", "neon")[1]["account"], "a")
        self.assertEqual(self.a.draws[0]["model"], "neon")

    def test_a_question_limit_or_a_model_the_account_lacks_goes_to_the_next_account(self):
        for flag in ("limit", "bad_model"):
            self.a.answers = [{"ok": False, flag: True, "why": f"{flag} on a"}]
            self.assertEqual(self.ask()[1]["account"], "b", flag)
        self.a.answers = [{"ok": False, "bad_model": True, "why": "Unknown model name"}]
        code, answer = self.ask("--model", "gpt", "--account", "a")
        self.assertEqual((code, answer["bad_model"], answer["account"]), (1, True, "a"))

    def test_a_question_turned_down_goes_to_the_next_account_at_once(self):
        self.a.answers = [{"ok": False, "refused": True, "why": "the model turned the request down: dil modeliyim"}]
        code, answer = self.ask()
        self.assertEqual((code, answer["ok"], answer["account"]), (0, True, "b"))
        self.assertNotIn("fallback", answer)

    def test_a_question_every_account_turns_down_is_answered_by_hydrogen(self):
        down = {"ok": False, "refused": True, "why": "the model turned the request down: dil modeliyim"}
        self.a.answers = [dict(down)]
        self.b.answers = [dict(down)]
        code, answer = self.ask()
        self.assertEqual((code, answer["ok"]), (0, True))
        self.assertIn("gemini-4-hydrogen answered", answer["fallback"])
        asked = [d["model"] for d in self.a.draws + self.b.draws]
        self.assertEqual(sorted(asked), ["gemini-4-hydrogen", "karbon", "karbon"])

    def test_hydrogen_turned_down_is_not_asked_again(self):
        down = {"ok": False, "refused": True, "why": "the model turned the request down"}
        self.a.answers = [dict(down)]
        self.b.answers = [dict(down)]
        code, answer = self.ask("--model", "gemini-4-hydrogen")
        self.assertEqual((code, answer["ok"], answer.get("refused")), (1, False, True))
        self.assertEqual(len(self.a.draws + self.b.draws), 2)

    def test_a_model_no_account_has_is_said_as_such(self):
        self.a.answers = [{"ok": False, "bad_model": True, "why": "Unknown model name: 'gpt'"}]
        self.b.answers = [{"ok": False, "bad_model": True, "why": "Unknown model name: 'gpt'"}]
        code, answer = self.ask("--model", "gpt")
        self.assertEqual((code, answer["ok"], answer.get("bad_model")), (1, False, True))
        self.assertIn("no account can answer now", answer["why"])

    def test_files_go_with_the_question_as_absolute_paths(self):
        code, answer = self.ask("--file", "clip.mp4", "--referans", "/pics/a.jpg", "--model", "hydrogen")
        self.assertEqual(code, 0)
        self.assertEqual(self.a.draws[0]["files"], [os.path.abspath("clip.mp4"), "/pics/a.jpg"])

    def test_plain_prints_only_the_text(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = gb.ask_client(["2+2?", "--plain", "--hesap", "b"])
        self.assertEqual((code, out.getvalue()), (0, "an answer from b\n"))

    def test_a_refusal_or_another_failure_is_the_answer(self):
        for failure in ({"ok": False, "refused": True, "why": "refused"}, {"ok": False, "why": "library: x; page: y"}):
            self.a.answers = [failure]
            code, answer = self.draw()
            self.assertEqual((code, answer), (1, {**failure, "account": "a"}))
        self.assertEqual(self.b.draws, [])

    def test_resting_waiting_and_signed_out_accounts_are_passed_over(self):
        self.a.status.update(limited=True, limit={"until": "2026-12-04 23:00:00"})
        self.b.status.update(awaiting_login=True, summary="not ready: b is not signed in yet: sign in with ...")
        code, answer = self.draw()
        self.assertEqual((code, answer["ok"]), (1, False))
        self.assertNotIn("limit", answer)  # this test's own server does not answer: not only resting ones are left
        for said in ("acct: the server does not answer", "a: image limit reached, resting until 2026-12-04 23:00:00",
                     "b: b is not signed in yet"):
            self.assertIn(said, answer["why"])
        self.assertEqual((self.a.draws, self.b.draws), ([], []))
        self.b.status.update(awaiting_login=False, signed_out=True, summary="not ready: the profile is signed out (...)")
        self.assertIn("b: the profile is signed out", self.draw()[1]["why"])

    def test_with_every_signed_in_account_resting_it_is_a_limit(self):
        self.pool(self.a.state, self.b.state, self.tmp)
        gb._write_json(gb.LIMIT_FILE, {"until": time.time() + 600})
        self.serve()
        self.write_jar("signed-in-0")
        self.a.status.update(limited=True)
        self.b.answers = [{"ok": False, "limit": True, "why": "limit on b"}]
        code, answer = self.draw()
        self.assertEqual((code, answer["ok"], answer["limit"], answer["account"]), (1, False, True, "b"))
        self.assertIn("b: limit on b", answer["why"])
        self.assertEqual(self.api_calls("draw"), [])

    def test_no_server_answering_is_exit_2(self):
        self.a.server.shutdown()
        self.a.server.server_close()
        self.b.server.shutdown()
        self.b.server.server_close()
        code, answer = self.draw()
        self.assertEqual((code, answer["ok"]), (2, False))
        self.assertIn("no account can draw now", answer["why"])

    def test_an_account_that_stops_answering_mid_request_passes_it_on(self):
        self.a.status["usage"] = {"pictures_5h": 0}
        self.b.status["usage"] = {"pictures_5h": 9}
        with mock.patch.object(gb, "_post", side_effect=[({"ok": False, "why": "server: reset"}, 2),
                                                         ({"ok": True, "path": "/p.jpg"}, 0)]) as post:
            code, answer = self.draw()
        self.assertEqual((code, answer["account"]), (0, "b"))
        self.assertEqual([call.args[0] for call in post.call_args_list], [self.a.port, self.b.port])

    def test_another_command_lines_claim_counts_as_a_running_request(self):
        sleeper = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(sleeper.wait)
        self.addCleanup(sleeper.kill)
        gb._write_json(os.path.join(self.tmp, ".pool-claims.json"), {"a": [[sleeper.pid, time.time()]],
                                                                     "b": [[999999, time.time()], [os.getpid(), 0]]})
        self.b.status["usage"] = {"pictures_5h": 30}
        self.assertEqual(self.draw()[1]["account"], "b")  # a gone process and an old claim do not count
        sleeper.kill()
        sleeper.wait()
        self.assertEqual(self.draw()[1]["account"], "a")
        self.assertEqual(gb._read_json(os.path.join(self.tmp, ".pool-claims.json"), None), {})

    def test_two_command_lines_at_once_get_two_accounts(self):
        self.a.delay = self.b.delay = 1
        answers = []

        def one():
            answers.append(gb.dispatch(gb.load_pool(), json.dumps({"prompt": "a fox"}).encode())[0]["account"])

        threads = [threading.Thread(target=one) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(sorted(answers), ["a", "b"])

    def test_account_option_and_its_turkish_name(self):
        for option in ("--account", "--hesap"):
            code, answer = self.draw(option, "B")
            self.assertEqual((code, answer["account"]), (0, "b"))
        self.a.status["limited"] = True  # a named account is asked even when the dispatcher would pass it over
        self.a.answers = [{"ok": False, "limit": True, "why": "limit on a"}]
        code, answer = self.draw("--account", "a")
        self.assertEqual((code, answer["limit"], answer["account"], len(self.b.draws)), (1, True, "a", 2))
        code, answer = self.draw("--account", "nobody")
        self.assertEqual((code, answer["ok"]), (1, False))
        self.assertIn("no account 'nobody'", answer["why"])

    def test_without_a_pool_the_answer_is_as_before(self):
        os.remove(self.pool_path)
        self.write_jar("signed-in-0")
        self.serve()
        code, answer = self.draw("--out", self.path("out", "fox.jpg"))
        self.assertEqual((code, answer), (0, {"ok": True, "path": self.path("out", "fox.jpg"), "full": True, "tries": 1}))


# ---------------------------------------------------------------- a new instance's first sign-in

SIGN_IN = """#!/usr/bin/env python3
# Stands in for Chrome in `grandebanana login`: "signs in" the profile to the accounts in FAKE_SIGN_IN, then quits.
import json, os, sys
profile = [a.split("=", 1)[1] for a in sys.argv if a.startswith("--user-data-dir=")][0]
os.makedirs(os.path.join(profile, "Default"), exist_ok=True)
emails = [e for e in os.environ.get("FAKE_SIGN_IN", "").split(",") if e]
with open(os.path.join(profile, "Default", "Preferences"), "w") as handle:
    json.dump({"account_info": [{"email": e} for e in emails]}, handle)
open(os.path.join(profile, "Last Version"), "w").write("158.0.0.0")
"""


class FirstSignInTests(PoolBase):
    def setUp(self):
        super().setUp()
        open(gb.AWAIT_FILE, "w").close()

    def test_a_waiting_instance_starts_no_chrome_sends_no_notice_and_draws_nothing(self):
        result = gb.draw("a fox", out=self.path("out", "fox.jpg"))
        self.assertEqual((result["ok"], result["login"]), (False, True))
        self.assertIn("acct is not signed in yet: sign in with `grandebanana login --account acct`", result["why"])
        self.assertEqual(gb.keepalive_once(), "waiting for the first sign-in")
        self.assertEqual((self.chrome_starts(), self.api_calls("draw"), self.api_calls("check"), self.notices()), ([], [], [], []))
        report = gb.status_report(probe=False)
        self.assertEqual((report["ready"], report["awaiting_login"]), (False, True))
        self.assertIn("not signed in yet", report["summary"])
        self.assertNotIn("no signed-in cookies", report["summary"])  # one line for one cause
        self.assertEqual(gb.usage()["requests"], 0)

    def test_a_signed_in_profile_ends_the_wait(self):
        self.signed_in(gb.PROFILE, "ACCT@gmail.com")
        self.assertIsNone(gb.awaiting_login())
        self.assertFalse(os.path.exists(gb.AWAIT_FILE))
        self.assertTrue(gb.draw("a fox", out=self.path("out", "fox.jpg"))["ok"])  # the cookies come from Chrome now
        self.assertEqual(len(self.chrome_starts()), 1)

    def test_the_wait_goes_on_for_another_account_an_account_of_another_instance_or_an_open_chrome(self):
        self.signed_in(gb.PROFILE, "someone@gmail.com")
        self.assertIn("signed in to someone@gmail.com, not to acct", gb.awaiting_login())
        other = self.config(os.path.join(self.others, "second"), "second", 18900, 18901)
        self.pool(self.tmp, other)
        self.signed_in(os.path.join(other, "chrome-profile"), "acct@gmail.com")
        self.signed_in(gb.PROFILE, "acct@gmail.com")
        self.assertIn("which the instance in", gb.awaiting_login())
        self.signed_in(os.path.join(other, "chrome-profile"), "second@gmail.com")
        self.start_chrome(headless=False, port=False)
        self.assertIn("still open in Chrome", gb.awaiting_login())
        self.assertTrue(os.path.exists(gb.AWAIT_FILE))

    def test_login_waits_for_chrome_then_says_who_signed_in(self):
        script = self.path("sign-in.py")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write(SIGN_IN)
        os.chmod(script, 0o755)
        with mock.patch.object(gb, "CHROME", script):
            for emails, code, said in (("", 1, "not signed in to a Google account"), ("other@gmail.com", 1, "not to acct")):
                os.environ["FAKE_SIGN_IN"] = emails
                self.assertEqual(self.cli(gb.login)[0], code)
                self.assertIn(said, self.cli(gb.login)[1]["why"])
                self.assertTrue(os.path.exists(gb.AWAIT_FILE))
            os.environ["FAKE_SIGN_IN"] = "acct@gmail.com"
            code, answer = self.cli(gb.login)
        self.assertEqual((code, answer["ok"], answer["account"], answer["profile_accounts"]), (0, True, "acct", ["acct@gmail.com"]))
        self.assertFalse(os.path.exists(gb.AWAIT_FILE))

    def test_login_of_another_account_of_the_pool(self):
        script = self.path("sign-in.py")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write(SIGN_IN)
        os.chmod(script, 0o755)
        second = os.path.join(self.others, "second")
        os.makedirs(second)
        with open(os.path.join(second, "config.json"), "w", encoding="utf-8") as handle:
            json.dump({"GRANDEBANANA_ACCOUNT": "second", "GRANDEBANANA_PORT": 18900, "GRANDEBANANA_CHROME_PORT": 18901,
                       "GRANDEBANANA_CHROME": script}, handle)
        open(os.path.join(second, "awaiting-login"), "w").close()
        self.pool(self.tmp, second)
        self.signed_in(gb.PROFILE, "acct@gmail.com")
        os.environ["FAKE_SIGN_IN"] = "acct@gmail.com"  # the account of the other instance: refused
        code, answer = self.cli(gb.login, "--hesap", "second")
        self.assertEqual(code, 1)
        self.assertIn("one account, one instance", answer["why"])
        os.environ["FAKE_SIGN_IN"] = "second@gmail.com"
        code, answer = self.cli(gb.login, "--account", "second")
        self.assertEqual((code, answer["account"]), (0, "second"))
        self.assertFalse(os.path.exists(os.path.join(second, "awaiting-login")))
        self.assertTrue(os.path.exists(os.path.join(second, "chrome-profile", "Default", "Preferences")))


# ---------------------------------------------------------------- what each account reports

class AccountStatusTests(PoolBase):
    def test_counts_of_the_day(self):
        self.write_jar("signed-in-0")
        for _ in range(2):
            self.assertTrue(gb.draw("a fox", out=self.path("out", "fox.jpg"))["ok"])
        self.plan(draw=[{"ok": False, "refused": True, "why": "no"}, {"ok": False, "limit": True, "why": "limit: quota"}])
        gb.draw("a fox", out=self.path("out", "fox.jpg"), via="api")
        gb.draw("a fox", out=self.path("out", "fox.jpg"), via="api")
        gb.draw("a fox", out=self.path("out", "fox.jpg"))  # resting: never sent, not counted
        counts = gb.status_report(probe=False)["usage"]
        self.assertEqual(counts, {"day": time.strftime("%Y-%m-%d"), "requests": 4, "pictures": 2, "failed": 2,
                                  "limit_hits": 1, "pictures_5h": 2})
        gb._write_json(gb.USAGE_FILE, {"day": "2000-01-01", "requests": 9, "pictures": 9, "recent": [time.time() - 6 * 3600]})
        self.assertEqual({k: v for k, v in gb.usage().items() if k != "day"},
                         {"requests": 0, "pictures": 0, "failed": 0, "limit_hits": 0, "pictures_5h": 0, "recent": []})

    def test_queue_while_requests_wait(self):
        import urllib.request
        self.write_jar("signed-in-0")
        self.serve()
        body = json.dumps({"prompt": "a fox", "out": self.path("out", "fox.jpg")}).encode()

        def post():
            request = urllib.request.Request(f"http://127.0.0.1:{self.port}/draw", data=body,
                                             headers={"Content-Type": "application/json"})
            urllib.request.urlopen(request, timeout=30).read()

        def queue():
            return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/status?fast=1", timeout=10).read())["queue"]

        with gb.DRAW_LOCK:
            threads = [threading.Thread(target=post) for _ in range(2)]
            for thread in threads:
                thread.start()
            self.assertTrue(wait_until(lambda: queue() == 2))
        for thread in threads:
            thread.join(30)
        self.assertEqual(queue(), 0)

    def test_a_profile_found_signed_out_is_reported_and_passed_over(self):
        self.write_jar("guest-0")
        gb.remember(export={"ok": False, "kind": "login", "why": "the Chrome profile is signed out (no __Secure-1PSID cookie)"},
                    session={"state": "guest", "status": "UNAUTHENTICATED"})
        report = gb.status_report(probe=False)
        self.assertTrue(report["signed_out"])
        self.assertIn("the profile is signed out", report["summary"])
        self.assertNotIn("session: guest", report["summary"])
        gb.remember(export={"ok": True, "kind": "", "why": "31 cookies copied from Chrome"})
        self.assertFalse(gb.status_report(probe=False)["signed_out"])

    def test_a_profile_of_another_account_or_shared_with_another_instance_is_a_warning(self):
        self.signed_in(gb.PROFILE, "someone@gmail.com")
        self.assertIn("the profile is signed in to someone@gmail.com, not to acct", gb.status_report(probe=False)["warnings"])
        other = self.config(os.path.join(self.others, "second"), "second", 18900, 18901)
        self.pool(self.tmp, other)
        self.signed_in(gb.PROFILE, "acct@gmail.com")
        self.signed_in(os.path.join(other, "chrome-profile"), "acct@gmail.com")
        report = gb.status_report(probe=False)
        self.assertEqual(report["profile_accounts"], ["acct@gmail.com"])
        self.assertTrue(any("one account, one instance" in w for w in report["warnings"]), report["warnings"])

    def test_status_of_the_pool_and_of_one_account(self):
        self.write_jar("signed-in-0")
        gb.remember(session={"state": "signed-in", "status": "AVAILABLE", "source": "probe"})
        self.serve()
        second = self.instance("second", ready=False, summary="not ready: second is not signed in yet", warnings=["w"])
        third = self.instance("third")
        third.server.shutdown()
        third.server.server_close()
        self.pool(self.tmp, second.state, third.state)
        code, report = self.cli(gb.status_command, "--fast")
        self.assertEqual((code, report["ok"], report["ready"]), (0, True, True))
        self.assertTrue(report["summary"].startswith("ready (acct); not ready: second: second is not signed in yet; third: "),
                        report["summary"])
        self.assertIn("the server is not running", report["summary"])
        self.assertEqual([r["account"] for r in report["accounts"]], ["acct", "second", "third"])
        self.assertIn("second: w", report["warnings"])
        self.assertEqual(gb.ACCOUNT, "acct")  # the report of a server that does not answer is made here, then back
        code, report = self.cli(gb.status_command, "--hesap", "second", "--fast")
        self.assertEqual((code, report["account"], report["summary"]), (0, "second", "not ready: second is not signed in yet"))


if __name__ == "__main__":
    unittest.main()
