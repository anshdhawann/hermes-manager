#!/usr/bin/env python3
"""One machine-wide lock for steps that must never run twice at once: phone app deploys (``pnpm phone``),
plugin reloads and gateway restarts. Whoever runs one takes the lock; anyone else is refused until it is
free, whatever started them (a Hermes chat, Claude Code, Terminal, a script).

Command line (``~/.hermes/bin/deploy-lock`` runs this file)::

    deploy-lock run <what> [--owner NAME] [--ttl SEC] [--wait SEC] -- <command ...>
    deploy-lock take <what> [--owner NAME] [--ttl SEC] [--wait SEC]   # hold it across steps (merge + deploy)
    deploy-lock release [--owner NAME] [--force]
    deploy-lock status [--json]

``run`` takes the lock, runs the command, gives the lock back and exits with the command's code. ``take``
keeps it until ``release`` or its ttl (20 min by default). Busy exits 75 with who holds it and since when.

The owner is ``--owner``, else ``$DEPLOY_LOCK_OWNER``, else the Hermes chat (``$HERMES_SESSION_ID``, which
Hermes sets in every terminal command), else the user, folder and parent app. The same owner may take it
again (a chat that took it can then run ``pnpm phone``). A holder past its ttl, or whose process is gone,
no longer blocks.

The lock is a JSON file (``~/.hermes/locks/deploy.json``) made with an atomic hard link, so two takers can
never both win. No dependencies beyond Python 3.8.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional

BUSY = 75  # EX_TEMPFAIL: try again later
TTL_RUN = 3600   # a run holder is also freed when its process ends; this covers a hung one
TTL_TAKE = 1200  # take has no process to watch, so it must expire on its own
NAMES = {"phone": "a phone app deploy", "plugin-reload": "a plugin reload", "gateway-restart": "a gateway restart",
         "merge": "a merge to main"}


class Busy(Exception):
    def __init__(self, holder: dict) -> None:
        super().__init__(message(holder))
        self.holder = holder


def home() -> Path:
    """Hermes' home: Hermes' own answer inside Hermes, else $HERMES_HOME, else ~/.hermes."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def lock_path() -> Path:
    return Path(os.environ.get("DEPLOY_LOCK_FILE") or home() / "locks" / "deploy.json")


def _ancestor_app(pid: int) -> str:
    """The app that started this, from the process tree: "Claude Code", "Hermes" or "" (best effort)."""
    for _ in range(8):
        try:
            out = subprocess.run(["ps", "-o", "ppid=,command=", "-p", str(pid)], capture_output=True,
                                 text=True, timeout=2).stdout.strip()
        except Exception:
            return ""
        if not out:
            return ""
        ppid, _, cmd = out.partition(" ")
        low = cmd.lower()
        if "claude" in low and "hermes" not in low:
            return "Claude Code"
        if "hermes" in low and ("gateway" in low or "serve" in low):
            return "Hermes"
        try:
            pid = int(ppid)
        except ValueError:
            return ""
        if pid <= 1:
            return ""
    return ""


def chat_title(session_id: str) -> str:
    """A Hermes chat's title from state.db, read-only ("" when unknown)."""
    try:
        con = sqlite3.connect(f"file:{home() / 'state.db'}?mode=ro", uri=True, timeout=1)
        try:
            row = con.execute("SELECT title FROM sessions WHERE id=?", (session_id,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return ""
    return str(row[0]) if row and row[0] else ""


def default_owner() -> tuple[str, str]:
    """(owner id, label people read). Same id = same owner, so it may take the lock again. The last
    fallback carries the parent pid, so it is never shared (and ``take`` refuses it: see ``named``)."""
    env = os.environ.get("DEPLOY_LOCK_OWNER", "").strip()
    if env:
        return env, env
    sid = os.environ.get("HERMES_SESSION_ID", "").strip()
    if sid:
        title = chat_title(sid)
        return f"hermes:{sid}", (f"Hermes chat “{title}”" if title else f"Hermes chat {sid}")
    for var in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID"):
        if os.environ.get(var):
            return f"claude:{os.environ[var]}", "a Claude Code session"
    app = _ancestor_app(os.getppid())
    who = f"{os.environ.get('USER', 'someone')} in {Path.cwd().name}" + (f" ({app})" if app else "")
    return f"auto:{who}#{os.getppid()}", who


def named(owner: str) -> bool:
    """An owner a later command can name again (not the per-process fallback)."""
    return not owner.startswith("auto:")


def _alive(pid: Optional[int]) -> bool:
    if not pid:
        return True  # nothing to watch: only the ttl frees it
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read() -> Optional[dict]:
    """The holder, or None when free. A stale holder (past its ttl, or its process gone) counts as free."""
    h = _raw()
    return None if h is None or stale(h) else h


def _raw() -> Optional[dict]:
    try:
        data = json.loads(lock_path().read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        # Half-written files cannot happen (link is atomic); an unreadable one is treated as held for 5 min.
        try:
            at = lock_path().stat().st_mtime
        except OSError:
            return None
        return {"what": "?", "owner": "?", "label": "an unreadable lock file", "at": at, "ttl": 300}
    return data if isinstance(data, dict) else None


def stale(h: dict, now: Optional[float] = None) -> bool:
    now = time.time() if now is None else now
    if now - float(h.get("at") or 0) > float(h.get("ttl") or TTL_RUN):
        return True
    return h.get("host") == socket.gethostname() and not _alive(h.get("pid"))


def message(h: dict, now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    mins = max(0, round((now - float(h.get("at") or now)) / 60))
    since = time.strftime("%H:%M", time.localtime(float(h.get("at") or now)))
    what = NAMES.get(str(h.get("what")), f"“{h.get('what')}”")
    return (f"Busy: {h.get('label') or h.get('owner')} is running {what} (since {since}, {mins} min ago). "
            "Two at once collide. Wait for it to finish, then run this again. Don't work around the lock.")


def acquire(what: str, owner: Optional[str] = None, label: Optional[str] = None, ttl: float = TTL_RUN,
            pid: Optional[int] = None, cmd: str = "") -> dict:
    """Take the lock or raise Busy. Returns the holder record; ``reentered`` is True when this owner
    already held it (then ``release`` must not be called for this take)."""
    if owner is None:
        owner, auto_label = default_owner()
        label = label or auto_label
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"what": what, "owner": owner, "label": label or owner, "pid": pid, "host": socket.gethostname(),
           "at": time.time(), "ttl": ttl, "cwd": os.getcwd(), "cmd": cmd[:300]}
    for _ in range(3):
        held = _raw()
        if held is not None and not stale(held):
            if held.get("owner") == owner and named(owner):  # nameless owners never re-enter
                return dict(held, reentered=True)
            raise Busy(held)
        if held is not None:
            _drop_stale(held)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}")
        tmp.write_text(json.dumps(rec))
        try:
            os.link(tmp, path)  # atomic: fails if anyone else made the file first
            return dict(rec, reentered=False)
        except FileExistsError:
            continue
        finally:
            tmp.unlink(missing_ok=True)
    held = _raw()
    raise Busy(held or {"label": "someone", "what": what, "at": time.time()})


def _drop_stale(held: dict) -> None:
    """Move a stale lock aside; put it back if what moved is not the one judged stale (a race)."""
    path = lock_path()
    aside = path.with_name(f".{path.name}.stale.{os.getpid()}")
    try:
        os.rename(path, aside)
    except FileNotFoundError:
        return
    try:
        moved = json.loads(aside.read_text())
    except (OSError, ValueError):
        moved = None
    if moved is not None and (moved.get("at"), moved.get("owner")) != (held.get("at"), held.get("owner")):
        try:
            os.link(aside, path)  # a fresh holder got in between: give it back
        except FileExistsError:
            pass
    aside.unlink(missing_ok=True)


def release(owner: Optional[str] = None, force: bool = False) -> bool:
    """Give the lock back. Only its owner may, unless ``force``. True when something was released."""
    if owner is None:
        owner = default_owner()[0]
    held = _raw()
    if held is None:
        return False
    if not force and held.get("owner") != owner and not stale(held):
        return False
    path = lock_path()
    aside = path.with_name(f".{path.name}.release.{os.getpid()}")
    try:
        os.rename(path, aside)
    except FileNotFoundError:
        return False
    try:
        moved = json.loads(aside.read_text())
    except (OSError, ValueError):
        moved = held
    if (moved.get("at"), moved.get("owner")) != (held.get("at"), held.get("owner")):
        try:
            os.link(aside, path)
        except FileExistsError:
            pass
        aside.unlink(missing_ok=True)
        return False
    aside.unlink(missing_ok=True)
    return True


@contextmanager
def held(what: str, owner: Optional[str] = None, label: Optional[str] = None, ttl: float = 300,
         wait: float = 0, cmd: str = "") -> Iterator[dict]:
    """``with held("plugin-reload", ...)``: take it for the block (raises Busy), give it back after."""
    rec = _acquire_waiting(what, owner, label, ttl, os.getpid(), cmd, wait)
    try:
        yield rec
    finally:
        if not rec["reentered"]:
            release(rec["owner"])


def _acquire_waiting(what, owner, label, ttl, pid, cmd, wait: float) -> dict:
    deadline = time.time() + max(0.0, wait)
    told = False
    while True:
        try:
            return acquire(what, owner, label, ttl, pid, cmd)
        except Busy as busy:
            if time.time() >= deadline:
                raise
            if not told:
                print(f"{busy} Waiting up to {round(wait / 60)} min...", file=sys.stderr, flush=True)
                told = True
            time.sleep(min(5.0, max(0.1, deadline - time.time())))


def _run(args) -> int:
    cmd: List[str] = args.command
    if not cmd:
        print("deploy-lock run: give the command after --", file=sys.stderr)
        return 2
    owner, label = (args.owner, args.owner) if args.owner else default_owner()
    label = args.label or label
    try:
        rec = _acquire_waiting(args.what, owner, label, args.ttl or TTL_RUN, os.getpid(), " ".join(cmd), args.wait)
    except Busy as busy:
        print(busy, file=sys.stderr)
        return BUSY
    child = None

    def stop(signum, _frame):
        if child is not None and child.poll() is None:
            child.send_signal(signum)
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    env = dict(os.environ, DEPLOY_LOCK_OWNER=owner)  # steps inside may take it again (re-entry)
    try:
        child = subprocess.Popen(cmd, env=env)
        while True:
            try:
                return child.wait()
            except InterruptedError:
                continue
    except FileNotFoundError:
        print(f"deploy-lock run: command not found: {cmd[0]}", file=sys.stderr)
        return 127
    finally:
        if not rec["reentered"]:
            release(owner)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="deploy-lock", description="One deploy, reload or restart at a time.")
    sub = p.add_subparsers(dest="verb", required=True)
    r = sub.add_parser("run", help="take the lock, run a command, give it back")
    r.add_argument("what")
    r.add_argument("--owner")
    r.add_argument("--label", help="who people see in the busy message (default: the owner)")
    r.add_argument("--ttl", type=float)
    r.add_argument("--wait", type=float, default=0, help="seconds to wait for a busy lock (default: refuse)")
    t = sub.add_parser("take", help="hold the lock across several steps")
    t.add_argument("what")
    t.add_argument("--owner")
    t.add_argument("--label")
    t.add_argument("--ttl", type=float, default=TTL_TAKE)
    t.add_argument("--wait", type=float, default=0)
    rl = sub.add_parser("release", help="give the lock back")
    rl.add_argument("--owner")
    rl.add_argument("--force", action="store_true", help="release someone else's lock")
    s = sub.add_parser("status", help="who holds the lock")
    s.add_argument("--json", action="store_true")
    argv = list(sys.argv[1:] if argv is None else argv)
    command: List[str] = []
    if argv[:1] == ["run"] and "--" in argv:  # everything after the first -- is the command, untouched
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1:]
    args = p.parse_args(argv)
    args.command = command

    if args.verb == "run":
        return _run(args)
    if args.verb == "take":
        owner, label = (args.owner, args.owner) if args.owner else default_owner()
        label = args.label or label
        if not named(owner):
            print("deploy-lock take: say who you are with --owner NAME (or DEPLOY_LOCK_OWNER=NAME), so "
                  "`deploy-lock release` and `pnpm phone` in later commands are known to be you.", file=sys.stderr)
            return 2
        try:
            rec = _acquire_waiting(args.what, owner, label, args.ttl, None, "", args.wait)
        except Busy as busy:
            print(busy, file=sys.stderr)
            return BUSY
        mins = round(args.ttl / 60)
        print(("Already yours" if rec["reentered"] else "Taken") + f": {args.what} by {label}. "
              f"Run `deploy-lock release` when done (frees itself after {mins} min).")
        return 0
    if args.verb == "release":
        ok = release(args.owner, args.force)
        if not ok and _raw() is not None and read() is not None:
            print(f"Not yours to release. {message(read())[len('Busy: '):]} Use --force only if that holder "
                  "is truly gone.",
                  file=sys.stderr)
            return 1
        print("Released." if ok else "Already free.")
        return 0
    h = read()
    if args.json:
        print(json.dumps(h))
    else:
        print("Free." if h is None else message(h))
    return 0 if h is None else 1


if __name__ == "__main__":
    sys.exit(main())
