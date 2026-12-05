"""Cards for file and terminal tool calls: installing code from the internet into Hermes' home, editing
plugin files, and changing hermes-manager's own trust setting.

Only terminal commands that both download code (pip/uv/npm/pnpm/yarn/bun install, npx/uvx, git clone,
curl|sh) AND point into ~/.hermes are carded, so coding work in other repos is untouched. `hermes plugins|mcp|
skills` commands that change something are carded anywhere. "Always allow" covers that exact command only.

Paths are compared after resolving them: ``workdir``, a ``cd <dir>`` in the command, ``~``, ``$HOME``,
``$HERMES_HOME``, ``/./``, ``//``, ``..`` and symlinks. This checks intent, it is not a sandbox: a command
that builds a path at run time (``$(...)``, string joins in code) is not seen.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Optional

from . import common

DOWNLOAD = re.compile(
    r"\b(?:pip3?|python3?\s+-m\s+pip|uv\s+pip|uv)\s+(?:install|add|sync)\b"
    r"|\b(?:npm|pnpm|yarn|bun)\s+(?:install|i|add)\b"
    r"|\b(?:npx|uvx|pipx|bunx)\b|\b(?:pnpm|yarn)\s+dlx\b|\bbun\s+x\b"
    r"|\bgit\s+clone\b"
    r"|\b(?:curl|wget)\b[^|;&]*\|\s*(?:ba|z|da)?sh\b")
HERMES_PATH = re.compile(r"(?:~|\$HOME|\$\{HOME\}|/Users/[^/\s]+|/home/[^/\s]+)/\.hermes\b|(?:^|[\s'\"=])\.hermes/")


HERMES_CLI = re.compile(r"\bhermes(?:\s+\S+){0,4}?\s+(?:plugins?|mcp|skills?)\s+"   # {0,4}: global flags like -p work
                        r"(?:install|uninstall|enable|disable|remove|rm|add|update|delete|reset|config)\b")
HERMES_PLUGINS_UPDATE = re.compile(r"\bhermes(?:\s+\S+){0,4}?\s+plugins?\s+update\b")
CARD_MAX = 2000   # longer commands are refused, not clipped: the card must show what "Always allow" covers
PR_FIRST = ("Edit the plugin on a branch in its git repository (e.g. ~/hermes-lab/hermes-plugins or the plugin's "
            "own repo), run tests, and open a GitHub PR for review. Deploying the merged change into "
            "~/.hermes/plugins/ (git pull --ff-only, an install script, a reload) is the user's step, not Hermes'.")
TOO_LONG = {"action": "block", "message": f"This command is over {CARD_MAX} characters, too long to show on an "
                                          "approval card. Split it into shorter steps."}

_SPLIT = re.compile(r"[\s'\"`=<>|;&(),\[\]{}]+")
_CD = re.compile(r"(?:^|[;&|(]|\bthen|\bdo)\s*(?:builtin\s+)?(?:cd|pushd)\s+(\"[^\"]*\"|'[^']*'|[^\s;&|)]+)")
_PATCH_FILES = re.compile(r"^(?:\*\*\* (?:Update|Add|Delete) File:|\+\+\+|---)\s*(?:[ab]/)?(\S+)", re.M)


def _expand(s: str) -> str:
    h = str(common.home())
    s = re.sub(r"\$\{HERMES_HOME\}|\$HERMES_HOME\b", lambda _m: h, s.strip("'\""))
    return os.path.expanduser(os.path.expandvars(s))


def _both(p: str) -> set[Path]:
    n = os.path.normpath(p)
    return {Path(n), Path(os.path.realpath(n))}


def _bases(args: dict, code: str) -> list[str]:
    """Folders relative words in a command resolve against: workdir, then each ``cd`` target."""
    bases = [_expand(str(args["workdir"]))] if args.get("workdir") else []
    for m in _CD.finditer(code):
        for b in list(bases or [""]):  # a copy: appending to the list being walked never ends
            bases.append(os.path.join(b, _expand(m.group(1))))
    return [b for b in bases if os.path.isabs(b)]


def touched(tool_name: str, args: dict, guess_home: bool = False) -> set[Path]:
    """Absolute paths a file or shell call may touch, as written (normalised) and with links resolved:
    write_file/patch paths, terminal ``workdir`` and ``cd`` targets, and every path-like word in a command
    or code resolved against them. ``guess_home`` also resolves relative words against the Hermes home."""
    out: set[Path] = set()
    if tool_name in ("write_file", "patch"):
        words = [str(args.get("path") or "")] + _PATCH_FILES.findall(str(args.get("patch") or ""))
        bases: list[str] = []
    else:
        code = str(args.get("command") or args.get("code") or "")
        bases = _bases(args, code)
        for b in bases:
            out |= _both(b)
        words = _SPLIT.split(code)
    if guess_home:
        bases = bases + [str(common.home())]
    for w in words:
        w = _expand(w) if w else ""
        if not w or w.startswith("-") or "://" in w:
            continue
        if os.path.isabs(w):
            out |= _both(w)
        else:
            for b in bases:
                out |= _both(os.path.join(b, w))
    return out


def _under(p: Path, base: Path) -> bool:
    try:
        return p == base or p.is_relative_to(base)
    except ValueError:
        return False


def install_card(tool_name: str, args: dict) -> Optional[dict]:
    if tool_name != "terminal" or not isinstance(args, dict):
        return None
    command = str(args.get("command") or "")
    if common.require_pr_for_plugins() and HERMES_PLUGINS_UPDATE.search(command):
        return {"action": "block",
                "message": "Blocked: updating plugins in place (`hermes plugins update`) is disabled "
                           f"(require_pr_for_plugins is on). {PR_FIRST}"}
    cli = HERMES_CLI.search(command)
    if not cli:
        if not DOWNLOAD.search(command):
            return None
        where = f"{command} {args.get('workdir') or ''}"
        hermes = _both(str(common.home()))
        if not HERMES_PATH.search(where) and not any(_under(p, h) for p in touched(tool_name, args) for h in hermes):
            return None
    if len(command) > CARD_MAX:
        return TOO_LONG
    digest = hashlib.sha256(command.encode()).hexdigest()[:10]
    if cli:
        return {"action": "approve", "rule_key": f"hermes-manager:cli:{digest}",
                "message": "Run a Hermes command that changes plugins, MCP servers or skills for every chat? "
                           f"It skips hermes-manager's own checks. Command: {command}"}
    return {"action": "approve", "rule_key": f"hermes-manager:install:{digest}",
            "message": f"Install code from the internet into Hermes? Command: {command}"}


# ---- the trust setting ------------------------------------------------------------------------------
# trust_own_items lifts the card on Hermes' own plugins, so Hermes writing it by hand would undo the card
# it is meant to keep. Writing it into config.yaml through a file or shell tool asks; writing
# require_pr_for_plugins there is blocked. Only the real config counts: this plugin's own repo names both keys.
# A speed bump, not a sandbox.

def setting_card(tool_name: str, args: dict) -> Optional[dict]:
    if tool_name not in ("write_file", "patch", "terminal", "execute_code") or not isinstance(args, dict):
        return None
    try:
        blob = json.dumps(args)
    except (TypeError, ValueError):
        return None
    has_pr = "require_pr_for_plugins" in blob
    has_trust = "trust_own_items" in blob
    if not has_pr and not has_trust:
        return None
    code = str(args.get("command") or args.get("code") or "")
    if tool_name in ("terminal", "execute_code") and not (writes(code) or CONFIG_SET.search(code)):
        return None   # reading it is fine
    if not _targets_config(tool_name, args, code):
        return None   # the key named in this plugin's own repo (code, docs, tests): not the setting itself
    if has_pr:
        return {"action": "block",
                "message": "Blocked: only the user may change hermes-manager's require_pr_for_plugins setting "
                           "directly in ~/.hermes/config.yaml."}
    shown = code or str(args.get("path") or "")
    if len(shown) > CARD_MAX:
        return TOO_LONG
    digest = hashlib.sha256(blob.encode()).hexdigest()[:10]
    return {"action": "approve", "rule_key": f"hermes-manager:setting:{digest}",
            "message": "Change hermes-manager's trust_own_items setting? When it is true, Hermes turns on and "
                       f"edits plugins it made with no card. {tool_name}: {shown}"}


_CONFIG_TEXT = re.compile(r"(?:~|\$HOME|\$\{HOME\}|\$HERMES_HOME|\$\{HERMES_HOME\}|/Users/[^/\s]+|/home/[^/\s]+)"
                          r"(?:/\.hermes)?/config\.yaml\b")


def _targets_config(tool_name: str, args: dict, code: str) -> bool:
    """True when the call writes (or may write) Hermes' own config.yaml, or runs ``config set``. Editing this
    plugin's repo (common.py, guards.py, README, tests) or running its tests names the key but is not a change."""
    if tool_name in ("terminal", "execute_code") and CONFIG_SET.search(code):
        return True
    cfg = _both(str(common.home() / "config.yaml"))
    if any(p in cfg for p in touched(tool_name, args, guess_home=tool_name in ("write_file", "patch"))):
        return True
    return tool_name in ("terminal", "execute_code") and bool(_CONFIG_TEXT.search(code))


# ---- edits to plugin files --------------------------------------------------------------------
# Editing a plugin the user made (anything not in the ledger) needs their approval. So does editing a plugin
# Hermes made while it is turned on (the edit runs at the next reload), unless trust_own_items is set.
WRITE_OPS = re.compile(r">|\btee\b|\bsed\s+-i|\bperl\s+-p?i|\bmv\b|\bcp\b|\brm\b|\brsync\b|\btruncate\b|\bpatch\b"
                       r"|\bgit\s+(?:apply|checkout|restore|reset)\b|\bpython3?\b|\bnode\b|\bln\b|\bchmod\b|\btouch\b"
                       r"|write_text|open\([^)]*['\"][wa]")
CONFIG_SET = re.compile(r"\bconfig\s+set\b")
_HARMLESS = re.compile(r"&?\d*>>?\s*/dev/null\b|\d*>&\d+")   # 2>/dev/null, 2>&1: not a write


def writes(code: str) -> bool:
    return bool(WRITE_OPS.search(_HARMLESS.sub(" ", code)))


def _plugin_keys(text: str, paths: set[Path], include_new: bool = False) -> set[str]:
    root = common.home() / "plugins"
    pats = {str(root), "~/.hermes/plugins", "$HOME/.hermes/plugins", "${HOME}/.hermes/plugins", ".hermes/plugins"}
    keys: set[str] = set()
    for base in pats:
        for m in re.finditer(re.escape(base) + r"/([A-Za-z0-9_.-]+)", text):
            keys.add(m.group(1))
    # Resolved paths: every way of naming the folder (workdir, cd, /./, symlinks) ends up here.
    bases = {b: None for b in _both(str(root))}
    try:
        for d in root.iterdir():
            if d.is_symlink():   # my-plugin -> ~/code/my-plugin is also edited through its real path
                for real in _both(os.path.abspath(root / d.readlink())) | {d.resolve()}:
                    bases[real] = d.name
    except OSError:
        pass
    for p in paths:
        for base, name in bases.items():
            if not _under(p, base):
                continue
            if name:
                keys.add(name)
            elif p == base:
                keys.add("*")   # the whole plugins folder
            else:
                keys.add(p.relative_to(base).parts[0])
    if "*" in keys:
        keys |= {d.name for d in root.iterdir() if d.is_dir()} if root.is_dir() else set()
    return {k for k in keys
            if k not in (".", "..", "*") and not k.startswith(".") and (include_new or (root / k).is_dir())}


# ---- which paths a shell or python call writes to -----------------------------------------------
# Only DESTINATIONS count: `cp plugin/x backup/` reads the plugin, `cd plugins && ls` touches nothing, and a
# python call that only reads or runs git is not an edit. A plugin named anywhere else in the text is ignored.
_COPY = {"cp", "mv", "rsync", "ln", "install", "ditto"}          # last argument is the destination
_TOUCH = {"rm", "rmdir", "unlink", "touch", "truncate", "chmod", "chown", "mkdir", "tee", "shred"}
_GIT_WRITE = {"apply", "am", "checkout", "restore", "reset", "merge", "pull", "rebase", "cherry-pick", "revert",
              "stash", "clean", "switch", "rm", "mv", "commit", "clone"}
_PREFIX = {"sudo", "env", "command", "builtin", "nohup", "time", "exec", "xargs", "nice"}
_PY = re.compile(r"(?:^|/)(?:python[\d.]*|pypy3?)$")
_CODE_WRITES = re.compile(   # inline python/js that writes files (or shells out to a writing command)
    r"write_text|write_bytes|\bopen\([^)]*,\s*(?:mode\s*=\s*)?['\"][rbt]*[wax+]|\bshutil\.\w+|\bos\.(?:remove|unlink|"
    r"rename|replace|rmdir|removedirs|makedirs|mkdir|symlink|link|chmod|truncate)\b|\.(?:unlink|rmdir|rename|"
    r"touch|mkdir|symlink_to|chmod)\(|\b(?:writeFile|appendFile|rmSync|unlinkSync|renameSync|copyFile|cpSync|mkdirSync)"
    r"|['\"](?:cp|mv|rm|rsync|ln|tee|touch|truncate|chmod|tar|bsdtar|unzip|ditto|curl|wget|dd|patch)['\" ]|\bsed\s+-i"
    r"|\bgit\b[^\n]*\b(?:apply|checkout|reset|pull|worktree)\b|\bextractall\(|\bunpack_archive\(|\burlretrieve\(")
_ASSIGN = re.compile(r"(?:^|[\s;&|(])(?:export\s+)?([A-Za-z_]\w*)=(\"[^\"]*\"|'[^']*'|[^\s;&|)]*)")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1")
_OPS = set(";&|()<>\n")


def _shell_tokens(text: str) -> list[str]:
    import shlex
    lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()<>\n")
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    try:
        return list(lex)
    except ValueError:   # unbalanced quotes: plain words are still better than nothing
        return re.split(r"[ \t\r]+|(?=[;&|\n])|(?<=[;&|\n])", text)


def _split_heredocs(code: str) -> tuple[str, list[str]]:
    lines, shell, bodies, i = code.split("\n"), [], [], 0
    while i < len(lines):
        shell.append(lines[i])
        for m in _HEREDOC.finditer(lines[i]):
            body = []
            i += 1
            while i < len(lines) and lines[i].strip() != m.group(2):
                body.append(lines[i]); i += 1
            bodies.append("\n".join(body))
        i += 1
    return "\n".join(shell), bodies


def _code_dests(code: str) -> list[str]:
    # ponytail: code can't be parsed for its real destinations, so every path word in code that writes
    # counts; the bare plugins folder never does (a `base = ~/.hermes/plugins` would name all ~20 plugins).
    if not _CODE_WRITES.search(code):
        return []
    return [w for w in _SPLIT.split(code) if "/" in w and os.path.basename(os.path.normpath(_expand(w))) != "plugins"]


def _opt_values(rest: list[str], shorts: str, longs: tuple[str, ...] = ()) -> list[str]:
    """Values of options: ``-C dir``, ``-Cdir``, ``-xzf a.tgz`` (bundle ending in the letter), ``--opt=v``,
    ``--opt v``. ``shorts`` lists the short letters that take a value."""
    vals: list[str] = []
    for k, a in enumerate(rest):
        nxt = rest[k + 1] if k + 1 < len(rest) else None
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            if name in longs:
                vals += [val] if eq else ([nxt] if nxt is not None else [])
        elif a.startswith("-") and len(a) > 1:
            for i, ch in enumerate(a[1:], 1):
                if ch in shorts:
                    vals += [a[i + 1:]] if a[i + 1:] else ([nxt] if nxt is not None else [])
                    break
    return [v for v in vals if v and v != "-"]


def _archive_dests(cmd: str, rest: list[str]) -> list[str]:
    """Where tar / unzip / curl / wget / dd / patch write. A tool that writes into the current folder
    by default returns "." so a ``cd`` or ``workdir`` into a plugin counts."""
    if cmd in ("tar", "bsdtar", "gtar"):
        letters = "".join(a.lstrip("-") for k, a in enumerate(rest)
                          if (a.startswith("-") and not a.startswith(("--", "-C", "-f"))) or (k == 0 and not a.startswith("-")))
        if "x" in letters or any(a in ("--extract", "--get") for a in rest):
            return _opt_values(rest, "C", ("--directory",)) or ["."]
        if any(c in letters for c in "cruA") or any(a in ("--create", "--append", "--update") for a in rest):
            first = rest[0] if rest and not rest[0].startswith("-") and "f" in rest[0] else ""
            return _opt_values(rest, "f", ("--file",)) or ([rest[1]] if first and len(rest) > 1 else [])
        return []
    if cmd == "unzip":
        if any(a in ("-l", "-t", "-p", "-Z", "-v", "-z") for a in rest):
            return []
        return _opt_values(rest, "d") or ["."]
    if cmd == "curl":
        outs = _opt_values(rest, "o", ("--output",))
        folder = _opt_values(rest, "", ("--output-dir",))
        remote = any(a in ("--remote-name", "--remote-name-all", "-J") or
                     (a.startswith("-") and not a.startswith("--") and "O" in a.split("o")[0]) for a in rest)
        base = folder[0] if folder else "."
        return [o if os.path.isabs(o) or not folder else os.path.join(base, o) for o in outs] + ([base] if remote else [])
    if cmd == "wget":
        if "--spider" in rest:
            return []
        doc = _opt_values(rest, "O", ("--output-document",))
        if doc:
            return doc
        return _opt_values(rest, "P", ("--directory-prefix",)) or ["."]
    if cmd == "dd":
        return [a[3:] for a in rest if a.startswith("of=")]
    if cmd == "patch":
        takes = {"-i", "-o", "-d", "-D", "-r", "-B", "-F", "-V", "-z", "-Y", "-p", "--input", "--output", "--directory"}
        where, outs, pos, k = ".", [], [], 0
        while k < len(rest):
            a = rest[k]
            if a in takes and k + 1 < len(rest):
                if a in ("-d", "--directory"):
                    where = rest[k + 1]
                elif a in ("-o", "--output"):
                    outs.append(rest[k + 1])
                k += 2
                continue
            if a.startswith("--directory="):
                where = a.split("=", 1)[1]
            elif a.startswith("--output="):
                outs.append(a.split("=", 1)[1])
            elif a.startswith("-d") and len(a) > 2:
                where = a[2:]
            elif a.startswith("-o") and len(a) > 2:
                outs.append(a[2:])
            elif not a.startswith("-"):
                pos.append(a)
            k += 1
        targets = outs or pos[:1]
        return [t if os.path.isabs(t) or where == "." else os.path.join(where, t) for t in targets] or [where]
    return []


_ARCHIVERS = {"tar", "bsdtar", "gtar", "unzip", "curl", "wget", "dd", "patch"}


def _segment_dests(seg: list[str], body: Optional[str]) -> list[str]:
    out, args, i = [], [], 0
    while i < len(seg):   # pull redirect targets out first
        t = seg[i]
        if t and set(t) <= _OPS:
            if ">" in t and not t.endswith("&") and i + 1 < len(seg):
                nxt = seg[i + 1]
                if nxt != "/dev/null" and not nxt.isdigit():
                    out.append(nxt)
                i += 2
                continue
            if t.startswith("<") and i + 1 < len(seg):
                i += 2
                continue
        else:
            args.append(t)
        i += 1
    while args and (args[0] in _PREFIX or re.match(r"^[A-Za-z_]\w*=", args[0])):
        args = args[1:]
        while args and args[0].startswith("-"):   # sudo -u x / xargs -0
            args = args[1:]
    if not args:
        return out
    cmd, rest = os.path.basename(args[0]), args[1:]
    files = [a for a in rest if not a.startswith("-")]
    if cmd in _ARCHIVERS:
        out += _archive_dests(cmd, rest)
    elif cmd in _COPY and files:
        if "-t" in rest and rest.index("-t") + 1 < len(rest):
            out.append(rest[rest.index("-t") + 1])
        else:
            dest, srcs = files[-1], files[:-1]
            # dest/<src name>: copying into the plugins folder names the copied plugin, not every plugin
            out += [os.path.join(dest, os.path.basename(s.rstrip("/"))) for s in srcs] or [dest]
            if cmd == "mv":
                out += srcs   # moving a plugin file away edits that plugin too
    elif cmd in _TOUCH or (cmd == "sed" and any(a.startswith("-i") or a == "--in-place" for a in rest)) \
            or (cmd == "perl" and any(re.match(r"^-\w*i", a) for a in rest)):
        out += files
    elif cmd == "find" and any(a in ("-delete", "-exec", "-execdir") for a in rest):
        out += [a for a in rest[:next((k for k, a in enumerate(rest) if a.startswith("-")), len(rest))]]
    elif cmd == "git":
        where, k = ".", 0
        while k < len(rest) and rest[k].startswith("-"):
            if rest[k] == "-C" and k + 1 < len(rest):
                where = rest[k + 1]; k += 1
            k += 1
        if k + 1 < len(rest) and rest[k] == "worktree" and rest[k + 1] == "add":
            pos, j = [], k + 2
            while j < len(rest):
                if rest[j] in ("-b", "-B", "--reason") and j + 1 < len(rest):
                    j += 2
                    continue
                if not rest[j].startswith("-"):
                    pos.append(rest[j])
                j += 1
            if pos:
                out.append(pos[0] if where == "." or os.path.isabs(pos[0]) else os.path.join(where, pos[0]))
        elif k < len(rest) and rest[k] in _GIT_WRITE:
            if rest[k] == "clone":
                pos = [a for a in rest[k + 1:] if not a.startswith("-")]
                if len(pos) >= 2:
                    dest = pos[1]
                    out.append(dest if where == "." or os.path.isabs(dest) else os.path.join(where, dest))
                elif pos:
                    repo = os.path.basename(pos[0].rstrip("/")).removesuffix(".git") or pos[0]
                    out.append(os.path.join(where, repo) if where != "." else repo)
                else:
                    out.append(where)
            else:
                out.append(where)
    elif _PY.search(cmd) or cmd in ("node", "deno", "bun"):
        if "-c" in rest or "-e" in rest:
            flag = "-c" if "-c" in rest else "-e"
            if rest.index(flag) + 1 < len(rest):
                out += _code_dests(rest[rest.index(flag) + 1])
        if body is not None:
            out += _code_dests(body)
    elif cmd in ("bash", "sh", "zsh") and body is not None:
        out += _shell_dests(body)
    return out


def _shell_dests(code: str) -> list[str]:
    shell, bodies = _split_heredocs(code)
    out, seg, has_doc = [], [], False
    for t in _shell_tokens(shell) + [";"]:
        if t and set(t) <= set(";&|()\n") and t not in ("&>", "&>>"):
            out += _segment_dests(seg, bodies.pop(0) if has_doc and bodies else None)
            seg, has_doc = [], False
            continue
        has_doc = has_doc or t in ("<<", "<<-")
        seg.append(t)
    return out


def written(tool_name: str, args: dict) -> tuple[list[str], set[Path]]:
    """The words a terminal or execute_code call writes to (as written, shell variables filled in from
    assignments in the same command) and those paths resolved against workdir, ``cd`` targets and the
    Hermes home."""
    code = str(args.get("command") or args.get("code") or "")
    words = _code_dests(code) if tool_name == "execute_code" else _shell_dests(code)
    env = {m.group(1): _expand(m.group(2)) for m in _ASSIGN.finditer(code)}
    words = [re.sub(r"\$\{?([A-Za-z_]\w*)\}?", lambda m: env.get(m.group(1), m.group(0)), w) for w in words]
    words = [_expand(w) for w in words if w and not w.startswith("-") and "://" not in w]
    bases = _bases(args, code) + [str(common.home())]
    paths: set[Path] = set()
    for w in words:
        if os.path.isabs(w):
            paths |= _both(w)
        else:
            for b in bases:
                paths |= _both(os.path.join(b, w))
    return words, paths


# Writers that the destination parser above may not model. With require_pr_for_plugins on, a shell call that
# names the plugins folder, uses one of these and has no modelled destination is blocked (python/node running a
# script is not: running a plugin's tests stays allowed).
_FALLBACK_WRITES = re.compile(
    r">|\btee\b|\bsed\s+-i|\bperl\s+-p?i|\bmv\b|\bcp\b|\brm\b|\brsync\b|\btruncate\b|\bln\b|\bchmod\b|\btouch\b"
    r"|\bmkdir\b|\binstall\b|\bditto\b|\b(?:bsd|g)?tar\b|\bunzip\b|\b7za?\b|\bcpio\b|\bcurl\b|\bwget\b|\bdd\b"
    r"|\bpatch\b|\bgit\s+(?:\S+\s+){0,3}?(?:apply|am|checkout|restore|reset|merge|pull|rebase|switch|stash|clean|worktree|clone)\b")
# Inline code that shells out to (or calls) a writer: with the plugins folder named, it counts as a write.
_CODE_TOOLS = re.compile(
    r"['\"](?:cp|mv|rm|rsync|ln|tee|touch|truncate|chmod|tar|bsdtar|unzip|ditto|curl|wget|dd|patch|install|git)['\"]"
    r"|\bshutil\.(?:copy\w*|move|rmtree|unpack_archive)|\bextractall\(|\burlretrieve\(|\bos\.(?:system|popen)\(")


def _plugin_texts() -> set[str]:
    return {str(common.home() / "plugins"), "~/.hermes/plugins", "$HOME/.hermes/plugins", "${HOME}/.hermes/plugins",
            ".hermes/plugins", "$HERMES_HOME/plugins", "${HERMES_HOME}/plugins"}


def _in_plugins(paths: set[Path]) -> bool:
    root = _both(str(common.home() / "plugins"))
    return any(_under(p, r) for p in paths for r in root)


def names_plugins(tool_name: str, args: dict) -> bool:
    """True when a call names the live plugins folder anywhere: as text, or as a path it may touch (after
    workdir, ``cd``, ``~`` and links). Used to fail closed: it over-matches on purpose."""
    text = json.dumps(args, default=str)
    if any(t in text for t in _plugin_texts()):
        return True
    if tool_name in ("write_file", "patch", "terminal", "execute_code"):
        return _in_plugins(touched(tool_name, args, guess_home=True))
    return False


def _pr_block(names: str) -> dict:
    return {"action": "block",
            "message": f"Blocked: do not edit live plugin files under ~/.hermes/plugins/ ({names}) directly "
                       f"(require_pr_for_plugins is on). {PR_FIRST}"}


def edit_card(tool_name: str, args: dict) -> Optional[dict]:
    if tool_name not in ("write_file", "patch", "terminal", "execute_code") or not isinstance(args, dict):
        return None
    from . import ledger
    pr_only = common.require_pr_for_plugins()
    words: list[str] = []
    if tool_name == "write_file":
        paths = touched(tool_name, args, guess_home=True)
        keys = _plugin_keys(str(args.get("path") or ""), paths, include_new=pr_only)
    elif tool_name == "patch":
        paths = touched(tool_name, args, guess_home=True)
        keys = _plugin_keys(" ".join(str(v) for v in args.values()), paths, include_new=pr_only)
    else:
        words, paths = written(tool_name, args)
        keys = _plugin_keys(" ".join(words), paths, include_new=pr_only) if words else set()
    if pr_only:
        if keys:
            return _pr_block(", ".join(sorted(keys)))
        if _in_plugins(paths):   # the bare plugins folder, or a plugins folder with nothing in it yet
            return _pr_block("the plugins folder")
        code = str(args.get("command") or args.get("code") or "")
        if tool_name == "terminal" and not words and _FALLBACK_WRITES.search(_HARMLESS.sub(" ", code)) \
                and names_plugins(tool_name, args) and not install_card(tool_name, args):   # hermes CLI: its own card
            return _pr_block("a write this check cannot follow")
        if tool_name == "execute_code" and _CODE_TOOLS.search(code) and names_plugins(tool_name, args):
            return _pr_block("code that writes and names the plugins folder")
        return None
    if not words and tool_name in ("terminal", "execute_code"):
        return None
    theirs = sorted(k for k in keys if not ledger.owned("plugin", k))
    live_own = [] if common.trust_own_items() else sorted(
        k for k in keys if ledger.owned("plugin", k) and k in common.enabled_plugins())
    if not theirs and not live_own:
        return None
    what = str(args.get("command") or args.get("code") or args.get("path") or "")
    if len(what) > CARD_MAX:
        return TOO_LONG
    # "Always allow" covers one file, not the whole plugin.
    if args.get("path") and tool_name in ("write_file", "patch"):
        grain, scope = str(Path(str(args["path"])).expanduser().resolve()), "this file"
    else:   # terminal / execute_code / multi-file patch: no single file, so pin the exact text
        grain, scope = str(args.get("command") or args.get("code") or args.get("patch") or ""), "this exact command"
    sha8 = hashlib.sha256(grain.encode()).hexdigest()[:8]
    if theirs:
        ask = f"Edit your plugin {', '.join(theirs)}? Hermes didn't make it."
    else:
        ask = (f"Edit {', '.join(live_own)}, a plugin Hermes made that is turned on? The change runs at the next "
               "reload.")
    return {"action": "approve", "rule_key": f"hermes-manager:edit:{','.join(theirs or live_own)}:{sha8}",
            "message": f"{ask} {tool_name}: {what}. Always allow covers only {scope}."}
