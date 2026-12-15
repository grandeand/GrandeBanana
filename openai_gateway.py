"""An OpenAI- and Anthropic-compatible gateway over the GrandeBanana pool (15 Dec 2026).

Any tool that speaks the OpenAI Chat Completions API (an agent's model provider, Cherry Studio, a script) can use the
pool's Gemini web models through it: GET /v1/models, POST /v1/chat/completions (with "stream": true too). Each request
is one question to the pool, exactly as `grandebanana ask` puts it: the dispatcher picks the account (model, credits,
idle, the line), the account's server asks the library in a fresh temporary chat, a refusal goes to the next account.

    grandebanana gateway [--port 18830] [--exclude name,name] [--label openai]

Models: karbon, neon, hydrogen, otomatik, each also with -low, -medium or -high for the Gemini page's thinking level
("reasoning_effort" does the same). A "grandebanana/" prefix is dropped. What the web app cannot do is not faked:
tools are not called (a request's "tools" are left out), sampling settings are ignored, and the history goes to the
model as text in one prompt (each request is its own chat). Pictures, videos, sound and PDFs come as data: URLs
(image_url, input_image, file / input_file with file_data) or as a path on this machine (file.path, file:// URL); a
response_format of json_object or json_schema answers as soon as the reply's JSON object closes.

Also: POST /v1/images/generations draws with the pool (OpenAI images; "size" or "aspect" for the shape, "images"
for reference pictures as data: URLs or paths, b64_json or a url this gateway serves); POST /v1/messages answers in
the Anthropic Messages format (streaming too; "thinking.budget_tokens" picks the level); GET /v1/credits shows each
account's Gemini credits left (5-hour and weekly), and every answer names the credits its account has left.

It listens on 127.0.0.1 only, refuses a Host that is not this machine and any request a web page sends (Origin), and
takes a key when GRANDEBANANA_GATEWAY_KEY is set (Authorization: Bearer <key>, or x-api-key). Standard library only.
"""
import argparse
import base64
import binascii
import json
import os
import re
import select
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

gb = None  # the grandebanana module, set by main()

PORT = 18830
MAX_BODY = 300 * 1024 * 1024  # a request with a video in base64
PING_SECONDS = 10  # a comment line in a stream while the answer is coming, so no client or proxy gives up
OWNER = "grandebanana"
BASES = {"karbon": "karbon", "carbon": "karbon", "neon": "neon", "hydrogen": "gemini-4-hydrogen",
         "gemini-4-hydrogen": "gemini-4-hydrogen", "otomatik": "otomatik", "auto": "otomatik"}
LISTED = ("karbon", "neon", "hydrogen", "otomatik")
LEVELS = ("low", "medium", "high")
EFFORT = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "high"}
ROLE = {"user": "User", "assistant": "Assistant", "tool": "Tool", "function": "Tool"}
EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif", "image/heic": ".heic",
              "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm", "audio/mpeg": ".mp3",
              "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/mp4": ".m4a", "audio/ogg": ".ogg",
              "application/pdf": ".pdf", "text/plain": ".txt"}
EXCLUDE = set()
LABEL = "openai"
LIMITS = {"5h": 48000, "week": 967680}  # an Ultra member's Gemini credits (measured 12 Dec 2026)
SIZES = {"1024x1024": "1:1", "1024x1792": "9:16", "1792x1024": "16:9", "1024x1536": "2:3", "1536x1024": "3:2",
         "768x1024": "3:4", "1024x768": "4:3", "1536x2752": "9:16", "2752x1536": "16:9"}
SERVED = {}  # picture id -> path, for response_format "url"


class BadRequest(Exception):
    def __init__(self, message, code=400, kind="invalid_request_error"):
        super().__init__(message)
        self.code, self.kind = code, kind


def model_of(name, effort=None):
    """(the pool's model, thinking level, the id to answer with) for a request's model and reasoning_effort."""
    wanted = str(name or "karbon").strip()
    key = wanted.lower().removeprefix(f"{OWNER}/")
    level = ""
    for suffix in LEVELS:
        if key.endswith(f"-{suffix}") and key[: -len(suffix) - 1] in BASES:
            key, level = key[: -len(suffix) - 1], suffix
            break
    if key not in BASES:
        raise BadRequest(f"unknown model {wanted!r}: " + ", ".join(model_ids()), 404, "model_not_found")
    if effort:
        level = EFFORT.get(str(effort).lower(), level)
    return BASES[key], level, wanted


def model_ids():
    return [m for base in LISTED for m in (base, *(f"{base}-{level}" for level in LEVELS))]


def save_data_url(url, folder, name=""):
    """Write a data: URL into the request's folder; its path."""
    match = re.match(r"data:([\w.+/-]+)?(;[\w=.+-]+)*?;base64,(.*)$", url, re.S)
    if not match:
        raise BadRequest("a file must be a base64 data: URL or a path on this machine")
    kind = (match.group(1) or "").lower()
    try:
        data = base64.b64decode(match.group(3), validate=False)
    except (binascii.Error, ValueError) as exc:
        raise BadRequest(f"bad base64 data: {exc}") from exc
    ext = os.path.splitext(name)[1].lower() if name else ""
    ext = ext if re.fullmatch(r"\.[a-z0-9]{1,5}", ext or "") else EXTENSIONS.get(kind, "")
    if not ext:
        raise BadRequest(f"unknown file type {kind or 'without a type'}: send a filename with its extension")
    path = os.path.join(folder, f"{len(os.listdir(folder)) + 1}{ext}")
    with open(path, "wb") as handle:
        handle.write(data)
    return path


def local_path(value):
    path = urllib.parse.unquote(value[7:]) if value.startswith("file://") else value
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(path):
        raise BadRequest(f"file not found on the server machine: {path}")
    return path


def file_of(ref, folder, name=""):
    ref = str(ref or "")
    if ref.startswith("data:"):
        return save_data_url(ref, folder, name)
    if ref.startswith("file://") or ref.startswith("/") or ref.startswith("~"):
        return local_path(ref)
    raise BadRequest("only data: URLs and paths on this machine are taken, not web addresses")


def parts_of(content, folder):
    """(text, files) of one message's content: a string, or a list of OpenAI content parts."""
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise BadRequest("a message's content must be a string or a list of parts")
    texts, files = [], []
    for part in content:
        if isinstance(part, str):
            texts.append(part)
            continue
        if not isinstance(part, dict):
            raise BadRequest("a content part must be an object")
        kind = part.get("type")
        if kind in ("text", "input_text", "output_text"):
            texts.append(str(part.get("text") or ""))
        elif kind in ("image_url", "input_image"):
            image = part.get("image_url")
            files.append(file_of(image.get("url") if isinstance(image, dict) else image, folder))
        elif kind in ("file", "input_file"):
            item = part.get("file") if isinstance(part.get("file"), dict) else part
            name = str(item.get("filename") or "")
            if item.get("path"):
                files.append(local_path(str(item["path"])))
            elif item.get("file_data"):
                data = str(item["file_data"])
                if not data.startswith("data:"):
                    data = f"data:;base64,{data}"
                files.append(save_data_url(data, folder, name))
            else:
                raise BadRequest("a file part needs file_data or path (file_id is not kept here)")
        elif kind == "input_audio":
            audio = part.get("input_audio") or {}
            fmt = str(audio.get("format") or "wav").lower()
            files.append(save_data_url(f"data:audio/{'mpeg' if fmt == 'mp3' else fmt};base64,{audio.get('data') or ''}",
                                       folder))
        else:
            raise BadRequest(f"content part type {kind!r} is not supported")
    return "\n".join(t for t in texts if t), files


def prompt_of(messages, folder):
    """(prompt, files): instructions first, the earlier turns as a transcript, the message to answer last."""
    if not isinstance(messages, list) or not messages:
        raise BadRequest("messages must be a non-empty list")
    rules, turns, files = [], [], []
    for message in messages:
        if not isinstance(message, dict):
            raise BadRequest("each message must be an object")
        text, found = parts_of(message.get("content"), folder)
        files += found
        role = message.get("role")
        if role in ("system", "developer"):
            rules.append(text)
        elif role in ROLE:
            turns.append((role, text))
        else:
            raise BadRequest(f"unknown role {role!r}")
    if not turns:
        raise BadRequest("there is no message to answer")
    *before, (_, last) = turns
    pieces = [t for t in rules if t.strip()]
    if before:
        pieces.append("The conversation so far:\n\n" + "\n\n".join(f"{ROLE[r]}: {t}" for r, t in before if t.strip()))
        pieces.append(f"The message to answer now:\n\n{last}")
    else:
        pieces.append(last)
    prompt = "\n\n".join(pieces).strip()
    if not prompt:
        raise BadRequest("the messages hold no text")
    return prompt, files


def pool_now():
    pool = [i for i in (gb.load_pool() or []) if i["name"] not in EXCLUDE]
    if not pool:
        raise BadRequest("no account to answer: the pool is empty", 503, "server_error")
    return pool


def cancel(pool, request_id):
    """Call the question off on every account (only the one running it knows the id)."""
    for item in pool:
        try:
            urllib.request.urlopen(urllib.request.Request(
                f"http://127.0.0.1:{item['port']}/cancel", data=json.dumps({"id": request_id}).encode(),
                headers={"Content-Type": "application/json"}), timeout=5).read()
        except Exception:  # noqa: BLE001 - an account that never had it
            pass


def failure(answer):
    """(HTTP status, OpenAI error type) of a failed question."""
    if answer.get("limit"):
        return 429, "rate_limit_exceeded"
    if answer.get("bad_model"):
        return 404, "model_not_found"
    if answer.get("refused"):
        return 422, "refused"
    return 503, "server_error"


def tokens(text):
    return max(1, len(text or "") // 4)


class Handler(BaseHTTPRequestHandler):
    server_version = "GrandeBananaGateway/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # the pool's own logs keep every question
        pass

    def _json(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code, message, kind="invalid_request_error"):
        self._json(code, {"error": {"message": message, "type": kind, "code": kind}})

    def _allowed(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            self._error(403, "this gateway answers this machine only", "forbidden")
            return False
        if self.headers.get("Origin"):
            self._error(403, "requests from web pages are not taken", "forbidden")
            return False
        key = os.environ.get("GRANDEBANANA_GATEWAY_KEY")
        if key and key not in (self.headers.get("Authorization", "").removeprefix("Bearer ").strip(),
                               self.headers.get("x-api-key", "").strip()):
            self._error(401, "a wrong or missing key", "invalid_api_key")
            return False
        return True

    def do_GET(self):  # noqa: N802
        if not self._allowed():
            return
        path = self.path.split("?")[0].rstrip("/")
        if path in ("/v1/models", "/models"):
            now = int(time.time())
            return self._json(200, {"object": "list", "data": [{"id": m, "object": "model", "created": now,
                                                                "owned_by": OWNER} for m in model_ids()]})
        if path in ("/health", "/v1/health", ""):
            return self._json(200, {"ok": True, "accounts": [i["name"] for i in pool_now()]})
        if path in ("/v1/credits", "/credits"):
            return self._json(200, credits_report())
        if path.startswith("/v1/images/files/"):
            picture = SERVED.get(path.rsplit("/", 1)[-1])
            if picture and os.path.isfile(picture):
                with open(picture, "rb") as handle:
                    data = handle.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/png" if picture.lower().endswith(".png") else "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return None
        self._error(404, "not found", "not_found")

    def do_POST(self):  # noqa: N802
        if not self._allowed():
            return
        path = self.path.split("?")[0].rstrip("/")
        routes = {"/v1/chat/completions": self._complete, "/chat/completions": self._complete,
                  "/v1/messages": self._messages, "/messages": self._messages,
                  "/v1/messages/count_tokens": self._count, "/v1/images/generations": self._draw,
                  "/images/generations": self._draw}
        if path not in routes:
            return self._error(404, "not found", "not_found")
        anthropic = path.startswith(("/v1/messages", "/messages"))
        folder = tempfile.mkdtemp(prefix="gb-gateway-")
        try:
            routes[path](folder)
        except BadRequest as exc:
            if anthropic:
                self._json(exc.code, {"type": "error", "error": {"type": ANTHROPIC_ERRORS.get(exc.code, "api_error"),
                                                                 "message": str(exc)}})
            else:
                self._error(exc.code, str(exc), exc.kind)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def _read(self):
        size = int(self.headers.get("Content-Length") or 0)
        if size <= 0 or size > MAX_BODY:
            raise BadRequest("the request needs a JSON body (at most 300 MB)", 413 if size > MAX_BODY else 400)
        try:
            request = json.loads(self.rfile.read(size))
        except ValueError as exc:
            raise BadRequest("the body is not JSON") from exc
        if not isinstance(request, dict):
            raise BadRequest("the body must be a JSON object")
        return request

    def _label(self, request, user=None):
        return str(self.headers.get("X-Label") or user or LABEL)[:60]

    @staticmethod
    def _start(path, fields):
        """Hand one request to the pool in a thread: (done, box, pool, request id)."""
        request_id = f"gw-{uuid.uuid4().hex[:16]}"
        pool = pool_now()
        body = json.dumps({**fields, "id": request_id}).encode()
        done, box = threading.Event(), {}

        def run():
            try:
                box["answer"] = gb.dispatch(pool, body, path)[0]
            except Exception as exc:  # noqa: BLE001
                box["answer"] = {"ok": False, "why": f"{type(exc).__name__}: {str(exc)[:200]}"}
            finally:
                done.set()

        threading.Thread(target=run, daemon=True).start()
        return done, box, pool, request_id

    def _wait(self, done, pool, request_id):
        """Wait for the answer; False once the caller hung up (the question is then called off on its account)."""
        while not done.wait(5):
            if self._gone():
                cancel(pool, request_id)
                return False
        return True

    def _complete(self, folder):
        request = self._read()
        model, think, wanted = model_of(request.get("model"), request.get("reasoning_effort"))
        prompt, files = prompt_of(request.get("messages"), folder)
        fmt = request.get("response_format") if isinstance(request.get("response_format"), dict) else {}
        done, box, pool, request_id = self._start("/ask", {
            "prompt": prompt, "model": model, "label": self._label(request, request.get("user")), "files": files,
            **({"think": think} if think else {}),
            **({"stop_at_json": True} if fmt.get("type") in ("json_object", "json_schema") else {})})
        started, created = time.time(), int(time.time())
        reply_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        if request.get("stream"):
            return self._stream(done, box, pool, request_id, reply_id, created, wanted, prompt, request)
        if not self._wait(done, pool, request_id):
            return None
        answer = box["answer"]
        if not answer.get("ok"):
            code, kind = failure(answer)
            return self._error(code, str(answer.get("why") or "no answer"), kind)
        text = answer.get("text") or ""
        return self._json(200, {
            "id": reply_id, "object": "chat.completion", "created": created, "model": wanted,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": tokens(prompt), "completion_tokens": tokens(text),
                      "total_tokens": tokens(prompt) + tokens(text)},
            OWNER: self._about(answer, started)})

    def _gone(self):
        """Did the caller close its connection? (a readable socket with nothing to read is a closed one)"""
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)
        except OSError:
            return True

    @staticmethod
    def _about(answer, started):
        left = account_credits(answer.get("account"))
        return {k: v for k, v in {"account": answer.get("account"), "model": answer.get("model"),
                                  "think": answer.get("think"), "fallback": answer.get("fallback"),
                                  "seconds": round(time.time() - started, 1),
                                  "credits_left": {"5h": left.get("left_5h"), "week": left.get("left_week")}
                                  if left.get("left_5h") is not None else None}.items() if v}

    def _stream(self, done, box, pool, request_id, reply_id, created, wanted, prompt, request):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        started = time.time()

        def event(data):
            self.wfile.write(f"data: {json.dumps(data, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()

        def chunk(delta, finish=None, **extra):
            return {"id": reply_id, "object": "chat.completion.chunk", "created": created, "model": wanted,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}

        try:
            event(chunk({"role": "assistant", "content": ""}))
            while not done.wait(PING_SECONDS):
                self.wfile.write(b": waiting for the model\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            cancel(pool, request_id)
            return None
        answer = box["answer"]
        if not answer.get("ok"):
            code, kind = failure(answer)
            event({"error": {"message": str(answer.get("why") or "no answer"), "type": kind, "code": kind,
                             "status": code}})
        else:
            text = answer.get("text") or ""
            event(chunk({"content": text}))
            usage = {"prompt_tokens": tokens(prompt), "completion_tokens": tokens(text),
                     "total_tokens": tokens(prompt) + tokens(text)}
            wants_usage = isinstance(request.get("stream_options"), dict) and request["stream_options"].get("include_usage")
            event(chunk({}, "stop", **({"usage": usage} if wants_usage else {}), **{OWNER: self._about(answer, started)}))
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        return None


    def _count(self, folder):
        request = self._read()
        prompt, _ = anthropic_prompt(request, folder)
        return self._json(200, {"input_tokens": tokens(prompt)})

    def _messages(self, folder):
        """POST /v1/messages: the Anthropic Messages API."""
        request = self._read()
        thinking = request.get("thinking") if isinstance(request.get("thinking"), dict) else {}
        effort = None
        if thinking.get("type") == "enabled":
            budget = int(thinking.get("budget_tokens") or 0)
            effort = "low" if budget < 4000 else "medium" if budget < 16000 else "high"
        output = request.get("output_config") if isinstance(request.get("output_config"), dict) else {}
        effort = output.get("effort") or effort
        model, think, wanted = model_of(request.get("model"), effort)
        prompt, files = anthropic_prompt(request, folder)
        user = (request.get("metadata") or {}).get("user_id") if isinstance(request.get("metadata"), dict) else None
        done, box, pool, request_id = self._start("/ask", {
            "prompt": prompt, "model": model, "label": self._label(request, user), "files": files,
            **({"think": think} if think else {})})
        started, reply_id = time.time(), f"msg_{uuid.uuid4().hex[:24]}"
        if request.get("stream"):
            return self._anthropic_stream(done, box, pool, request_id, reply_id, wanted, prompt, started)
        if not self._wait(done, pool, request_id):
            return None
        answer = box["answer"]
        if not answer.get("ok"):
            code, _ = failure(answer)
            return self._json(code, {"type": "error", "error": {"type": ANTHROPIC_ERRORS.get(code, "api_error"),
                                                                "message": str(answer.get("why") or "no answer")}})
        text = answer.get("text") or ""
        return self._json(200, {"id": reply_id, "type": "message", "role": "assistant", "model": wanted,
                                "content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
                                "stop_sequence": None,
                                "usage": {"input_tokens": tokens(prompt), "output_tokens": tokens(text)},
                                OWNER: self._about(answer, started)})

    def _anthropic_stream(self, done, box, pool, request_id, reply_id, wanted, prompt, started):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def event(name, data):
            self.wfile.write(f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()

        try:
            event("message_start", {"type": "message_start", "message": {
                "id": reply_id, "type": "message", "role": "assistant", "model": wanted, "content": [],
                "stop_reason": None, "stop_sequence": None,
                "usage": {"input_tokens": tokens(prompt), "output_tokens": 0}}})
            while not done.wait(PING_SECONDS):
                event("ping", {"type": "ping"})
        except (BrokenPipeError, ConnectionResetError, OSError):
            cancel(pool, request_id)
            return None
        answer = box["answer"]
        if not answer.get("ok"):
            code, _ = failure(answer)
            event("error", {"type": "error", "error": {"type": ANTHROPIC_ERRORS.get(code, "api_error"),
                                                       "message": str(answer.get("why") or "no answer")}})
            return None
        text = answer.get("text") or ""
        event("content_block_start", {"type": "content_block_start", "index": 0,
                                      "content_block": {"type": "text", "text": ""}})
        event("content_block_delta", {"type": "content_block_delta", "index": 0,
                                      "delta": {"type": "text_delta", "text": text}})
        event("content_block_stop", {"type": "content_block_stop", "index": 0})
        event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                "usage": {"output_tokens": tokens(text)}, OWNER: self._about(answer, started)})
        event("message_stop", {"type": "message_stop"})
        return None

    def _draw(self, folder):
        """POST /v1/images/generations: one picture from the pool (n above 1 is refused, as for dall-e-3)."""
        request = self._read()
        prompt = str(request.get("prompt") or "").strip()
        if not prompt:
            raise BadRequest("prompt is required")
        if int(request.get("n") or 1) != 1:
            raise BadRequest("n must be 1: each picture is its own request")
        aspect = str(request.get("aspect") or request.get("ratio") or "").strip()
        size = str(request.get("size") or "").strip().lower()
        if not aspect and size and size != "auto":
            if size not in SIZES:
                raise BadRequest(f"unknown size {size!r}: " + ", ".join(SIZES) + " (or aspect, e.g. 9:16)")
            aspect = SIZES[size]
        refs = request.get("images") or request.get("image") or []
        refs = refs if isinstance(refs, list) else [refs]
        files = [file_of(r.get("image_url") or r.get("url") if isinstance(r, dict) else r, folder) for r in refs]
        done, box, pool, request_id = self._start("/draw", {
            "prompt": prompt, "label": self._label(request, request.get("user")), "files": files,
            **({"aspect": aspect} if aspect else {})})
        started = time.time()
        if not self._wait(done, pool, request_id):
            return None
        answer = box["answer"]
        if not answer.get("ok") or not answer.get("path") or not os.path.isfile(answer["path"]):
            code, kind = failure(answer)
            return self._error(code, str(answer.get("why") or "no picture"), kind)
        picture = answer["path"]
        item = {"revised_prompt": prompt}
        if request.get("response_format") == "url":
            key = f"{uuid.uuid4().hex}{os.path.splitext(picture)[1] or '.jpg'}"
            SERVED[key] = picture
            item["url"] = f"http://127.0.0.1:{self.server.server_address[1]}/v1/images/files/{key}"
        else:
            with open(picture, "rb") as handle:
                item["b64_json"] = base64.b64encode(handle.read()).decode()
        about = {**self._about(answer, started), "path": picture}
        return self._json(200, {"created": int(time.time()), "data": [item], OWNER: about})


ANTHROPIC_ERRORS = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
                    404: "not_found_error", 413: "request_too_large", 422: "invalid_request_error",
                    429: "rate_limit_error", 503: "overloaded_error"}


def anthropic_parts(content, folder):
    """(text, files) of an Anthropic message's content: a string or a list of blocks."""
    if isinstance(content, str) or content is None:
        return content or "", []
    if not isinstance(content, list):
        raise BadRequest("a message's content must be a string or a list of blocks")
    texts, files = [], []
    for block in content:
        if not isinstance(block, dict):
            raise BadRequest("a content block must be an object")
        kind = block.get("type")
        if kind == "text":
            texts.append(str(block.get("text") or ""))
        elif kind in ("image", "document"):
            source = block.get("source") if isinstance(block.get("source"), dict) else {}
            if source.get("type") == "base64":
                files.append(save_data_url(f"data:{source.get('media_type') or ''};base64,{source.get('data') or ''}",
                                           folder))
            elif source.get("type") == "text":
                texts.append(str(source.get("data") or ""))
            elif source.get("type") == "url" and str(source.get("url") or "").startswith(("file://", "/")):
                files.append(local_path(str(source["url"])))
            else:
                raise BadRequest("an image or document must come as base64 (or a path on this machine)")
        elif kind in ("thinking", "redacted_thinking"):
            continue
        elif kind == "tool_result":
            inner, found = anthropic_parts(block.get("content"), folder)
            texts.append(inner)
            files += found
        elif kind == "tool_use":
            texts.append(f"[tool {block.get('name')}: {json.dumps(block.get('input'), ensure_ascii=False)}]")
        else:
            raise BadRequest(f"content block type {kind!r} is not supported")
    return "\n".join(t for t in texts if t), files


def anthropic_prompt(request, folder):
    """The Anthropic request as one OpenAI-style message list, then as the pool's prompt."""
    system = request.get("system")
    if isinstance(system, list):
        system = "\n".join(str(b.get("text") or "") for b in system if isinstance(b, dict))
    messages = [{"role": "system", "content": system}] if system else []
    files = []
    for message in request.get("messages") or []:
        if not isinstance(message, dict):
            raise BadRequest("each message must be an object")
        text, found = anthropic_parts(message.get("content"), folder)
        files += found
        messages.append({"role": message.get("role"), "content": text})
    prompt, more = prompt_of(messages, folder)
    return prompt, files + more


def account_credits(name):
    """The credits block of an account's status ({} when not known)."""
    item = next((i for i in (gb.load_pool() or []) if i["name"] == name), None) if name else None
    if not item:
        return {}
    try:
        status = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{item['port']}/status?fast=1", timeout=5).read())
    except Exception:  # noqa: BLE001 - a server that does not answer now
        return {}
    return status.get("credits") if isinstance(status.get("credits"), dict) else {}


def credits_report():
    """GET /v1/credits: each account's Gemini credits left, out of an Ultra member's limits."""
    accounts = []
    for item in pool_now():
        c = account_credits(item["name"])
        accounts.append({"account": item["name"], "tier": c.get("tier"),
                         "left_5h": c.get("left_5h"), "of_5h": LIMITS["5h"], "reset_5h": c.get("reset_5h"),
                         "left_week": c.get("left_week"), "of_week": LIMITS["week"], "reset_week": c.get("reset_week"),
                         "checked": c.get("at"), "ago": c.get("ago")})
    known = [a for a in accounts if a["left_5h"] is not None]
    return {"accounts": accounts,
            "total": {"left_5h": sum(a["left_5h"] for a in known), "of_5h": LIMITS["5h"] * len(known),
                      "left_week": sum(a["left_week"] or 0 for a in known), "of_week": LIMITS["week"] * len(known)},
            "note": "credits are read when an account last answered; a question costs ~16-47, a picture ~25"}


def main(argv=None, module=None):
    global gb, EXCLUDE, LABEL
    parser = argparse.ArgumentParser(prog="grandebanana gateway")
    parser.add_argument("--port", type=int, default=int(os.environ.get("GRANDEBANANA_GATEWAY_PORT") or PORT))
    parser.add_argument("--exclude", default=os.environ.get("GRANDEBANANA_GATEWAY_EXCLUDE", ""),
                        help="accounts of the pool that take no questions from here (comma separated)")
    parser.add_argument("--label", default=LABEL, help="the log label when a request names none (user / X-Label)")
    args = parser.parse_args(argv)
    if module is None:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import grandebanana as module  # noqa: PLC0415
    gb = module
    EXCLUDE = {x.strip() for x in args.exclude.split(",") if x.strip()}
    LABEL = args.label
    print(f"GrandeBanana gateway on http://127.0.0.1:{args.port}/v1 (accounts: "
          f"{', '.join(i['name'] for i in pool_now())})", flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
