"""Tests for openai_gateway.py: a real HTTP server on a free port, a stand-in for grandebanana (its pool and dispatch)."""
import base64
import http.client
import json
import os
import sys
import threading
import time
import types
import unittest
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import openai_gateway as gw  # noqa: E402


class FakePool:
    """dispatch() answers from self.answers and keeps every body it was given (and whether its files were there)."""

    def __init__(self):
        self.pool = [{"name": "a", "port": 1}, {"name": "pro", "port": 2}]
        self.bodies, self.files_seen, self.answers = [], [], []
        self.gate = None  # an Event dispatch waits for, when set

    def module(self):
        fake = self

        def dispatch(pool, body, path):
            request = json.loads(body)
            fake.bodies.append({**request, "pool": [i["name"] for i in pool], "path": path})
            fake.files_seen.append([os.path.isfile(f) for f in request.get("files") or []])
            if fake.gate:
                fake.gate.wait(10)
            answer = fake.answers.pop(0) if fake.answers else {"ok": True, "text": "dört", "model": "gemini-karbon"}
            return {"account": "a", **answer}, 0 if answer.get("ok") else 1

        return types.SimpleNamespace(load_pool=lambda: [dict(i) for i in fake.pool], dispatch=dispatch)


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakePool()
        gw.gb, gw.EXCLUDE, gw.LABEL = self.fake.module(), {"pro"}, "openai"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), gw.Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        os.environ.pop("GRANDEBANANA_GATEWAY_KEY", None)

    def call(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        connection.request(method, path, body=data, headers={"Content-Type": "application/json", **(headers or {})})
        response = connection.getresponse()
        raw = response.read().decode()
        connection.close()
        return response.status, raw

    def chat(self, **request):
        status, raw = self.call("POST", "/v1/chat/completions",
                                {"model": "karbon", "messages": [{"role": "user", "content": "2+2?"}], **request})
        return status, json.loads(raw)

    def test_models_lists_each_model_with_its_thinking_levels(self):
        status, raw = self.call("GET", "/v1/models")
        ids = [m["id"] for m in json.loads(raw)["data"]]
        self.assertEqual(status, 200)
        self.assertEqual(ids[:4], ["karbon", "karbon-low", "karbon-medium", "karbon-high"])
        self.assertIn("hydrogen-high", ids)

    def test_a_question_is_one_dispatch_to_the_pool_without_the_excluded_account(self):
        status, answer = self.chat(user="bot-x")
        self.assertEqual(status, 200)
        self.assertEqual(answer["choices"][0]["message"], {"role": "assistant", "content": "dört"})
        self.assertEqual(answer["model"], "karbon")
        self.assertEqual(answer["grandebanana"]["account"], "a")
        (body,) = self.fake.bodies
        self.assertEqual((body["prompt"], body["model"], body["label"], body["path"], body["pool"]),
                         ("2+2?", "karbon", "bot-x", "/ask", ["a"]))
        self.assertTrue(body["id"].startswith("gw-"))
        self.assertNotIn("think", body)
        self.assertNotIn("stop_at_json", body)

    def test_a_level_in_the_model_name_or_reasoning_effort_is_the_thinking_level(self):
        self.chat(model="grandebanana/karbon-low")
        self.chat(model="hydrogen", reasoning_effort="high")
        self.chat(model="neon-high", reasoning_effort="minimal")
        self.assertEqual([(b["model"], b.get("think")) for b in self.fake.bodies],
                         [("karbon", "low"), ("gemini-4-hydrogen", "high"), ("neon", "low")])

    def test_an_unknown_model_is_a_404(self):
        status, answer = self.chat(model="gpt-4o")
        self.assertEqual((status, answer["error"]["type"]), (404, "model_not_found"))
        self.assertEqual(self.fake.bodies, [])

    def test_json_response_format_answers_when_the_json_closes(self):
        self.chat(response_format={"type": "json_object"})
        self.assertTrue(self.fake.bodies[0]["stop_at_json"])

    def test_instructions_and_history_go_as_one_prompt(self):
        self.chat(messages=[{"role": "system", "content": "Kısa cevap ver."},
                            {"role": "user", "content": "Merhaba"},
                            {"role": "assistant", "content": "Selam!"},
                            {"role": "user", "content": [{"type": "text", "text": "2+2?"}]}])
        prompt = self.fake.bodies[0]["prompt"]
        self.assertTrue(prompt.startswith("Kısa cevap ver."))
        self.assertIn("User: Merhaba\n\nAssistant: Selam!", prompt)
        self.assertTrue(prompt.endswith("The message to answer now:\n\n2+2?"))

    def test_a_picture_and_a_video_in_base64_reach_the_pool_as_files_and_are_removed_after(self):
        png = base64.b64encode(b"\x89PNG fake").decode()
        mp4 = base64.b64encode(b"fake video").decode()
        status, _ = self.chat(model="karbon", messages=[{"role": "user", "content": [
            {"type": "text", "text": "ne oluyor?"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
            {"type": "file", "file": {"filename": "klip.mp4", "file_data": f"data:video/mp4;base64,{mp4}"}}]}])
        self.assertEqual(status, 200)
        files = self.fake.bodies[0]["files"]
        self.assertEqual([os.path.splitext(f)[1] for f in files], [".png", ".mp4"])
        self.assertEqual(self.fake.files_seen, [[True, True]])
        deadline = time.time() + 3  # the request's folder goes once the answer is sent
        while any(os.path.exists(f) for f in files) and time.time() < deadline:
            time.sleep(0.05)
        self.assertFalse(any(os.path.exists(f) for f in files))

    def test_a_path_on_this_machine_is_taken_and_a_web_address_is_not(self):
        here = os.path.abspath(__file__)
        self.chat(messages=[{"role": "user", "content": [{"type": "text", "text": "oku"},
                                                         {"type": "file", "file": {"path": here}}]}])
        self.assertEqual(self.fake.bodies[0]["files"], [here])
        status, answer = self.chat(messages=[{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}]}])
        self.assertEqual(status, 400)
        self.assertIn("web addresses", answer["error"]["message"])

    def test_failures_keep_their_meaning(self):
        for answer, code in (({"ok": False, "limit": True, "why": "limit"}, 429),
                             ({"ok": False, "refused": True, "why": "dil modeli"}, 422),
                             ({"ok": False, "why": "no account can answer now"}, 503)):
            self.fake.answers = [answer]
            status, body = self.chat()
            self.assertEqual(status, code, answer)
            self.assertEqual(body["error"]["message"], answer["why"])

    def test_a_stream_sends_the_role_then_the_answer_then_done(self):
        status, raw = self.call("POST", "/v1/chat/completions", {
            "model": "karbon", "stream": True, "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "2+2?"}]})
        events = [line[6:] for line in raw.split("\n") if line.startswith("data: ")]
        self.assertEqual(status, 200)
        self.assertEqual(events[-1], "[DONE]")
        chunks = [json.loads(e) for e in events[:-1]]
        self.assertEqual(chunks[0]["choices"][0]["delta"]["role"], "assistant")
        self.assertEqual("".join(c["choices"][0]["delta"].get("content", "") for c in chunks), "dört")
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")
        self.assertIn("usage", chunks[-1])

    def test_a_stream_pings_while_the_model_thinks_and_says_a_failure_as_an_error_event(self):
        self.fake.gate, gw.PING_SECONDS = threading.Event(), 0.2  # noqa: the module's ping interval, put back below
        self.addCleanup(setattr, gw, "PING_SECONDS", 10)
        self.fake.answers = [{"ok": False, "why": "no account can answer now"}]
        threading.Timer(0.7, self.fake.gate.set).start()
        _, raw = self.call("POST", "/v1/chat/completions", {
            "model": "karbon", "stream": True, "messages": [{"role": "user", "content": "2+2?"}]})
        self.assertIn(": waiting for the model", raw)
        error = json.loads([line[6:] for line in raw.split("\n") if line.startswith("data: {\"error\"")][0])["error"]
        self.assertEqual((error["status"], error["message"]), (503, "no account can answer now"))

    def test_only_this_machine_and_no_web_page(self):
        status, _ = self.call("GET", "/v1/models", headers={"Host": "evil.example:18830"})
        self.assertEqual(status, 403)
        status, _ = self.call("POST", "/v1/chat/completions", {"model": "karbon", "messages": []},
                              headers={"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.fake.bodies, [])

    def test_a_key_when_one_is_set(self):
        os.environ["GRANDEBANANA_GATEWAY_KEY"] = "test-key-1"
        self.addCleanup(os.environ.pop, "GRANDEBANANA_GATEWAY_KEY", None)
        self.assertEqual(self.call("GET", "/v1/models")[0], 401)
        self.assertEqual(self.call("GET", "/v1/models", headers={"Authorization": "Bearer test-key-1"})[0], 200)

    def test_bad_requests(self):
        self.assertEqual(self.chat(messages=[])[0], 400)
        self.assertEqual(self.chat(messages=[{"role": "system", "content": "x"}])[0], 400)
        self.assertEqual(self.call("POST", "/v1/chat/completions", b"not json")[0], 400)
        self.assertEqual(self.call("POST", "/v1/embeddings", {"input": "x"})[0], 404)


if __name__ == "__main__":
    unittest.main()
