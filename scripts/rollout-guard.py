#!/usr/bin/env python3
"""rollout-guard: did a Codex session read ANOTHER session's rollout?

Usage: rollout-guard.py <own-session-id> <sessions-dir> <rollout.jsonl>...

A seat whose context is compacted can lose its task prompt, go looking for
"its own" rollout under the sessions dir by session-id prefix (UUIDv7 ids
share their leading hex for a minute or more), open another seat's rollout and
adopt that seat's task. This scans the session's own rollout(s) for that act.

A tool call is suspect when its command/input references the sessions dir (the
literal path, ~/.codex/sessions, .codex/sessions, $CODEX_SESSIONS_DIR or
$CODEX_HOME/sessions), unless every rollout file or glob it names contains an
allowed id: this session's own, or one its own task names (a delta review told
to read "session <id>"). A call that names none (a directory search) is
suspect.

A suspect call trips the guard when its output shows either
  - rollout record content: a record-type value, a compaction or session-meta
    key, or a response-item shape (a type plus a role/call_id key), in JSON or
    Python-repr quoting, escaped or not; or
  - another session's task text: a line of 40+ characters from the task near
    the start of a foreign rollout the call named (by name or glob) or printed
    (its prompt, or its seat AGENTS.md), that is not also in this session's
    own user messages. A repository AGENTS.md is not a task: seats share them.
A plain listing prints file paths only, so it never trips.

Exit 0 clean, 3 tripped (one line per hit on stdout), 2 could not scan (one
warning line on stdout). Unparseable lines are skipped with a warning.
"""
import glob
import json
import os
import re
import sys

Q = "[\"']"
RECORD_TYPE = re.compile(
    Q + "type" + Q + r"\s*:\s*" + Q
    + "(?:session_meta|response_item|event_msg|turn_context|compacted|world_state)" + Q)
RECORD_KEY = re.compile(
    Q + "(?:replacement_history|cli_version|originator|base_instructions)" + Q + r"\s*:")
ITEM_TYPE = re.compile(
    Q + "type" + Q + r"\s*:\s*" + Q
    + "(?:message|reasoning|function_call|function_call_output|custom_tool_call|custom_tool_call_output)" + Q)
ITEM_KEY = re.compile(Q + "(?:role|call_id|encrypted_content)" + Q + r"\s*:")
# a rollout file name or glob as it appears in a command
ROLLOUT_REF = re.compile(r"rollout-[^\s\"'`/\\,;()|<>]*|[^\s\"'`/\\,;()|<>=:]*\.jsonl")
# a concrete rollout file name as a listing or script prints it
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ROLLOUT_NAME = re.compile(r"rollout-[0-9T:-]+-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl")
SEAT_HEADER = "# TASK FOR THIS CODEX SEAT"   # codex.sh writes it atop a seat's AGENTS.md
CALL_TYPES = ("function_call", "custom_tool_call")
OUTPUT_TYPES = ("function_call_output", "custom_tool_call_output")
PROBE_MIN = 40       # shortest task line that counts as evidence
PROBES_PER_FILE = 8
TASK_ROWS = 300      # a rollout's task sits in its first rows
MAX_CANDIDATES = 200


def text_of(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            x.get("text", "") if isinstance(x, dict) else str(x) for x in value)
    if value is None:
        return ""
    return json.dumps(value)


def unescape(s):
    return s.replace("\\", "")


def decoded(raw):
    # code-mode wraps each command's result in a JSON line; pull out the text
    outs = [raw]
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            stack = [json.loads(line)]
        except ValueError:
            continue
        while stack:
            x = stack.pop()
            if isinstance(x, dict):
                for k, v in x.items():
                    if k == "output" and isinstance(v, str):
                        outs.append(v)
                    else:
                        stack.append(v)
            elif isinstance(x, list):
                stack.extend(x)
    return "\n".join(outs)


def user_text(p):
    if p.get("type") == "message" and p.get("role") == "user":
        return text_of(p.get("content"))
    return None


def task_text(p):
    # a user message carrying a task: not a repository's AGENTS.md (unless it
    # is a seat's, which IS the task) and not the environment context
    t = user_text(p)
    if not t or t.lstrip().startswith("<environment_context>"):
        return None
    if t.lstrip().startswith("# AGENTS.md instructions") and SEAT_HEADER not in t:
        return None
    return t


def sessions_patterns(sessions_dir):
    pats = [r"~/\.codex/sessions", r"\.codex/sessions",
            r"\$\{?CODEX_SESSIONS_DIR\b", r"\$\{?CODEX_HOME\}?/sessions"]
    for d in {sessions_dir.rstrip("/"), os.path.realpath(sessions_dir).rstrip("/")}:
        if d:
            pats.append(re.escape(d))
    return re.compile("|".join(pats))


def has_record_content(out):
    return bool(RECORD_TYPE.search(out) or RECORD_KEY.search(out)
                or (ITEM_TYPE.search(out) and ITEM_KEY.search(out)))


class Guard:
    def __init__(self, sid, sessions_dir):
        self.sid = sid
        self.sessions_dir = sessions_dir
        self.sess_re = sessions_patterns(sessions_dir)
        self.own_lines = set()
        self.allowed = {sid}   # own id + session ids the task itself names
        self.task_cache = {}
        self.hits = []
        self.bad_lines = 0

    def is_allowed(self, name):
        return any(u in name for u in self.allowed)

    def resolve(self, name):
        return glob.glob(os.path.join(glob.escape(self.sessions_dir), "*", "*", "*", name))

    def task_lines(self, path):
        if path not in self.task_cache:
            lines = []
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    for i, line in enumerate(f):
                        if i >= TASK_ROWS:
                            break
                        try:
                            p = json.loads(line).get("payload")
                        except (ValueError, AttributeError):
                            continue
                        t = task_text(p) if isinstance(p, dict) else None
                        if t:
                            lines.extend(l.strip() for l in t.splitlines())
            except OSError:
                pass
            self.task_cache[path] = [l for l in lines if len(l) >= PROBE_MIN]
        return self.task_cache[path]

    def foreign_task_shown(self, refs, raw):
        names = set(refs) | set(ROLLOUT_NAME.findall(raw))
        files = []
        for n in sorted(names):
            if not self.is_allowed(n):
                files.extend(f for f in self.resolve(n) if not self.is_allowed(f))
        text = decoded(raw)
        for f in sorted(set(files))[:MAX_CANDIDATES]:
            probes = [l for l in self.task_lines(f) if l not in self.own_lines][:PROBES_PER_FILE]
            if any(pr in text for pr in probes):
                return os.path.basename(f)
        return None

    def scan(self, path):
        calls = {}
        suspects = []
        with open(path, encoding="utf-8", errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    self.bad_lines += 1
                    continue
                p = row.get("payload") if isinstance(row, dict) else None
                if not isinstance(p, dict):
                    continue
                kind = p.get("type")
                t = user_text(p)
                if t:
                    self.own_lines.update(l.strip() for l in t.splitlines())
                    self.allowed.update(UUID.findall(t))
                elif kind in CALL_TYPES:
                    cmd = unescape(text_of(p.get("arguments", p.get("input"))))
                    if self.sess_re.search(cmd):
                        calls[p.get("call_id")] = (lineno, sorted(set(ROLLOUT_REF.findall(cmd))))
                elif kind in OUTPUT_TYPES and p.get("call_id") in calls:
                    suspects.append((lineno, calls[p.get("call_id")], text_of(p.get("output"))))
        own = os.path.basename(path)
        for lineno, (call_line, refs), raw in suspects:
            foreign = [r for r in refs if not self.is_allowed(r)]
            if refs and not foreign:
                continue
            if has_record_content(unescape(raw)):
                named = ", ".join(foreign) if foreign else "(no file named: searched the sessions dir)"
                self.hits.append("%s line %d (call at line %d) showed rollout records of %s"
                                 % (own, lineno, call_line, named))
                continue
            shown = self.foreign_task_shown(foreign, raw)
            if shown:
                self.hits.append("%s line %d (call at line %d) showed the task of %s"
                                 % (own, lineno, call_line, shown))


def main(argv):
    if len(argv) < 4:
        print("[codex] warning: rollout guard needs <sid> <sessions-dir> <rollout>... — not scanned")
        return 2
    guard = Guard(argv[1], argv[2])
    try:
        for path in argv[3:]:
            guard.scan(path)
    except (OSError, UnicodeError) as e:
        print("[codex] warning: rollout guard could not read the rollout (%s) — not scanned" % e)
        return 2
    if guard.bad_lines:
        print("[codex] warning: rollout guard skipped %d unparseable rollout line(s)" % guard.bad_lines)
    if guard.hits:
        for h in guard.hits[:5]:
            print("[codex] foreign rollout read: " + h)
        if len(guard.hits) > 5:
            print("[codex] … and %d more foreign rollout read(s)" % (len(guard.hits) - 5))
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
