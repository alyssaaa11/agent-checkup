#!/usr/bin/env python3
"""Agent Checkup fixes: propose, test-check, apply, hold, remove, undo-all. Prints JSON; errors are {"error": "..."}
with exit 1.

A fix is a CHECK when the mistake shows in the call itself (a hook stops that call once and shows a hint; no context
used), else a RULE in AGENTS.md (read on every turn, so at most RULE_CAP per project). The pattern, hint and rule text
come from the user's own Claude session (drafted, then approved by the user). No model is called here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
sys.dont_write_bytecode = True   # never write .pyc files into the plugin folder

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402
import agents_md  # noqa: E402
import checks  # noqa: E402

RULE_CAP = 12   # rules are read on every turn; checks cost nothing until they fire, so only rules are capped


class FixError(Exception):
    pass


def fix_id_for(project: str, signature: str) -> str:
    return "fx-" + hashlib.sha256((project + signature).encode()).hexdigest()[:8]


def _import(name: str):
    try:
        return __import__(name)
    except ImportError:
        return None


def _project(arg) -> str:
    return core.project_of(arg if arg else os.getcwd())


def _gather(project: str, use_history: bool):
    """(facts, sessions, history_state). Live hook facts, plus past transcripts when asked and available."""
    facts = [f for f in core.load_facts(project=project)]
    ids = {f.get("session") for f in facts if f.get("session")}
    state = "not requested"
    if use_history:
        hist = _import("history")
        if hist is None or not hasattr(hist, "load"):
            state = "unavailable"
        else:
            try:
                hfacts, hsessions = hist.load(project)
            except Exception as exc:  # a broken history must not stop live facts
                hfacts, hsessions, state = [], 0, "unavailable"
                sys.stderr.write("history failed: %s\n" % exc)
            else:
                state = "included"
                seen = {f.get("tool_use_id") for f in facts if f.get("tool_use_id")}
                for f in hfacts:
                    if f.get("project") not in (None, project):
                        continue
                    tid = f.get("tool_use_id")
                    if tid and tid in seen:
                        continue
                    facts.append(f)
                ids |= {f.get("session") for f in facts if f.get("session")}
                if hasattr(hist, "session_ids"):
                    ids |= set(hist.session_ids(project))
                return facts, max(len(ids), int(hsessions or 0)), state
    return facts, len(ids), state


def propose(project: str, use_history: bool = False) -> dict:
    facts, sessions, hist_state = _gather(project, use_history)
    rules = {b["id"]: b for b in agents_md.list_blocks(project)}
    active = dict(rules, **{c["fix_id"]: c for c in checks.for_project(project)})
    items = []
    pred = _import("predict")
    held = set()
    if pred is not None and hasattr(pred, "check"):
        try:
            held = {r.get("fix_id") for r in pred.check(project) if r.get("kind") == "control"}
        except Exception:
            held = set()
    for p in core.find_patterns(facts):
        fid = fix_id_for(project, p["signature"])
        if fid in active:
            continue
        k, n = p["sessions"], sessions          # fallback: mistake sessions per 100 sessions
        if pred is not None and hasattr(pred, "before_stats"):
            try:
                b = pred.before_stats(project, [p["signature"]])
                if b["chances"]:
                    k, n = b["mistakes"], b["chances"]
            except Exception:
                pass
        rate = core.per100(k, n)
        items.append({"id": p["id"], "fix_id": fid, "signature": p["signature"], "tool": checks.tool_of(p["signature"]),
                      "count": p["count"],
                      "sessions": p["sessions"], "examples": p["examples"], "before_count": k,
                      "before_sessions": n, "before_rate": rate, "expected_rate": round(rate * 0.2, 2),
                      "held_for_comparison": fid in held})
    return {"project": project, "history": hist_state, "failures": len(core.real_failures(facts)),
            "sessions": sessions, "proposals": items, "active_fixes": sorted(active),
            "active_rules": sorted(rules), "active_checks": sorted(c["fix_id"] for c in checks.for_project(project)),
            "rule_cap": RULE_CAP, "rules_left": max(0, RULE_CAP - len(rules)),
            "held_for_comparison": sorted(held)}


def _past_uses(project: str, tool: str, use_history: bool, signature: str = "") -> list:
    if not use_history:
        return []
    hist = _import("history")
    if hist is None or not hasattr(hist, "uses_of"):
        return []
    try:
        return hist.uses_of(project, tool, error=(signature.split("|", 2) + ["", ""])[2])
    except Exception as exc:
        sys.stderr.write("history failed: %s\n" % exc)
        return []


def test_check(project: str, signature: str, pattern: str, use_history: bool = False) -> dict:
    """How a check pattern would have done on this project's past: mistakes caught, working calls it would stop."""
    facts, _, hist_state = _gather(project, use_history)
    out = checks.evaluate(pattern, signature, core.real_failures(facts),
                          _past_uses(project, checks.tool_of(signature), use_history, signature))
    out["history"] = hist_state
    return out


def _before(project: str, signature: str, facts: list, sessions: int):
    count = core.sig_counts(facts).get(signature, 0)
    if not count:
        raise FixError("no recorded failure has this signature, so there is nothing to promise a drop on")
    pred = _import("predict")
    k, n = count, sessions
    if pred is not None and hasattr(pred, "before_stats"):
        try:
            b = pred.before_stats(project, [signature])
            if b["chances"]:
                k, n = b["mistakes"], b["chances"]
        except Exception:
            pass
    return count, k, n, pred


def apply_check(project: str, signature: str, pattern: str, hint: str, expected=None, days: int = 7, title=None,
                use_history: bool = False) -> dict:
    """Adds a check (nothing is written to AGENTS.md or CLAUDE.md) and saves its promise."""
    if not (hint or "").strip():
        raise FixError("the hint is empty")
    try:
        test = test_check(project, signature, pattern, use_history)
    except ValueError as exc:
        raise FixError(str(exc))
    if not test["ok"]:
        raise FixError("this check would not be reliable: %s. Use a rule instead, or a better pattern." % test["why_not"])
    facts, sessions, _ = _gather(project, use_history)
    count, k, n, pred = _before(project, signature, facts, sessions)
    before_rate = core.per100(k, n)
    expected = round(before_rate * 0.2, 2) if expected is None else round(float(expected), 2)
    fid = fix_id_for(project, signature)
    if fid in {b["id"] for b in agents_md.list_blocks(project)}:
        raise FixError("this mistake already has a rule (%s); remove it first to replace it with a check" % fid)
    rec = checks.add(project, fid, signature, pattern, hint)
    out = {"fix_id": fid, "kind": "check", "check": rec, "test": test, "before_count": k, "before_sessions": n,
           "before_rate": before_rate, "expected_rate": expected, "days": days, "prediction": None,
           "checks_file": str(checks._path())}
    if pred is None or not hasattr(pred, "save"):
        out["note"] = "The check is on, but predict.py is missing, so no promise was saved."
        return out
    try:
        out["prediction"] = pred.save(project, fid, core.redact(title or _title(signature)), [signature],
                                      core.redact("check /%s/: %s" % (pattern, hint.strip())), count, sessions,
                                      expected, days=days, kind="check")
    except Exception as exc:
        out["note"] = "The check is on, but saving the promise failed: %s" % exc
    return out


def _title(signature: str) -> str:
    tool, head, err = (signature.split("|", 2) + ["", ""])[:3]
    return core.cut("%s: %s" % (head or tool, err), 80)


def apply(project: str, signature: str, rule: str, expected=None, days: int = 7, title=None,
          use_history: bool = False) -> dict:
    if not (rule or "").strip():
        raise FixError("the rule is empty")
    fid0 = fix_id_for(project, signature)
    if fid0 in {c["fix_id"] for c in checks.for_project(project)}:
        raise FixError("this mistake already has a check (%s); remove it first to replace it with a rule" % fid0)
    blocks = [b["id"] for b in agents_md.list_blocks(project)]
    if fid0 not in blocks and len(blocks) >= RULE_CAP:
        raise FixError("this project already has %d Agent Checkup rules, the most it keeps (every rule is read on every "
                       "turn). Remove the one that worked least first: %s" % (RULE_CAP, ", ".join(blocks)))
    facts, sessions, _ = _gather(project, use_history)
    count = core.sig_counts(facts).get(signature, 0)
    if not count:
        raise FixError("no recorded failure has this signature, so there is nothing to promise a drop on")
    pred = _import("predict")
    k, n = count, sessions
    if pred is not None and hasattr(pred, "before_stats"):
        try:
            b = pred.before_stats(project, [signature])
            if b["chances"]:
                k, n = b["mistakes"], b["chances"]
        except Exception:
            pass
    before_rate = core.per100(k, n)
    expected = round(before_rate * 0.2, 2) if expected is None else round(float(expected), 2)
    fid = fix_id_for(project, signature)
    meta = "signature: %s | promise: %s -> %s per 100 sessions that ran this, in %d days" % (
        signature, before_rate, expected, days)
    path = agents_md.add_block(project, fid, rule, meta)
    line_added = agents_md.ensure_claude_import(project)
    out = {"fix_id": fid, "agents_md": path, "claude_md": agents_md.claude_path(project),
           "claude_line_added": line_added, "before_count": k, "before_sessions": n,
           "before_rate": before_rate, "expected_rate": expected, "days": days, "prediction": None}
    if pred is None or not hasattr(pred, "save"):
        out["note"] = "The rule is written, but predict.py is missing, so no promise was saved."
        return out
    try:
        out["prediction"] = pred.save(project, fid, core.redact(title or _title(signature)), [signature], core.redact(rule.strip()),
                                      count, sessions, expected, days=days)
    except Exception as exc:
        out["note"] = "The rule is written, but saving the promise failed: %s" % exc
    return out


def hold(project: str, signature: str, title=None, days: int = 7, use_history: bool = False) -> dict:
    """Leaves one repeated mistake unfixed on purpose, so a later checkup can tell a rule's effect from mistakes
    that stop by themselves. Writes nothing to AGENTS.md."""
    facts, _, _ = _gather(project, use_history)
    if not core.sig_counts(facts).get(signature):
        raise FixError("no recorded failure has this signature")
    pred = _import("predict")
    if pred is None or not hasattr(pred, "hold"):
        raise FixError("predict.py is missing, so a comparison can't be kept")
    fid = fix_id_for(project, signature)
    if fid in {b["id"] for b in agents_md.list_blocks(project)} | {c["fix_id"] for c in checks.for_project(project)}:
        raise FixError("this mistake already has a fix; remove it first to keep it as a comparison")
    rec = pred.hold(project, fid, core.redact(title or _title(signature)), [signature], days=days)
    return {"held": fid, "prediction": rec}


def _mark_removed(fid: str):
    pred = _import("predict")
    if pred is None or not hasattr(pred, "mark_removed"):
        return None
    try:
        return pred.mark_removed(fid)
    except Exception:
        return None


def remove(project: str, fid: str) -> dict:
    if checks.remove(project, fid):
        return {"removed": fid, "kind": "check", "prediction": _mark_removed(fid)}
    if not agents_md.remove_block(project, fid):
        raise FixError("no fix %s in %s or in this project's checks" % (fid, agents_md.agents_path(project)))
    return {"removed": fid, "kind": "rule", "agents_md": agents_md.agents_path(project), "prediction": _mark_removed(fid)}


def undo_all(project: str) -> dict:
    res = agents_md.undo_all(project)
    res["removed_checks"] = checks.remove_all(project)
    res["predictions"] = [_mark_removed(f) for f in res["removed"] + res["removed_checks"]]
    return res


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise FixError(message)


def build_parser():
    ap = _Parser(prog="fix.py")
    sub = ap.add_subparsers(dest="cmd")
    sub.required = True

    def common(p):
        p.add_argument("--project")
        p.add_argument("--json", action="store_true")
        return p

    p = common(sub.add_parser("propose"))
    p.add_argument("--history", action="store_true")
    p = common(sub.add_parser("test-check"))
    p.add_argument("--signature", required=True)
    p.add_argument("--pattern", required=True)
    p.add_argument("--history", action="store_true")
    p = common(sub.add_parser("apply"))
    p.add_argument("--signature", required=True)
    p.add_argument("--kind", choices=("rule", "check"), default="rule")
    p.add_argument("--rule")
    p.add_argument("--pattern")
    p.add_argument("--hint")
    p.add_argument("--expected", type=float)
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--title")
    p.add_argument("--history", action="store_true")
    p = common(sub.add_parser("hold"))
    p.add_argument("--signature", required=True)
    p.add_argument("--title")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--history", action="store_true")
    p = common(sub.add_parser("remove"))
    p.add_argument("fix_id")
    common(sub.add_parser("undo-all"))
    return ap


def run(argv) -> dict:
    a = build_parser().parse_args(argv)
    project = _project(a.project)
    if a.cmd == "propose":
        return propose(project, a.history)
    if a.cmd == "test-check":
        try:
            return test_check(project, a.signature, a.pattern, a.history)
        except ValueError as exc:
            raise FixError(str(exc))
    if a.cmd == "apply" and a.kind == "check":
        if not a.pattern:
            raise FixError("a check needs --pattern and --hint")
        return apply_check(project, a.signature, a.pattern, a.hint or "", a.expected, a.days, a.title, a.history)
    if a.cmd == "apply":
        if a.rule is None:
            raise FixError("a rule needs --rule")
        return apply(project, a.signature, a.rule, a.expected, a.days, a.title, a.history)
    if a.cmd == "hold":
        return hold(project, a.signature, a.title, a.days, a.history)
    if a.cmd == "remove":
        return remove(project, a.fix_id)
    return undo_all(project)


def main(argv=None) -> int:
    try:
        out = run(core.take_data_arg(sys.argv[1:] if argv is None else argv))
    except (FixError, ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
