#!/usr/bin/env python3
"""Counterfactual replay: does writing a rule into AGENTS.md change what an agent does?

  replay.py SCENARIO.json [--work DIR] [--runs N] [--claude-bin PATH] [--dry-run] [--out FILE.jsonl] [--cleanup]

Arm A = the repo as it is. Arm B = the same files plus only the rule block in AGENTS.md and `@AGENTS.md` in CLAUDE.md
(written by scripts/agents_md.py, like the real plugin). Each run gets a fresh throwaway copy under --work with an
identical neutral commit in both arms. Arms are interleaved (A1,B1,A2,B2...). The source repo is never touched.
This runs the real `claude` CLI, which costs money: use --dry-run first. The plugin's own scripts make no network calls.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
sys.dont_write_bytecode = True
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))
import agents_md  # noqa: E402
import core  # noqa: E402

FIX_ID = "fx-replay"
COMMIT_MSG = "snapshot"
GIT_ID = ["-c", "user.name=replay", "-c", "user.email=replay@example.invalid", "-c", "commit.gpgsign=false"]


# ---------------------------------------------------------------- statistics and verdict

def fisher_one_sided(a_bad: int, a_n: int, b_bad: int, b_n: int) -> float:
    """P(A has at least this many mistakes more than chance allows): one-sided Fisher exact test that A's rate > B's.
    Hypergeometric tail over the 2x2 table, with math.comb."""
    total, bad, n = a_n + b_n, a_bad + b_bad, a_n
    denom = math.comb(total, n)
    p = 0.0
    for k in range(a_bad, min(n, bad) + 1):
        if bad - k <= b_n:
            p += math.comb(bad, k) * math.comb(total - bad, n - k) / denom
    return min(1.0, p)


def verdict(a_bad: int, a_n: int, b_bad: int, b_n: int) -> tuple:
    p = fisher_one_sided(a_bad, a_n, b_bad, b_n)
    if a_bad == 0:
        return "mistake didn't reproduce without the rule (can't test the rule)", p
    if b_bad < a_bad:
        if p < 0.05:
            return "rule changed behavior", p
        best = fisher_one_sided(a_n, a_n, 0, b_n)
        if best >= 0.05:
            return ("not enough runs: even A always failing and B never failing gives p=%.3f; use at least 4 runs per arm"
                    % best), p
        return "fewer mistakes with the rule, but not significant (p=%.3f); run more" % p, p
    return "no difference", p


# ---------------------------------------------------------------- stream-json parsing

def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in content)
    return ""


def parse_stream(lines, signature_regex: str) -> dict:
    """Failed tool calls (tool_result is_error + matching tool_use), tokens, result status, duration."""
    rx = re.compile(signature_regex, re.S)
    uses: dict = {}
    failed: list = []
    result: dict = {}
    assistant_tokens = 0
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
        content = msg.get("content")
        if d.get("type") == "assistant":
            u = msg.get("usage") or {}
            assistant_tokens += sum(int(u.get(k) or 0) for k in
                                    ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use" and b.get("id"):
                    uses[b["id"]] = (b.get("name") or "?", b.get("input") or {})
                elif b.get("type") == "tool_result" and b.get("is_error") is True:
                    name, inp = uses.get(b.get("tool_use_id"), ("?", {}))
                    cmd = inp.get("command") or inp.get("file_path") or inp.get("pattern") or json.dumps(inp)
                    failed.append({"tool": name, "command": core.cut(core.redact(str(cmd)), 300),
                                   "error": core.cut(core.redact(_text(b.get("content"))), 500),
                                   "_raw": "%s\n%s" % (cmd, _text(b.get("content")))})
        if d.get("type") == "result":
            result = d
    u = result.get("usage") or {}
    tokens = sum(int(u.get(k) or 0) for k in
                 ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")) or assistant_tokens
    hits = [f for f in failed if rx.search(f["_raw"])]
    for f in failed:
        f.pop("_raw")
    return {"mistake": bool(hits), "failed_calls": len(failed), "tokens": tokens,
            "result": "success" if result and not result.get("is_error") and result.get("subtype", "success") == "success"
                      else ("error" if result else "no result"),
            "duration_s": round((result.get("duration_ms") or 0) / 1000.0, 1) if result else None,
            "mistake_examples": [{k: v for k, v in f.items()} for f in failed
                                 if rx.search("%s\n%s" % (f["command"], f["error"]))][:3]}


# ---------------------------------------------------------------- building the copies

def _git(args, cwd, check=True):
    return subprocess.run(["git", *GIT_ID, *args], cwd=str(cwd), check=check, capture_output=True, text=True)


def make_copy(scenario: dict, arm: str, work: Path, tag: str) -> Path:
    """A fresh throwaway copy of the repo (never the source), in the arm's state, committed with a neutral message."""
    work.mkdir(parents=True, exist_ok=True)
    dest = Path(tempfile.mkdtemp(prefix="%s-%s-" % (tag, arm), dir=str(work)))
    src = Path(os.path.expanduser(scenario["repo"])).resolve()
    if (src / ".git").exists():
        shutil.rmtree(dest)   # our own empty temp dir under --work; clone needs a missing target
        _git(["clone", "-q", "--local", "--no-hardlinks", str(src), str(dest)], work)
        if scenario.get("ref"):
            _git(["checkout", "-q", str(scenario["ref"])], dest)
        _git(["remote", "remove", "origin"], dest, check=False)   # no path back to the source repo
    else:
        shutil.rmtree(dest)
        shutil.copytree(str(src), str(dest), symlinks=True)
        _git(["init", "-q"], dest)
    if arm == "B":
        old = os.environ.get("AGENT_CHECKUP_DATA")
        os.environ["AGENT_CHECKUP_DATA"] = str(work / "_plugin_data")   # agents_md keeps a state file: not in real data
        try:
            meta = ("signature: %s" % scenario["signature"]) if scenario.get("signature") else ""
            agents_md.add_block(str(dest), FIX_ID, scenario["rule"], meta)
            agents_md.ensure_claude_import(str(dest))
        finally:
            if old is None:
                os.environ.pop("AGENT_CHECKUP_DATA", None)
            else:
                os.environ["AGENT_CHECKUP_DATA"] = old
    _git(["add", "-A"], dest)
    _git(["commit", "-q", "--allow-empty", "-m", COMMIT_MSG], dest)
    return dest


def claude_cmd(binary: str, scenario: dict, permission_mode: str) -> list:
    cmd = [binary, "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", permission_mode]
    if scenario.get("model"):
        cmd += ["--model", str(scenario["model"])]
    if scenario.get("max_turns"):
        cmd += ["--max-turns", str(int(scenario["max_turns"]))]
    tools = scenario.get("allowed_tools")
    if tools:
        cmd += ["--allowedTools", ",".join(tools) if isinstance(tools, list) else str(tools)]
    return cmd + ["--", scenario["task"]]


def run_once(scenario: dict, arm: str, idx: int, work: Path, binary: str, permission_mode: str, timeout: int) -> dict:
    dest = make_copy(scenario, arm, work, "%s-%d" % (scenario["name"], idx))
    t0 = time.time()
    rec = {"scenario": scenario["name"], "arm": arm, "run": idx, "workdir": str(dest)}
    try:
        p = subprocess.run(claude_cmd(binary, scenario, permission_mode), cwd=str(dest), capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
        out, rec["exit_code"] = p.stdout, p.returncode
    except subprocess.TimeoutExpired as e:
        raw = e.stdout or ""
        out = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        rec["exit_code"], rec["timed_out"] = None, True
    except OSError as e:
        out, rec["exit_code"], rec["error"] = "", None, str(e)
    parsed = parse_stream(out.splitlines(), scenario["signature_regex"])
    rec.update(parsed)
    if not rec["duration_s"]:
        rec["duration_s"] = round(time.time() - t0, 1)
    return rec


# ---------------------------------------------------------------- scenario, plan, summary

def load_scenario(path: str) -> dict:
    s = json.loads(Path(path).read_text())
    for k in ("name", "repo", "task", "rule", "signature_regex"):
        if not s.get(k):
            raise ValueError("scenario is missing %r" % k)
    if str(s["task"]).startswith("REVIEW"):
        raise ValueError("the task still carries the REVIEW marker: read and edit the scenario first")
    re.compile(s["signature_regex"])
    s["name"] = re.sub(r"[^A-Za-z0-9_.-]", "-", str(s["name"]))
    return s


def order(runs: int) -> list:
    return [(arm, i) for i in range(1, runs + 1) for arm in ("A", "B")]


def summarize(records: list) -> dict:
    arms = {}
    for arm in ("A", "B"):
        rs = [r for r in records if r["arm"] == arm]
        n = len(rs)
        arms[arm] = {"n": n, "mistakes": sum(1 for r in rs if r["mistake"]),
                     "mean_failed_calls": round(sum(r["failed_calls"] for r in rs) / n, 2) if n else None,
                     "mean_tokens": round(sum(r["tokens"] for r in rs) / n) if n else None,
                     "successes": sum(1 for r in rs if r["result"] == "success")}
    a, b = arms["A"], arms["B"]
    v, p = verdict(a["mistakes"], a["n"], b["mistakes"], b["n"])
    return {"A": a, "B": b, "p_value": round(p, 4), "verdict": v}


def print_summary(s: dict) -> None:
    a, b = s["A"], s["B"]
    print("A (no rule): mistake in %d/%d runs, mean failed calls %s, mean tokens %s, success %d/%d"
          % (a["mistakes"], a["n"], a["mean_failed_calls"], a["mean_tokens"], a["successes"], a["n"]))
    print("B (rule):    mistake in %d/%d runs, mean failed calls %s, mean tokens %s, success %d/%d"
          % (b["mistakes"], b["n"], b["mean_failed_calls"], b["mean_tokens"], b["successes"], b["n"]))
    print("one-sided Fisher exact p = %.4f" % s["p_value"])
    print("Verdict: %s" % s["verdict"])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("scenario")
    ap.add_argument("--work", default=None, help="folder for the throwaway copies (default: a new temp folder)")
    ap.add_argument("--runs", type=int, default=None)
    ap.add_argument("--claude-bin", default="claude")
    ap.add_argument("--permission-mode", default="acceptEdits")
    ap.add_argument("--timeout", type=int, default=900, help="seconds per run")
    ap.add_argument("--out", default=None, help="results JSONL (default: <work>/results.jsonl)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--cleanup", action="store_true", help="delete the copies (only folders this run made under --work)")
    a = ap.parse_args(argv)
    try:
        sc = load_scenario(a.scenario)
    except (OSError, ValueError) as e:
        print("scenario error: %s" % e, file=sys.stderr)
        return 2
    runs = a.runs or int(sc.get("runs") or 3)
    work = Path(a.work).expanduser() if a.work else Path(tempfile.mkdtemp(prefix="replay-work-"))
    work = Path(os.path.realpath(work))
    plan = order(runs)
    print("scenario %s: %d runs per arm, %d claude runs, order %s" % (sc["name"], runs, len(plan),
                                                                     " ".join("%s%d" % x for x in plan)))
    print("work folder: %s" % work)
    print("command: %s" % " ".join(claude_cmd(a.claude_bin, sc, a.permission_mode)[:-1] + ["<task>"]))
    if runs < 4:
        print("note: with %d runs per arm the best possible p is %.3f; 4 or more are needed for p<0.05"
              % (runs, fisher_one_sided(runs, runs, 0, runs)))
    if a.dry_run:
        print("dry run: nothing executed")
        return 0
    out = Path(a.out) if a.out else work / "results.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    records = []
    with open(out, "w") as fh:
        for arm, i in plan:
            rec = run_once(sc, arm, i, work, a.claude_bin, a.permission_mode, a.timeout)
            records.append(rec)
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            print("  %s%d: mistake=%s failed_calls=%d tokens=%d result=%s" % (
                arm, i, "yes" if rec["mistake"] else "no", rec["failed_calls"], rec["tokens"], rec["result"]))
    s = summarize(records)
    print_summary(s)
    print("results: %s" % out)
    if a.cleanup:
        for r in records:
            d = os.path.realpath(r["workdir"])
            if d.startswith(str(work) + os.sep) and os.path.isdir(d):
                shutil.rmtree(d)
    else:
        print("copies left in %s" % work)
    return 0


if __name__ == "__main__":
    sys.exit(main())
