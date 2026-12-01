#!/usr/bin/env python3
"""A stand-in for gemini_web_chrome.py in the tests: same arguments, same one-line JSON answers, no page.

FAKE_PAGE_PLAN  a JSON file holding a list of answers: each call takes the first one (the file is rewritten without
                it); with an empty or missing list the picture is drawn. An answer may carry "sleep" (seconds before
                answering) and "picture": false (ok, but no file written).
FAKE_PAGE_LOG   a file that gets one JSON line per call: {"port", "files", "tries", "budget", "prompt"}.
"""
import fcntl
import json
import os
import sys
import time

JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffd9")  # a tiny JPEG-looking file


def planned():
    path = os.environ.get("FAKE_PAGE_PLAN")
    if not path or not os.path.exists(path):
        return None
    with open(path, "r+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        answers = json.load(handle)
        if not answers:
            return None
        answer = answers.pop(0)
        handle.seek(0)
        handle.truncate()
        json.dump(answers, handle)
        return answer


def main():
    argv = sys.argv[1:]
    value = lambda name: argv[argv.index(name) + 1]  # noqa: E731
    with open(value("--prompt-file"), encoding="utf-8") as handle:
        prompt = handle.read()
    note = os.environ.get("FAKE_PAGE_LOG")
    if note:
        with open(note, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"port": int(value("--port")), "tries": int(value("--tries")), "budget": float(value("--budget")),
                                     "files": [argv[i + 1] for i, a in enumerate(argv) if a == "--file"], "prompt": prompt}) + "\n")
    answer = planned() or {"ok": True}
    time.sleep(float(answer.pop("sleep", 0) or 0))
    if answer.get("ok") and answer.pop("picture", True):
        with open(value("--out"), "wb") as handle:
            handle.write(JPEG)
        answer = {"full": True, "tries": 1, "log": ["ok"], **answer}
    print(json.dumps(answer), flush=True)


if __name__ == "__main__":
    main()
