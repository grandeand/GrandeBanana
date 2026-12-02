#!/usr/bin/env python3
"""A stand-in for Google Chrome in the tests: no browser, no network beyond 127.0.0.1, no real cookies.

It answers `--version`, and otherwise serves the two things GrandeBanana uses on --remote-debugging-port:
GET /json/version and a DevTools WebSocket (Storage.getCookies, Target.createTarget/closeTarget, Browser.close).
Behaviour comes from the environment it is started with:
  FAKE_CHROME_MODE     ok (default) | stop (SIGSTOP itself at once, as a memory guard would) | stop-later (answer,
                       then SIGSTOP itself FAKE_CHROME_STOP_AFTER seconds after the first answer) |
                       exit (exit 3 at once) | hang (never listen) | stubborn (ignore Browser.close and SIGTERM)
  FAKE_CHROME_VERSION  what --version prints (default 158.0.0.0)
  FAKE_CHROME_COOKIES  a JSON file with the cookie list Storage.getCookies hands out (default: none)
  FAKE_CHROME_LOG      a file that gets one JSON line per start and per DevTools call
  FAKE_CHROME_WIPE     when set, empty the profile's Default/Cookies table at start and leave a journal beside it
  FAKE_CHROME_HELPER   "stop": start a helper process (--type=renderer) in Chrome's process group that pauses itself
"""
import base64
import hashlib
import json
import os
import signal
import socket
import socketserver
import struct
import sys
import threading
import time

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def note(**fields):
    path = os.environ.get("FAKE_CHROME_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"pid": os.getpid(), **fields}) + "\n")


def arg(name, default=None):
    for item in sys.argv[1:]:
        if item.startswith(f"--{name}="):
            return item.split("=", 1)[1]
    return default


def read_frame(sock):
    """One client frame: (opcode, payload). Client frames are masked."""
    head = recv_exact(sock, 2)
    opcode, length = head[0] & 0x0F, head[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", recv_exact(sock, 8))[0]
    mask = recv_exact(sock, 4) if head[1] & 0x80 else b"\0\0\0\0"
    data = recv_exact(sock, length)
    return opcode, bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def send_frame(sock, payload, opcode=1, chunk=None):
    """A server frame (unmasked); with chunk, the message goes out as a fragmented series, as Chrome may send it."""
    pieces = [payload[i:i + chunk] for i in range(0, len(payload), chunk)] if chunk else [payload]
    for index, piece in enumerate(pieces):
        first = (opcode if index == 0 else 0) | (0x80 if index == len(pieces) - 1 else 0)
        length = len(piece)
        if length < 126:
            head = struct.pack("!BB", first, length)
        elif length < 65536:
            head = struct.pack("!BBH", first, 126, length)
        else:
            head = struct.pack("!BBQ", first, 127, length)
        sock.sendall(head + piece)


def recv_exact(sock, count):
    data = b""
    while len(data) < count:
        piece = sock.recv(count - len(data))
        if not piece:
            raise ConnectionError("closed")
        data += piece
    return data


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        request = b""
        while b"\r\n\r\n" not in request:
            piece = sock.recv(4096)
            if not piece:
                return
            request += piece
        lines = request.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
        path = lines[0].split(" ")[1]
        headers = {k.strip().lower(): v.strip() for k, v in (line.split(":", 1) for line in lines[1:] if ":" in line)}
        if headers.get("upgrade", "").lower() == "websocket":
            return self.websocket(sock, headers)
        if path == "/json/version":
            body = json.dumps({"Browser": "FakeChrome", "webSocketDebuggerUrl":
                               f"ws://127.0.0.1:{self.server.server_address[1]}/devtools/browser/fake"}).encode()
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            stop_later()
        else:
            sock.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    def websocket(self, sock, headers):
        accept = base64.b64encode(hashlib.sha1((headers["sec-websocket-key"] + GUID).encode()).digest()).decode()
        sock.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        mode = os.environ.get("FAKE_CHROME_MODE", "ok")
        while True:
            try:
                opcode, payload = read_frame(sock)
            except ConnectionError:
                return
            if opcode == 8:
                return
            if opcode != 1:
                continue
            message = json.loads(payload)
            method, params = message.get("method"), message.get("params") or {}
            note(call=method, params=params)
            if method == "Browser.close":
                if mode == "stubborn":
                    continue
                send_frame(sock, json.dumps({"id": message["id"], "result": {}}).encode())
                os._exit(0)
            # an unrelated event first, as Chrome sends them, to show the client waits for its own id
            send_frame(sock, json.dumps({"method": "Target.targetInfoChanged", "params": {}}).encode())
            if method == "Storage.getCookies":
                cookies = []
                if os.environ.get("FAKE_CHROME_COOKIES"):
                    with open(os.environ["FAKE_CHROME_COOKIES"], encoding="utf-8") as handle:
                        cookies = json.load(handle)
                result = {"cookies": cookies}
            elif method == "Target.createTarget":
                result = {"targetId": "fake-target"}
            elif method == "Target.closeTarget":
                result = {"success": True}
            else:
                send_frame(sock, json.dumps({"id": message["id"], "error": {"code": -32601, "message": f"{method} wasn't found"}}).encode())
                continue
            send_frame(sock, json.dumps({"id": message["id"], "result": result}).encode(), chunk=4096)


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


STOPPING = threading.Event()


def stop_later():
    """stop-later: the pause comes FAKE_CHROME_STOP_AFTER seconds after the first answer on the port. (Counted from
    the start instead, it came before a slow machine had asked at all, and the test saw a Chrome that never
    answered rather than one that paused after answering.)"""
    if os.environ.get("FAKE_CHROME_MODE") == "stop-later" and not STOPPING.is_set():
        STOPPING.set()
        delay = float(os.environ.get("FAKE_CHROME_STOP_AFTER", "1"))
        threading.Timer(delay, lambda: os.kill(os.getpid(), signal.SIGSTOP)).start()


def main():
    if "--version" in sys.argv:
        print(f"Google Chrome {os.environ.get('FAKE_CHROME_VERSION', '158.0.0.0')}")
        return 0
    mode = os.environ.get("FAKE_CHROME_MODE", "ok")
    note(start=mode, args=sys.argv[1:])
    if os.environ.get("FAKE_CHROME_WIPE"):  # what a Chrome without the login keychain does to the cookie store
        import sqlite3

        db = sqlite3.connect(os.path.join(arg("user-data-dir", "."), "Default", "Cookies"))
        db.execute("delete from cookies")
        db.commit()
        db.close()
        with open(os.path.join(arg("user-data-dir", "."), "Default", "Cookies-journal"), "w", encoding="utf-8") as handle:
            handle.write("left by the fake Chrome")
    if os.environ.get("FAKE_CHROME_HELPER") == "stop":  # a helper process that a memory guard paused
        import subprocess

        subprocess.Popen([sys.executable, "-c", "import os, signal, time; os.kill(os.getpid(), signal.SIGSTOP); time.sleep(600)",
                          "--type=renderer", f"--user-data-dir={arg('user-data-dir', '.')}"])
    if mode == "exit":
        return 3
    if mode == "stop":
        os.kill(os.getpid(), signal.SIGSTOP)
    if mode == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if mode == "hang":
        time.sleep(3600)
        return 0
    port = int(arg("remote-debugging-port", "0"))
    server = Server(("127.0.0.1", port), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    socket.setdefaulttimeout(None)
    sys.exit(main())
