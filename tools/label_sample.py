#!/usr/bin/env python3
"""Draws a blind-labelling sample of the "repeated mistakes" Agent Checkup flags, and scores the labels.

  label_sample.py [--root DIR] [--n 80] [--seed 1] [--out DIR]   write labels.csv + labels.md
  label_sample.py score FILE.csv                                  share labelled real (unsure excluded)

Read only on transcripts. Everything written passes through core.redact. Labels are left empty on purpose.
"""
from __future__ import annotations

import argparse
import csv
import inspect
import os
import random
import sys
sys.dont_write_bytecode = True
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))
import core  # noqa: E402
import history  # noqa: E402

COLUMNS = ["id", "project", "signature", "count", "sessions", "example1_command", "example1_error",
           "example2_command", "example2_error", "label", "note"]
LABELS = ("real", "noise", "unsure")


def first_line(text: str, n: int = 200) -> str:
    """The line that names the error (not a bare "Exit code 1"), so a labeller can judge it."""
    line = core.error_line(text or "")
    return core.cut(core.redact(line), n) if line else ""


def one_line(text: str, n: int = 240) -> str:
    return core.cut(core.redact(" ".join((text or "").split())), n)


def _find(facts: list) -> list:
    """core.find_patterns with min_sessions=2 when that keyword exists (so 2-session patterns are sampled), else as is."""
    if "min_sessions" in inspect.signature(core.find_patterns).parameters:
        return core.find_patterns(facts, min_sessions=2)
    return core.find_patterns(facts)


def all_patterns(facts: list) -> list:
    """Patterns per project (find_patterns is per project), tagged with the project's folder name."""
    by_project: dict = {}
    for f in facts:
        by_project.setdefault(f.get("project") or "?", []).append(f)
    out = []
    for project in sorted(by_project):
        for p in _find(by_project[project]):
            p = dict(p)
            p["project_path"] = project
            out.append(p)
    return out


def stratified(patterns: list, n: int, seed: int) -> list:
    """Round-robin over projects (random order inside each), so one busy project cannot fill the sample."""
    rng = random.Random(seed)
    pools: dict = {}
    for p in patterns:
        pools.setdefault(p["project_path"], []).append(p)
    keys = sorted(pools)
    for k in keys:
        rng.shuffle(pools[k])
    rng.shuffle(keys)
    picked: list = []
    while len(picked) < n and any(pools.values()):
        for k in keys:
            if pools[k] and len(picked) < n:
                picked.append(pools[k].pop())
    rng.shuffle(picked)
    return picked


def row_for(i: int, p: dict) -> dict:
    ex = (p.get("examples") or [])[-2:]
    ex = ex + [{}] * (2 - len(ex))
    return {
        "id": "L%d" % i,
        "project": os.path.basename(p["project_path"].rstrip("/")) or "?",
        "signature": one_line(p["signature"], 200),
        "count": p["count"], "sessions": p["sessions"],
        "example1_command": one_line(ex[0].get("command", "")), "example1_error": first_line(ex[0].get("error", "")),
        "example2_command": one_line(ex[1].get("command", "")), "example2_error": first_line(ex[1].get("error", "")),
        "label": "", "note": "",
    }


def write_sheets(rows: list, out: Path) -> tuple:
    out.mkdir(parents=True, exist_ok=True)
    csv_path, md_path = out / "labels.csv", out / "labels.md"
    with open(csv_path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)
    lines = ["# Label sheet", "",
             "For each pattern write `real` (an agent mistake worth fixing), `noise` (tests failing on purpose, exploring, "
             "timeouts, normal flow) or `unsure` in the `label` column of labels.csv. Label blind: ignore the counts.", ""]
    for r in rows:
        lines += ["## %s  (project: %s)" % (r["id"], r["project"]), "",
                  "- signature: `%s`" % r["signature"].replace("`", "'"),
                  "- seen %s times in %s sessions" % (r["count"], r["sessions"])]
        for k in (1, 2):
            if r["example%d_command" % k] or r["example%d_error" % k]:
                lines += ["- example %d: `%s`" % (k, r["example%d_command" % k].replace("`", "'")),
                          "  - error: %s" % r["example%d_error" % k]]
        lines += ["- label: ____   note: ____", ""]
    md_path.write_text("\n".join(lines) + "\n")
    return csv_path, md_path


def build(root: Path, n: int, seed: int, out: Path) -> dict:
    facts, sessions = history.scan(root)
    patterns = all_patterns(facts)
    picked = stratified(patterns, n, seed)
    rows = [row_for(i, p) for i, p in enumerate(picked, 1)]
    csv_path, md_path = write_sheets(rows, out)
    return {"failures": len(facts), "sessions": len(sessions), "patterns": len(patterns), "sampled": len(rows),
            "projects_in_sample": len({r["project"] for r in rows}), "csv": str(csv_path), "md": str(md_path)}


def score_rows(rows: list) -> dict:
    def tally(rs):
        real = sum(1 for r in rs if (r.get("label") or "").strip().lower() == "real")
        noise = sum(1 for r in rs if (r.get("label") or "").strip().lower() == "noise")
        unsure = sum(1 for r in rs if (r.get("label") or "").strip().lower() == "unsure")
        d = real + noise
        return {"real": real, "noise": noise, "unsure": unsure, "unlabelled": len(rs) - real - noise - unsure,
                "share_real": (real / d) if d else None}
    def sessions(r):
        try:
            return int(r.get("sessions") or 0)
        except ValueError:
            return 0
    return {"all": tally(rows), "sessions>=3": tally([r for r in rows if sessions(r) >= 3]),
            "sessions==2": tally([r for r in rows if sessions(r) == 2])}


def fmt(name: str, t: dict) -> str:
    share = "n/a" if t["share_real"] is None else "%.0f%%" % (100 * t["share_real"])
    return "%-12s real %d, noise %d, unsure %d (left out), unlabelled %d -> %s real" % (
        name, t["real"], t["noise"], t["unsure"], t["unlabelled"], share)


def score(path: str) -> int:
    with open(path, newline="") as fh:
        rows = list(csv.DictReader(fh))
    s = score_rows(rows)
    for k in ("all", "sessions>=3", "sessions==2"):
        print(fmt(k, s[k]))
    a = s["all"]
    if a["share_real"] is not None:
        print("Target is 80%% real: %s." % ("met" if a["share_real"] >= 0.8 else "not met"))
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "score":
        if len(argv) != 2:
            print("usage: label_sample.py score FILE.csv", file=sys.stderr)
            return 2
        return score(argv[1])
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=str(history.default_root()))
    ap.add_argument("--n", type=int, default=80)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", default="./validation/labels")
    a = ap.parse_args(argv)
    info = build(Path(a.root).expanduser(), a.n, a.seed, Path(a.out))
    print("%(failures)d failures in %(sessions)d sessions; %(patterns)d flagged patterns; sampled %(sampled)d "
          "from %(projects_in_sample)d projects" % info)
    print("wrote %(csv)s and %(md)s" % info)
    return 0


if __name__ == "__main__":
    sys.exit(main())
