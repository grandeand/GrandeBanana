"""An OpenAI-compatible gateway over the GrandeBanana pool (15 Dec 2026).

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

It listens on 127.0.0.1 only, refuses a Host that is not this machine and any request a web page sends (Origin), and
takes a key when GRANDEBANANA_GATEWAY_KEY is set (Authorization: Bearer <key>). Standard library only.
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
        if key and self.headers.get("Authorization", "") != f"Bearer {key}":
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
        self._error(404, "not found", "not_found")

    def do_POST(self):  # noqa: N802
        if not self._allowed():
            return
        if self.path.split("?")[0].rstrip("/") not in ("/v1/chat/completions", "/chat/completions"):
            return self._error(404, "not found", "not_found")
        folder = tempfile.mkdtemp(prefix="gb-gateway-")
        try:
            self._complete(folder)
        except BadRequest as exc:
            self._error(exc.code, str(exc), exc.kind)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def _complete(self, folder):
        size = int(self.headers.get("Content-Length") or 0)
        if size <= 0 or size > MAX_BODY:
            raise BadRequest("the request needs a JSON body (at most 300 MB)", 413 if size > MAX_BODY else 400)
        try:
            request = json.loads(self.rfile.read(size))
        except ValueError as exc:
            raise BadRequest("the body is not JSON") from exc
        if not isinstance(request, dict):
            raise BadRequest("the body must be a JSON object")
        model, think, wanted = model_of(request.get("model"), request.get("reasoning_effort"))
        prompt, files = prompt_of(request.get("messages"), folder)
        fmt = request.get("response_format") if isinstance(request.get("response_format"), dict) else {}
        label = str(self.headers.get("X-Label") or request.get("user") or LABEL)[:60]
        request_id = f"gw-{uuid.uuid4().hex[:16]}"
        pool = pool_now()
        body = json.dumps({"prompt": prompt, "model": model, "label": label, "id": request_id, "files": files,
                           **({"think": think} if think else {}),
                           **({"stop_at_json": True} if fmt.get("type") in ("json_object", "json_schema") else {})}).encode()
        done, box = threading.Event(), {}

        def run():
            try:
                box["answer"] = gb.dispatch(pool, body, "/ask")[0]
            except Exception as exc:  # noqa: BLE001
                box["answer"] = {"ok": False, "why": f"{type(exc).__name__}: {str(exc)[:200]}"}
            finally:
                done.set()

        threading.Thread(target=run, daemon=True).start()
        started, created = time.time(), int(time.time())
        reply_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        if request.get("stream"):
            return self._stream(done, box, pool, request_id, reply_id, created, wanted, prompt, request)
        while not done.wait(5):  # a caller that hung up stops the question on its account
            if self._gone():
                cancel(pool, request_id)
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
        return {k: v for k, v in {"account": answer.get("account"), "model": answer.get("model"),
                                  "think": answer.get("think"), "fallback": answer.get("fallback"),
                                  "seconds": round(time.time() - started, 1)}.items() if v}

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
