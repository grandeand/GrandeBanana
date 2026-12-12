#!/usr/bin/env python3
"""A stand-in for gemini_web_api.py in the tests: same arguments, same one-line JSON answers, no network.

The session it reports follows the jar, as the real one does: no __Secure-1PSID cookie means NO_COOKIES, a value
starting with "guest" means a guest session (UNAUTHENTICATED), anything else is signed in (AVAILABLE). The cookie
values are made up by the tests; nothing here is a real cookie.

FAKE_API_PLAN  a JSON file {"draw": [answer, ...], "ask": [...], "check": [...], "probe": [...]}: each call takes the first answer
               of its kind (the file is rewritten without it); an empty or missing list falls back to the jar rule.
               An answer may carry "sleep" (seconds before answering) and, for a draw, "picture": false.
FAKE_API_LOG   a file that gets one JSON line per call: {"mode", "profile", "psid"} (psid: the made-up value), and
               "hang_tries", "tries" and "attempt_seconds" when a draw was called with those options.
"""
import fcntl
import json
import os
import sys
import time

JPEG = bytes.fromhex("ffd8ffe000104a46494600010100000100010000ffd9")  # a tiny JPEG-looking file


def jar(profile):
    path = os.path.join(os.environ.get("GRANDEBANANA_JAR_DIR", ""), profile, "cookies.json")
    try:
        with open(path, encoding="utf-8") as handle:
            return {c["name"]: c["value"] for c in json.load(handle).get("cookies") or []}
    except (OSError, ValueError):
        return {}


def planned(mode):
    path = os.environ.get("FAKE_API_PLAN")
    if not path or not os.path.exists(path):
        return None
    with open(path, "r+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        plan = json.load(handle)
        answers = plan.get(mode) or []
        if not answers:
            return None
        answer = answers.pop(0)
        handle.seek(0)
        handle.truncate()
        json.dump(plan, handle)
        return answer


def by_jar(mode, profile):
    psid = jar(profile).get("__Secure-1PSID")
    if not psid:
        answer = {"ok": False, "status": "NO_COOKIES", "why": "no cookies stored"}
    elif psid.startswith("guest"):
        answer = {"ok": False, "status": "UNAUTHENTICATED", "why": "session is not signed in (UNAUTHENTICATED)"}
    else:
        return {"ok": True, "status": "AVAILABLE", **({"rotation": "ok"} if mode == "check" else {})}
    if mode != "probe":
        answer["need_cookies"] = True
    return answer


def main():
    argv = sys.argv[1:]
    if "--probe" in argv or "--check" in argv:
        mode = "probe" if "--probe" in argv else "check"
        profile = argv[argv.index(f"--{mode}") + 1]
    else:
        mode, profile = ("ask" if "--ask" in argv else "draw"), argv[argv.index("--profile") + 1]
    note = os.environ.get("FAKE_API_LOG")
    if note:
        with open(note, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"mode": mode, "profile": profile, "psid": jar(profile).get("__Secure-1PSID"),
                                     **({"hang_tries": argv[argv.index("--hang-tries") + 1]} if "--hang-tries" in argv else {}),
                                     **({"tries": argv[argv.index("--tries") + 1]} if "--tries" in argv else {}),
                                     **({"model": argv[argv.index("--model") + 1]} if "--model" in argv else {}),
                                     **({"think": argv[argv.index("--think") + 1]} if "--think" in argv else {}),
                                     **({"files": [argv[i + 1] for i, x in enumerate(argv) if x == "--file"]}
                                        if "--file" in argv else {}),
                                     **({"attempt_seconds": argv[argv.index("--attempt-seconds") + 1]}
                                        if "--attempt-seconds" in argv else {})}) + "\n")
    answer = planned(mode) or by_jar(mode, profile)
    time.sleep(float(answer.pop("sleep", 0) or 0))
    if mode == "draw" and answer.get("ok") and answer.pop("picture", True):
        out = argv[argv.index("--out") + 1]
        with open(out, "wb") as handle:
            handle.write(JPEG)
        answer = {"full": True, "tries": 1, "log": ["ok"], **answer}
    if mode == "ask" and answer.get("ok"):
        model = argv[argv.index("--model") + 1] if "--model" in argv else ""
        answer = {"text": f"an answer from {profile}", "model": model or "default", "tries": 1, "log": ["ok"], **answer}
    print(json.dumps(answer), flush=True)


if __name__ == "__main__":
    main()
