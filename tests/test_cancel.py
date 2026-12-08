"""Calling a request off (8 Dec 2026): a /draw with an "id" ends when POST /cancel names that id or its caller hangs
up; waiting for its turn it never reaches Gemini, drawing its library or page step is ended and the queue moves on.
A /draw without an id, and draw() without `cancel`, work as before.

Same fakes as test_grandebanana.py: no network beyond 127.0.0.1, no real Chrome, no account.
Run from the repo root: python3 -m unittest discover -s tests -v
"""
import http.client
import json
import os
import socket
import sys
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import grandebanana as gb  # noqa: E402
from test_grandebanana import HANG, NOTICE, Base, wait_until  # noqa: E402


class Flag:
    """A cancel() that turns true once set() is called (or after `after` seconds)."""

    def __init__(self, after=None):
        self.at = None if after is None else time.time() + after

    def set(self):
        self.at = time.time()

    def __call__(self):
        return self.at is not None and time.time() >= self.at


class DrawCancelTests(Base):
    def draw(self, **kwargs):
        return gb.draw("a red fox", out=self.path("out", "fox.jpg"), label="test", **kwargs)

    def test_called_off_before_its_turn_never_reaches_gemini(self):
        self.write_jar("signed-in-0")
        result = self.draw(cancel=lambda: True)
        self.assertEqual((result["ok"], result.get("cancelled")), (False, True), result)
        self.assertEqual(self.api_calls("draw"), [])
        self.assertEqual(self.page_calls(), [])
        row = self.lines("log.jsonl")[-1]
        self.assertTrue(row.get("cancelled"))
        self.assertEqual(gb.usage()["requests"], 0)  # nothing went to Gemini: not counted
        self.assertFalse(gb.DRAW_LOCK.locked())

    def test_a_library_step_is_ended_when_called_off(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[{"ok": True, "sleep": 30}])
        began = time.time()
        result = self.draw(cancel=Flag(after=1))
        self.assertLess(time.time() - began, 1 + gb.CANCEL_GRACE)
        self.assertEqual((result["ok"], result.get("cancelled")), (False, True), result)
        self.assertFalse(os.path.exists(self.path("out", "fox.jpg")))
        self.assertEqual(self.page_calls(), [])  # a called-off request is not taken to the page
        self.assertNoChrome()
        self.assertEqual(self.lines("log.jsonl")[-1]["why"], gb.CANCELLED_WHY)
        self.assertFalse(gb.DRAW_LOCK.locked())

    def test_a_page_step_is_ended_when_called_off_and_chrome_is_closed(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE)])
        self.page_plan({"ok": True, "sleep": 30})
        flag = Flag()
        threading.Timer(0.1, lambda: wait_until(lambda: self.page_calls(), 20) and flag.set()).start()
        began = time.time()
        result = self.draw(cancel=flag)
        self.assertLess(time.time() - began, 20 + gb.CANCEL_GRACE)
        self.assertEqual((result["ok"], result.get("cancelled")), (False, True), result)
        self.assertNoChrome()
        self.assertEqual(self.lines("log.jsonl")[-1]["via"], "chrome")

    def test_a_cancel_that_never_turns_true_changes_nothing(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(HANG)])
        result = self.draw(cancel=lambda: False)
        self.assertEqual(result.get("via"), "chrome")  # the library hung, the page drew it, as without cancel
        self.assertTrue(result["ok"], result)

    def test_run_without_cancel_is_plain_subprocess_run(self):
        run = gb._run([sys.executable, "-c", "print('hi')"], 10)
        self.assertEqual((run.returncode, run.stdout.strip()), (0, "hi"))
        with self.assertRaises(gb.subprocess.TimeoutExpired):
            gb._run([sys.executable, "-c", "import time; time.sleep(5)"], 0.5, cancel=lambda: False)


class ServerCancelTests(Base):
    def serve(self):
        server = ThreadingHTTPServer(("127.0.0.1", self.port), gb.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def request(self, path, data, timeout=60):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request("POST", path, body=json.dumps(data), headers={"Content-Type": "application/json"})
            answer = conn.getresponse()
            return answer.status, json.loads(answer.read() or b"{}")
        finally:
            conn.close()

    def health(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/health")
            return json.loads(conn.getresponse().read())
        finally:
            conn.close()

    def draw_in_thread(self, data):
        box = {}

        def run():
            box["answer"] = self.request("/draw", data)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, box

    def test_cancel_ends_a_drawing_request_and_frees_the_account(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[{"ok": True, "sleep": 30}])
        self.serve()
        thread, box = self.draw_in_thread({"prompt": "a fox", "out": self.path("out", "fox.jpg"), "id": "r1", "via": "api"})
        self.assertTrue(wait_until(lambda: self.api_calls("draw") and self.health()["busy"]))
        began = time.time()
        self.assertEqual(self.request("/cancel", {"id": "r1"}), (200, {"ok": True, "cancelled": "r1"}))
        thread.join(5 + gb.CANCEL_GRACE)
        self.assertLess(time.time() - began, 5 + gb.CANCEL_GRACE)
        status, answer = box["answer"]
        self.assertEqual((status, answer["ok"], answer.get("cancelled")), (200, False, True))
        self.assertFalse(self.health()["busy"])

    def test_a_request_waiting_in_the_queue_is_answered_at_once(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[{"ok": True, "sleep": 6}])
        self.serve()
        first, first_box = self.draw_in_thread({"prompt": "first", "out": self.path("out", "a.jpg"), "via": "api"})
        self.assertTrue(wait_until(lambda: self.api_calls("draw")))
        second, second_box = self.draw_in_thread({"prompt": "second", "out": self.path("out", "b.jpg"), "id": "r2", "via": "api"})
        time.sleep(0.5)
        self.assertEqual(self.request("/iptal", {"id": "r2"})[0], 200)  # the Turkish name works too
        second.join(3)
        self.assertFalse(second.is_alive())  # answered while the first one still draws
        self.assertTrue(first.is_alive())
        first.join(20)
        self.assertTrue(first_box["answer"][1]["ok"])  # the request without an id is untouched
        self.assertEqual(second_box["answer"][1].get("cancelled"), True)
        self.assertEqual(len(self.api_calls("draw")), 1)  # the second one never reached Gemini

    def test_a_cancel_that_comes_first_still_counts(self):
        self.write_jar("signed-in-0")
        self.serve()
        self.assertEqual(self.request("/cancel", {"id": "early"})[0], 200)
        status, answer = self.request("/draw", {"prompt": "a fox", "out": self.path("out", "fox.jpg"), "id": "early"})
        self.assertEqual((status, answer.get("cancelled")), (200, True))
        self.assertEqual(self.api_calls("draw"), [])

    def test_cancel_needs_an_id(self):
        self.serve()
        self.assertEqual(self.request("/cancel", {})[0], 400)
        self.assertEqual(self.request("/cancel", {"id": "  "})[0], 400)

    def raw_draw(self, data):
        """A /draw sent by hand, so the test can hang up without reading the answer."""
        body = json.dumps(data).encode()
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        sock.sendall(b"POST /draw HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n"
                     b"Content-Length: %d\r\n\r\n" % (self.port, len(body)) + body)
        return sock

    def test_a_caller_with_an_id_that_hangs_up_frees_the_account(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[{"ok": True, "sleep": 30}])
        self.serve()
        sock = self.raw_draw({"prompt": "a fox", "out": self.path("out", "fox.jpg"), "id": "gone", "via": "api"})
        self.assertTrue(wait_until(lambda: self.api_calls("draw") and self.health()["busy"]))
        sock.close()
        self.assertTrue(wait_until(lambda: not self.health()["busy"], 5 + gb.CANCEL_GRACE))
        self.assertTrue(wait_until(lambda: self.lines("log.jsonl") and self.lines("log.jsonl")[-1].get("cancelled"), 5))

    def test_a_caller_without_an_id_that_hangs_up_is_drawn_as_before(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[{"ok": True, "sleep": 1}])
        self.serve()
        sock = self.raw_draw({"prompt": "a fox", "out": self.path("out", "fox.jpg"), "via": "api"})
        self.assertTrue(wait_until(lambda: self.api_calls("draw")))
        sock.close()
        self.assertTrue(wait_until(lambda: self.lines("log.jsonl") and "ok" in self.lines("log.jsonl")[-1], 15))
        row = self.lines("log.jsonl")[-1]
        self.assertEqual((row["ok"], row.get("cancelled")), (True, None))
        self.assertTrue(os.path.exists(self.path("out", "fox.jpg")))


if __name__ == "__main__":
    unittest.main()
