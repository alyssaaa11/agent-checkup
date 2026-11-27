#!/usr/bin/env python3
"""Turns the top flagged patterns from past transcripts into DRAFT replay scenarios for a human to review.

  make_scenarios.py [--root DIR] [--top 5] [--out DIR]

For each pattern: the project folder, and the first user prompt of the session where the mistake last happened (read
from the transcript, redacted). Drafts carry a "REVIEW before running" marker in the task, which replay.py refuses until
a human edits it. The rule and signature_regex are starting guesses to be rewritten. Read only; no model is called.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
sys.dont_write_bytecode = True
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))
sys.path.insert(0, HERE)
import core  # noqa: E402
import history  # noqa: E402
import label_sample  # noqa: E402

MARK = "REVIEW before running: "


def _prompt_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def first_prompts(root: Path, wanted: set) -> dict:
    """session id -> first real user prompt, for the wanted sessions only."""
    found: dict = {}
    for path in sorted(Path(root).rglob("*.jsonl")):
        try:
            fh = open(path, "r", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                if '"user"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                sid = d.get("sessionId") if isinstance(d, dict) else None
                if sid not in wanted or sid in found or d.get("type") != "user" or d.get("isMeta"):
                    continue
                msg = d.get("message") or {}
                if isinstance(msg.get("content"), list) and any(b.get("type") == "tool_result" for b in msg["content"]
                                                                 if isinstance(b, dict)):
                    continue
                text = _prompt_text(msg.get("content")).strip()
                if text and not text.startswith("<"):
                    found[sid] = text
        if wanted <= set(found):
            break
    return found


def regex_guess(signature: str) -> str:
    """tool|head|normalized error: a loose first regex from the error words; the reviewer should tighten it."""
    err = signature.split("|", 2)[-1]
    words = [w for w in re.findall(r"[a-z]{3,}", err) if w not in ("the", "and", "for")][:4]
    return ".*".join(re.escape(w) for w in words) or re.escape(err)


def build(root: Path, top: int, out: Path) -> list:
    facts, _ = history.scan(root)
    pats = label_sample.all_patterns(facts)
    pats.sort(key=lambda p: (-p["sessions"], -p["count"]))
    pats = pats[:top]
    by_sig: dict = {}
    for f in facts:
        by_sig.setdefault((f.get("project"), core.signature(f)), []).append(f)
    chosen = []
    for p in pats:
        fs = sorted(by_sig.get((p["project_path"], p["signature"]), []), key=lambda f: f.get("ts") or "")
        chosen.append((p, fs[-1].get("session") if fs else None))
    prompts = first_prompts(root, {s for _, s in chosen if s})
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for i, (p, sid) in enumerate(chosen, 1):
        task = core.redact(prompts.get(sid, "(no prompt found: write one)"))
        sc = {"name": "draft-%d-%s" % (i, re.sub(r"[^a-z0-9]+", "-", os.path.basename(p["project_path"]).lower()).strip("-")),
              "repo": p["project_path"], "ref": None,
              "task": MARK + core.cut(task, 2000),
              "rule": "REVIEW: write a short rule that would prevent this mistake. Pattern: " + core.redact(p["signature"]),
              "signature": core.redact(p["signature"]),
              "signature_regex": regex_guess(p["signature"]), "runs": 4, "model": None, "max_turns": 20,
              "allowed_tools": ["Bash", "Read", "Edit", "Write", "Grep", "Glob"],
              "_seen": {"count": p["count"], "sessions": p["sessions"]}}
        path = out / (sc["name"] + ".json")
        path.write_text(json.dumps(sc, indent=2, ensure_ascii=False) + "\n")
        written.append(str(path))
    return written


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=str(history.default_root()))
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--out", default="./validation/scenarios")
    a = ap.parse_args(argv)
    files = build(Path(a.root).expanduser(), a.top, Path(a.out))
    for f in files:
        print(f)
    print("%d draft scenarios. Review each one (task, rule, regex, repo state) before running replay.py." % len(files))
    return 0


if __name__ == "__main__":
    sys.exit(main())
