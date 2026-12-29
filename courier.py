"""One synthetic round trip between two existing local CLI sessions."""
import argparse
import datetime
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from uuid import UUID


class Stop(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Stop(message)


def log(event, **data):
    stamp = datetime.datetime.now(datetime.timezone.utc).isoformat()
    print(json.dumps(dict(utc=stamp, event=event, **data)), flush=True)


def environment():
    names = ("USERPROFILE HOME APPDATA LOCALAPPDATA SYSTEMROOT WINDIR TEMP TMP "
             "PATH PATHEXT COMSPEC PROGRAMDATA USERNAME USERDOMAIN LANG").split()
    return {k: os.environ[k] for k in names if k in os.environ}


def binary(name):
    path = shutil.which(name + (".exe" if os.name == "nt" else ""))
    if not path and name == "codex" and os.name == "nt":
        base = Path(os.environ["APPDATA"]) / "npm/node_modules/@openai/codex"
        matches = list(base.glob("node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe"))
        if len(matches) == 1:
            path = str(matches[0])
    require(path, f"Cannot find native {name} executable")
    return path


def run(*args):
    result = subprocess.run(args, env=environment(), stdin=subprocess.DEVNULL,
                            capture_output=True, encoding="utf8", timeout=75)
    require(result.returncode == 0, f"{Path(args[0]).stem} {args[1]} failed")
    return result


def check_auth(claude, codex):
    auth = json.loads(run(claude, "auth", "status", "--json").stdout)
    require(auth.get("loggedIn") and auth.get("authMethod") == "claude.ai"
            and auth.get("apiProvider") == "firstParty"
            and auth.get("subscriptionType") in ("max", "pro"), "Check Claude subscription")
    login = run(codex, "login", "status")
    require("Logged in using ChatGPT" in login.stdout + login.stderr, "Check ChatGPT login")


def ask(cli, session, prompt, allow_idle):
    agents = json.loads(run(cli, "agents", "--json").stdout)
    require(isinstance(agents, list), "Unknown Claude agent list")
    for agent in agents:
        if agent.get("sessionId") == session:
            require(allow_idle and agent.get("status") == "idle"
                    and agent.get("kind") == "interactive"
                    and Path(agent["cwd"]).samefile(Path.cwd()), "Claude session in use")
    result = json.loads(run(cli, "--resume", session, "-p", "--output-format", "json",
                            "--tools", "", "--safe-mode", "--restricted", "--strict-mcp-config",
                            "--no-chrome", "--disable-slash-commands", "--permission-mode",
                            "dontAsk", "--max-turns", "1", prompt).stdout)
    require(result.get("session_id") == session and result.get("subtype") == "success"
            and not result.get("is_error"), "Claude did not confirm the requested session")
    return result["result"].strip()


def check_queue(target):
    # Read only a count. Fail closed if the local CLI schema changes.
    path = Path.home() / ".codex" / "queue_1.sqlite"
    try:
        db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            count, = db.execute("SELECT count(*) FROM queued_items WHERE thread_id=?",
                                (target,)).fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        raise Stop("Cannot verify local queue. Check CLI version and default profile")
    require(count == 0, "Target has pending work")


def enqueue(cli, target, message):
    check_queue(target)
    result = run(cli, "queue", "--thread", target, "--message", message)
    match = re.search(r"Queued message ([\da-f-]{36}) for thread ([\da-f-]{36})", result.stdout)
    require(match and match[2] == target, "Queue uncertain. Inspect before retrying")
    log("queued", queue_id=str(UUID(match[1])))


def receive(send, get, target, dispatch, expected):
    send("initialize", {"clientInfo": {"name": "courier", "version": "0.1.0"}}, 1)
    turn = None
    answers = []
    stage = 1
    while True:
        x = get()
        require("error" not in x, "App-server request failed")
        if "id" in x:
            require("result" in x and x["id"] == stage, "Unexpected server request")
            if stage == 1:
                send("initialized", {}, None)
                send("thread/loaded/list", {}, 2)
            elif stage == 2:
                require(not x["result"]["data"] and not x["result"].get("nextCursor"),
                        "Expected an empty temporary worker")
                dispatch()
                log("resuming")
                send("thread/resume", {"threadId": target, "approvalPolicy": "never",
                     "sandbox": "read-only", "excludeTurns": True}, 3)
            elif stage == 3:
                require(x["result"]["thread"]["id"] == target, "Wrong resumed thread")
            else:
                raise Stop("Unexpected response")
            stage += 1
            continue
        method = x.get("method")
        p = x.get("params", {})
        if method not in ("turn/started", "item/completed", "turn/completed"):
            continue
        require(p["threadId"] == target, "Wrong event thread")
        if method == "turn/started":
            require(not turn and stage == 4, "Unexpected turn")
            turn = p["turn"]["id"]
            log("started", turn=turn)
        elif method == "item/completed" and p["item"]["type"] == "agentMessage":
            require(turn and p["turnId"] == turn, "Wrong answer turn")
            answers.append(p["item"]["text"].strip())
        elif method == "turn/completed":
            require(turn and p["turn"]["id"] == turn and p["turn"]["status"] == "completed",
                    "Incomplete turn")
            require(answers == [expected], "Missing, extra or mismatched Codex reply")
            return answers[0]


def wake(cli, target, dispatch, expected):
    proc = subprocess.Popen([cli, "app-server", "--listen", "stdio://"], env=environment(),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    events = queue.Queue()

    def read():
        try:
            for line in proc.stdout:
                events.put(json.loads(line))
        finally:
            events.put(None)

    def send(method, params, request):
        packet = dict(method=method, params=params)
        if request is not None:
            packet["id"] = request
        proc.stdin.write(json.dumps(packet).encode() + b"\n")
        proc.stdin.flush()

    end = time.monotonic() + 120

    def get():
        remaining = end - time.monotonic()
        require(remaining > 0, "Timed out")
        event = events.get(timeout=remaining)
        require(event is not None, "Worker exited early")
        return event

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        return receive(send, get, target, dispatch, expected)
    finally:
        try:
            proc.stdin.close()
            proc.wait(timeout=8)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait(timeout=5)
        reader.join(timeout=2)


def probe(source, target, allow_idle):
    claude, codex = binary("claude"), binary("codex")
    check_auth(claude, codex)
    check_queue(target)
    nonce = secrets.token_hex(6).upper()
    log("begin", nonce=nonce)
    ping = ask(claude, source, f"Authorized synthetic courier check {nonce}. Originate a ping. "
               f"Output exactly PING {nonce}- followed by eight uppercase hexadecimal digits "
               "of your choice. No other action.", allow_idle)
    require(re.fullmatch(f"PING {nonce}-[0-9A-F]{{8}}", ping), "Invalid Claude ping")
    log("originated", ping=ping)
    marker = ping.split()[1]
    message = (f"{ping} | Authorized synthetic courier check from Claude. "
               f"Reply exactly ACK {marker} in your final answer. No tools, changes or outbound messages.")
    ack = wake(codex, target, lambda: enqueue(codex, target, message), f"ACK {marker}")
    log("acknowledged", reply=ack)
    receipt = ask(claude, source, f"Codex returned {ack} for your ping. "
                  f"Reply exactly RECEIVED {marker}. No other action.", allow_idle)
    require(receipt == f"RECEIVED {marker}", "Claude receipt mismatch")
    log("confirmed", receipt=receipt)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude", required=True, type=UUID)
    parser.add_argument("--codex", required=True, type=UUID)
    parser.add_argument("--unloaded", required=True, action="store_true",
                        help="I verified the Codex target is unloaded and its queue is clear")
    parser.add_argument("--allow-idle", action="store_true",
                        help="Allow an idle interactive Claude session in this directory")
    args = parser.parse_args()
    directory = Path.home() / ".courier"
    directory.mkdir(mode=0o700, exist_ok=True)
    lock = directory / (str(args.codex) + ".lock")
    try:
        lock.touch(exist_ok=False)
    except FileExistsError:
        raise Stop("Target locked. Check prior delivery before removing its lock")
    probe(str(args.claude), str(args.codex), args.allow_idle)
    lock.unlink()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        log("stopped", reason=str(error) if isinstance(error, Stop) else type(error).__name__)
        sys.exit(1)
