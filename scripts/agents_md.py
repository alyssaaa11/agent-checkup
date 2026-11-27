"""Writes Agent Checkup fixes into a project's AGENTS.md, one marked block per fix.

Only the lines between our own markers are ever changed. Every other byte of the file stays exactly as it was,
including a missing final newline and CRLF line endings. Standard library only; no network.
"""
from __future__ import annotations

import os
import re
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402

HEADING = "# Agent instructions"
IMPORT_LINE = "@AGENTS.md"
IMPORT_FORMS = (b"@AGENTS.md", b"@./AGENTS.md")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
START_RE = re.compile(rb"^<!-- agent-checkup:fix ([A-Za-z0-9][A-Za-z0-9_-]{0,63}) -->$")
STATE_FILE = "claude_md_added.json"


def _start(fix_id: str) -> bytes:
    return ("<!-- agent-checkup:fix %s -->" % fix_id).encode()


def _end(fix_id: str) -> bytes:
    return ("<!-- /agent-checkup:fix %s -->" % fix_id).encode()


def agents_path(project: str) -> str:
    return os.path.join(os.path.expanduser(project), "AGENTS.md")


def claude_path(project: str) -> str:
    return os.path.join(os.path.expanduser(project), "CLAUDE.md")


# ---------------------------------------------------------------- bytes helpers

def _read(path: str):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except FileNotFoundError:
        return None


def _write(path: str, data: bytes) -> None:
    """Atomic: temp file in the same folder, then rename."""
    tmp = path + ".agent-checkup.tmp"
    with open(tmp, "wb") as fh:
        fh.write(data)
    if os.path.exists(path):
        shutil.copymode(path, tmp)
    os.replace(tmp, path)


def _eol_of(data: bytes) -> bytes:
    return b"\r\n" if b"\r\n" in data else b"\n"


def _split(data: bytes):
    return data.splitlines(keepends=True)


def _has_eol(line: bytes) -> bool:
    return line.endswith(b"\n") or line.endswith(b"\r")


def _find_block(lines, fix_id: str):
    s, e = _start(fix_id), _end(fix_id)
    for i, ln in enumerate(lines):
        if ln.strip() == s:
            for j in range(i + 1, len(lines)):
                if lines[j].strip() == e:
                    return i, j
            return None
    return None


def _cut_lines(lines, i: int, j: int, blank_before: bool):
    """Drops lines[i..j]. When blank_before, also the one blank separator line our append put before it.
    If the block was the unterminated last line, the newline our append added to the line before it goes too."""
    unterminated = not _has_eol(lines[j])
    lo = i
    if blank_before and i > 0 and lines[i - 1].strip() == b"":
        lo = i - 1
    out = lines[:lo] + lines[j + 1:]
    if unterminated and out and j == len(lines) - 1:
        last = out[-1]
        if last.endswith(b"\r\n"):
            out[-1] = last[:-2]
        elif _has_eol(last):
            out[-1] = last[:-1]
    return out


def _append(data: bytes, new_lines, blank_before: bool) -> bytes:
    """Appends lines. A last line without newline gets one only when we add something after it; the new text then
    ends without a newline too, so removing it restores the original bytes."""
    eol = _eol_of(data)
    unterminated = bool(data) and not data.endswith((b"\n", b"\r"))
    out = data
    if unterminated:
        out += eol
    if blank_before and data:
        out += eol
    out += eol.join(new_lines)
    if not unterminated:
        out += eol
    return out


# ---------------------------------------------------------------- state (what the plugin created)

def _state() -> dict:
    return core.read_json(core.data_dir() / STATE_FILE, {})


def _save_state(st: dict) -> None:
    core.write_json(core.data_dir() / STATE_FILE, st)


def _mark(project: str, **kw) -> None:
    st = _state()
    rec = st.setdefault(project, {})
    rec.update(kw)
    _save_state(st)


# ---------------------------------------------------------------- blocks

def _clean_comment(meta: str) -> str:
    meta = " ".join((meta or "").split()).replace("-->", "->").replace("<!--", "<-")
    return "<!-- %s -->" % meta if meta else ""


def add_block(project: str, fix_id: str, rule: str, meta_comment: str = "") -> str:
    """Adds the fix block to AGENTS.md (replaces the block with the same id in place). Returns the file path."""
    if not ID_RE.match(fix_id or ""):
        raise ValueError("bad fix id: %r" % fix_id)
    rule = (rule or "").strip()
    if not rule:
        raise ValueError("the rule is empty")
    if "agent-checkup:fix" in rule:
        raise ValueError("the rule must not contain the plugin's markers")
    path = agents_path(project)
    data = _read(path)
    created = data is None
    if created:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = (HEADING + "\n\n").encode()
    eol = _eol_of(data)
    body = [ln.encode() for ln in re.split(r"\r\n|\r|\n", core.redact(rule))]
    meta = _clean_comment(core.redact(meta_comment))
    block = [_start(fix_id)] + body + ([meta.encode()] if meta else []) + [_end(fix_id)]
    lines = _split(data)
    found = _find_block(lines, fix_id)
    if found:
        i, j = found
        text = eol.join(block) + (eol if _has_eol(lines[j]) else b"")
        new = b"".join(lines[:i]) + text + b"".join(lines[j + 1:])
    elif created:
        new = data + eol.join(block) + eol
    else:
        new = _append(data, block, blank_before=True)
    _write(path, new)
    if created:
        _mark(project, agents_created=True)
    return path


def remove_block(project: str, fix_id: str) -> bool:
    """Takes out the block with this id (every copy). Returns True if one was found."""
    path = agents_path(project)
    data = _read(path)
    if data is None:
        return False
    lines = _split(data)
    removed = False
    while True:
        found = _find_block(lines, fix_id)
        if not found:
            break
        lines = _cut_lines(lines, found[0], found[1], blank_before=True)
        removed = True
    if removed:
        _write(path, b"".join(lines))
    return removed


def list_blocks(project: str) -> list:
    """[{id, rule, meta}] for every plugin block in AGENTS.md, in file order."""
    data = _read(agents_path(project))
    out = []
    if data is None:
        return out
    lines = [ln.strip() for ln in _split(data)]
    for i, ln in enumerate(lines):
        m = START_RE.match(ln)
        if not m:
            continue
        fid = m.group(1).decode()
        for j in range(i + 1, len(lines)):
            if lines[j] == _end(fid):
                inner = [x.decode("utf-8", "replace") for x in lines[i + 1:j]]
                meta = [x for x in inner if x.startswith("<!--")]
                rule = [x for x in inner if not x.startswith("<!--")]
                out.append({"id": fid, "rule": "\n".join(rule).strip(),
                            "meta": meta[-1] if meta else ""})
                break
    return out


# ---------------------------------------------------------------- CLAUDE.md import line

def _import_lines(lines):
    return [k for k, ln in enumerate(lines) if ln.strip() in IMPORT_FORMS]


def ensure_claude_import(project: str) -> bool:
    """Makes sure CLAUDE.md has the line @AGENTS.md. True only when this call added it."""
    path = claude_path(project)
    data = _read(path)
    if data is not None and _import_lines(_split(data)):
        return False
    if data is None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _write(path, (IMPORT_LINE + "\n").encode())
        _mark(project, claude_line=True, claude_created=True)
        return True
    _write(path, _append(data, [IMPORT_LINE.encode()], blank_before=False) if data else (IMPORT_LINE + "\n").encode())
    _mark(project, claude_line=True, claude_created=False)
    return True


def _remove_import(project: str) -> bool:
    path = claude_path(project)
    data = _read(path)
    if data is None:
        return False
    lines = _split(data)
    idx = _import_lines(lines)
    if len(idx) != 1:
        # None left, or the user has added their own @AGENTS.md line too: theirs stays, so the import stays.
        return False
    k = idx[0]
    lines = _cut_lines(lines, k, k, blank_before=False)
    rest = b"".join(lines)
    if _state().get(project, {}).get("claude_created") and not rest.strip():
        os.remove(path)
    else:
        _write(path, rest)
    return True


# ---------------------------------------------------------------- undo everything

def undo_all(project: str) -> dict:
    """Removes every plugin block, and the @AGENTS.md line only if the plugin added it. Nothing else is touched."""
    ids = [b["id"] for b in list_blocks(project)]
    for fid in ids:
        remove_block(project, fid)
    st = _state()
    rec = st.get(project, {})
    line_removed = False
    if rec.get("claude_line"):
        line_removed = _remove_import(project)
    path = agents_path(project)
    data = _read(path)
    file_removed = False
    if rec.get("agents_created") and data is not None and data.strip() == HEADING.encode():
        os.remove(path)
        file_removed = True
    if project in st:
        del st[project]
        _save_state(st)
    return {"removed": ids, "claude_line_removed": line_removed, "agents_md_deleted": file_removed}
