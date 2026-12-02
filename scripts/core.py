"""Agent Checkup core: where data lives, secret redaction, failure labels and repeated-mistake patterns.

Standard library only and Python 3.9+ (macOS ships 3.9 as /usr/bin/python3), so the plugin needs no install step.
No network calls anywhere in the plugin: everything here reads and writes local files.
Cut from hivey evolve (capture, redact, normalize, signature, find_patterns), without the hivey-only parts.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path

VERSION = "0.3.0"


# ---------------------------------------------------------------- where data lives

def data_dir() -> Path:
    """AGENT_CHECKUP_DATA (tests), else the plugin's persistent data dir, else a fixed fallback.

    Claude Code sets CLAUDE_PLUGIN_DATA for hook processes and substitutes it in skill text; it survives plugin
    updates. The fallback matches its documented location (~/.claude/plugins/data/<id>/)."""
    d = os.environ.get("AGENT_CHECKUP_DATA") or os.environ.get("CLAUDE_PLUGIN_DATA")
    return Path(d).expanduser() if d else Path.home() / ".claude" / "plugins" / "data" / "agent-checkup"


def take_data_arg(argv: list) -> list:
    """Takes `--data DIR` (or `--data=DIR`) out of argv and makes it the data dir for this run.

    Skills pass `--data "${CLAUDE_PLUGIN_DATA}"` as an argument rather than an env prefix, so the command still
    matches the skill's allowed-tools pattern (`Bash(python3 ... *)`) and the report reads the folder the hooks write to."""
    out, i = [], 0
    argv = list(argv)
    while i < len(argv):
        a = argv[i]
        if a == "--data" and i + 1 < len(argv):
            if argv[i + 1].strip():
                os.environ["CLAUDE_PLUGIN_DATA"] = argv[i + 1]
            i += 2
            continue
        if a.startswith("--data="):
            if a[7:].strip():
                os.environ["CLAUDE_PLUGIN_DATA"] = a[7:]
            i += 1
            continue
        out.append(a)
        i += 1
    return out


def facts_dir() -> Path:
    return data_dir() / "facts"


def now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def iso(t: dt.datetime | None = None) -> str:
    return (t or now()).isoformat(timespec="seconds")


def parse_ts(s: str) -> dt.datetime | None:
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.astimezone()


def read_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    """Writes atomically (temp file + rename), so a crash never leaves half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------- secrets never get stored

# Known token shapes, then "<name>: value" / "<name>=value" for secret-like names (including "API key" with a space and
# "Authorization: Bearer x"), with quoted values taken whole, escaped quotes included.
_NAME = r"(?:api[ _-]?key|access[ _-]?key|secret(?:[ _-]?key)?|client[ _-]?secret|token|password|passwd|pwd|authorization|auth)"
SECRET = re.compile(
    r"((?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{16,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|(?<![A-Za-z0-9])(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{10,}"      # Stripe
    r"|AIza[0-9A-Za-z_-]{30,}"                                           # Google API key
    r"|hooks\.slack\.com/services/[A-Za-z0-9/_-]+"                      # Slack webhook
    r"|(?<![A-Za-z0-9])(?:npm|hf|glpat|sk-ant|pypi)[-_][A-Za-z0-9_-]{16,}"  # npm, Hugging Face, GitLab, PyPI
    r"|(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"                                  # user:password@ in URLs
    r"|(?<=\s-p)\S{3,}|(?<=--password[= ])\S+"                          # mysql -pX / --password X
    r"|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|(?i:(?<![A-Za-z])" + _NAME + r")[\"']?\s*[=:]\s*(?:(?i:bearer|basic|token)\s+)?(?:\"(?:\\.|[^\"\\])*\"?|'(?:\\.|[^'\\])*'?|\S+))"
)


def redact(text: str) -> str:
    return SECRET.sub("[redacted]", text or "")


def cut(text: str, n: int) -> str:
    text = text or ""
    return text if len(text) <= n else text[: n - 1] + "…"


def cut_ends(text: str, n: int) -> str:
    """Like cut, but keeps the start and the end: a long Python crash names its error on the last line."""
    text = text or ""
    if len(text) <= n:
        return text
    head = n // 3
    return text[:head] + "\n…\n" + text[-(n - head - 3):]


# ---------------------------------------------------------------- facts (one JSON line per event)

def append_fact(fact: dict) -> None:
    fd = facts_dir()
    fd.mkdir(parents=True, exist_ok=True)
    with open(fd / f"{dt.date.today().isoformat()}.jsonl", "a") as fh:
        fh.write(json.dumps(fact, ensure_ascii=False) + "\n")


def failure_fact(tool: str, tool_input: dict, error: str, *, ts: str, session: str | None, cwd: str,
                 interrupt: bool = False, source: str = "hook", tool_use_id: str | None = None) -> dict:
    """The one shape every failure is stored in, whether it came from the live hook or from past transcripts."""
    tin = tool_input or {}
    command = tin.get("command") or tin.get("file_path") or tin.get("pattern") or tin.get("url") or ""
    if not command and tin:
        command = redact(json.dumps(tin))[:300]
    err = str(error or "")
    m = re.match(r"Exit code (\d+)", err)
    return {"ts": ts, "event": "PostToolUseFailure", "source": source, "session": session, "cwd": cwd,
            "project": project_of(cwd), "tool": tool, "tool_use_id": tool_use_id,
            "command": cut(redact(str(command)), 400), "error": cut_ends(redact(err), 900),
            "exit_code": int(m.group(1)) if m else None, "interrupt": bool(interrupt)}


def project_of(cwd: str) -> str:
    """The project a session belongs to: the nearest folder above cwd holding .git, else cwd itself."""
    p = Path(os.path.realpath(os.path.expanduser(cwd or ".")))
    for q in [p, *p.parents]:
        if (q / ".git").exists():
            return str(q)
    return str(p)


def load_facts(since: dt.datetime | None = None, until: dt.datetime | None = None,
               project: str | None = None) -> list[dict]:
    """Facts from the live hook, newest last. `project` keeps only that project's facts."""
    out = []
    fd = facts_dir()
    if not fd.is_dir():
        return out
    for f in sorted(fd.glob("*.jsonl")):
        try:
            day = dt.date.fromisoformat(f.stem)
        except ValueError:
            continue
        if since and day < since.date() - dt.timedelta(days=1):
            continue
        for line in f.read_text(errors="replace").splitlines():
            try:
                fact = json.loads(line)
            except ValueError:
                continue
            t = parse_ts(fact.get("ts", ""))
            if t is None or (since and t < since) or (until and t >= until):
                continue
            if project and fact.get("project") != project:
                continue
            out.append(fact)
    return out


def sessions_in(facts: list[dict]) -> int:
    """Sessions seen: distinct session ids across all facts (failures, compactions, session ends)."""
    return max(1, len({f.get("session") for f in facts if f.get("session")}))


def per100(count: float, sessions: int) -> float:
    return round(100.0 * count / max(1, sessions), 2)


# ---------------------------------------------------------------- noise: failures that are not mistakes

SEARCH_CMDS = re.compile(r"^\s*(cd [^;&|]+(&&|;)\s*)?(grep|egrep|fgrep|rg|ag|ack|find|test|\[|diff|cmp|pgrep|which|command -v|ls)\b")
NOISE_RULES = [
    ("interrupted", lambda f: f.get("interrupt")),
    ("rate limit, retried", lambda f: re.search(r"\b429\b|rate.?limit|overloaded|too many requests", f.get("error", ""), re.I)),
    ("search found nothing", lambda f: f.get("tool") in ("Bash", "Grep", "Glob") and f.get("exit_code") == 1
        and (SEARCH_CMDS.search(f.get("command", "")) or re.search(r"\|\s*(grep|rg)\b[^|]*$", f.get("command", "")))
        and len(re.sub(r"^Exit code \d+\s*", "", f.get("error", "")).strip()) < 120),
    ("user said no", lambda f: re.search(r"user (doesn't|does not) want|rejected by (the )?user|user denied|"
                                         r"the user doesn't want to proceed", f.get("error", ""), re.I)),
]

# Blocked by the user or their setup: the agent asked, and a hook, the user or a switched-off setting said no. These
# are not agent mistakes (user labels, 2026-11-29: all 29 "noise" in the first sample were these), so they are left out
# of failures and patterns and reported on their own line instead.
BLOCKED_KINDS = [
    ("you cancelled or did not answer", re.compile(
        r"held this command and did not run it|user pressed cancel|no answer within \d+ ?min", re.I)),
    ("blocked by your hook", re.compile(r"\bPreToolUse(?::\w+)? hook error\b|\bhook (?:error|blocked)\b.*\bblock", re.I)),
    ("not switched on in your setup", re.compile(r"not available in MCP|enable MCP access", re.I)),
]
NOISE_RULES += [(reason, (lambda rx: lambda f: rx.search(f.get("error", "") or ""))(rx)) for reason, rx in BLOCKED_KINDS]
# A call one of our own checks stopped is a mistake caught in time, not a failure: it is counted as the check firing.
CAUGHT_BY_CHECK = "caught by an Agent Checkup check"
NOISE_RULES.insert(0, (CAUGHT_BY_CHECK, lambda f: re.search(r"\[agent-checkup check fx-[0-9a-f]{8}\]", f.get("error", "") or "")))
BLOCKED_REASONS = {reason for reason, _ in BLOCKED_KINDS}


def blocked_counts(facts: list[dict]) -> dict:
    """{reason: count} of failures that were blocked by the user or their setup rather than an agent mistake."""
    out: dict = {}
    for f in facts:
        if f.get("event") == "PostToolUseFailure":
            r = noise_reason(f)
            if r in BLOCKED_REASONS:
                out[r] = out.get(r, 0) + 1
    return out


def noise_reason(fact: dict) -> str | None:
    for reason, rule in NOISE_RULES:
        try:
            if rule(fact):
                return reason
        except re.error:
            continue
    return None


def real_failures(facts: list[dict]) -> list[dict]:
    return [f for f in facts if f.get("event") == "PostToolUseFailure" and not noise_reason(f)]


# ---------------------------------------------------------------- labels and patterns

PY_EXC = re.compile(r"^[A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Warning)(?::|$)")


def error_line(err: str) -> str:
    """The line that names the error. A Python traceback is labelled by its last exception line."""
    lines = [l.strip() for l in (err or "").splitlines() if l.strip() and not re.match(r"^Exit code \d+$", l.strip())]
    if any(l.lower().startswith("traceback (most recent call last)") for l in lines):
        finals = [l for l in lines if PY_EXC.match(l)]
        if finals:
            return redact(finals[-1])
    for l in lines:
        if re.search(r"error|fatal|fail|not found|denied|cannot|can't|no such|refused|timed out|invalid|missing|unknown|traceback",
                     l, re.I):
            return l
    return lines[0] if lines else (err or "").strip()


def normalize(text: str) -> str:
    t = (text or "").lower()
    t = re.sub(r"https?://\S+", "<url>", t)
    t = re.sub(r"(~|/)[\w.@%+-]+(/[\w.@%+-]*)+", "<path>", t)
    t = re.sub(r"\b[0-9a-f]{7,}\b", "<id>", t)
    t = re.sub(r"\d+", "<n>", t)
    t = re.sub(r"(['\"`]).*?\1", "<s>", t)
    return re.sub(r"\s+", " ", t).strip()[:90]


MULTIWORD = ("git", "npm", "pnpm", "yarn", "uv", "cargo", "gh", "docker", "kubectl", "pip", "python3 -m", "go")


def command_head(command: str) -> str:
    c = re.sub(r"^\s*cd [^;&|]+(&&|;)\s*", "", command or "")
    words = re.findall(r"[\w.-]+", c)[:3]
    if words and words[0] in MULTIWORD:
        return " ".join(words[:2])
    return words[0] if words else ""


def signature(f: dict) -> str:
    """tool|command head|normalized error line: the same mistake gets the same label across sessions."""
    return f"{f.get('tool') or '?'}|{command_head(f.get('command', ''))}|{normalize(error_line(f.get('error', '')))}"


def sig_counts(facts: list[dict]) -> dict:
    out: dict = {}
    for f in real_failures(facts):
        s = signature(f)
        out[s] = out.get(s, 0) + 1
    return out


def find_patterns(facts: list[dict], min_sessions: int = 3) -> list[dict]:
    """Repeated mistakes: a label seen in min_sessions+ different sessions (default 3; 2 is too few to tell a habit
    from exploring). Many failures inside one session are one agent looping, not a habit. Most widespread first."""
    groups: dict = {}
    for f in real_failures(facts):
        groups.setdefault(signature(f), []).append(f)
    patterns = []
    for sig, fs in groups.items():
        sessions = {f.get("session") for f in fs if f.get("session")}
        if len(sessions) >= max(1, min_sessions):
            fs.sort(key=lambda f: f.get("ts") or "")
            patterns.append({
                "signature": sig, "count": len(fs), "sessions": len(sessions),
                "projects": sorted({f.get("project") or "?" for f in fs}),
                "first": fs[0].get("ts"), "last": fs[-1].get("ts"),
                "examples": [{"ts": f.get("ts"), "tool": f.get("tool"), "command": cut(f.get("command", ""), 240),
                              "error": cut(f.get("error", ""), 420)} for f in fs[-3:]],
            })
    patterns.sort(key=lambda p: (-p["sessions"], -p["count"]))
    for i, p in enumerate(patterns, 1):
        p["id"] = f"P{i}"
    return patterns[:25]


# ---------------------------------------------------------------- chances and statistics

def input_command(tool_input: dict) -> str:
    tin = tool_input or {}
    return str(tin.get("command") or tin.get("file_path") or tin.get("pattern") or tin.get("url") or "")


def use_key(tool: str, command: str) -> str:
    """tool|command head: what the agent was doing. A session that did this had a chance to make the mistake."""
    return redact(f"{tool or '?'}|{command_head(command or '')}")   # stored in history.json, so redacted too


def sig_use_key(sig: str) -> str:
    return "|".join((sig.split("|", 2) + ["", ""])[:2])


def fisher_lower(k1: int, n1: int, k2: int, n2: int) -> float:
    """One-sided Fisher exact test: the chance of seeing k2 or fewer mistake sessions out of n2 after the fix if the
    rule changed nothing (both periods share one rate). k1 of n1 sessions had the mistake before. Small = real drop."""
    import math
    k1, n1, k2, n2 = int(k1), int(n1), int(k2), int(n2)
    if n1 <= 0 or n2 <= 0:
        return 1.0
    total, kt = n1 + n2, k1 + k2
    denom = math.comb(total, kt)
    lo = max(0, kt - n1)
    return min(1.0, sum(math.comb(n2, x) * math.comb(n1, kt - x) for x in range(lo, min(k2, kt) + 1)) / denom)
