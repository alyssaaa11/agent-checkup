"""No network: static scan of scripts/ plus a run of every CLI with sockets made to fail.
Run: /usr/bin/python3 -m unittest discover -s tests"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
tempfile.tempdir = os.path.realpath(tempfile.gettempdir())   # macOS /var -> /private/var: projects are real paths
os.environ.setdefault("AGENT_CHECKUP_PROJECTS", tempfile.mkdtemp(prefix="no-transcripts-"))   # never read real ~/.claude
os.environ["AGENT_CHECKUP_NO_CACHE"] = "1"
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
FORBIDDEN = {"socket", "ssl", "urllib", "urllib2", "urllib3", "http", "requests", "httpx", "aiohttp", "ftplib",
             "smtplib", "telnetlib", "poplib", "imaplib", "xmlrpc", "websocket", "websockets"}
NET_TOOLS = ["curl", "wget", "nc", "ncat", "netcat", "ssh", "scp", "ftp", "telnet"]
NET_CMD = re.compile(r"^\s*(" + "|".join(NET_TOOLS) + r")(\s|$)")

GUARD = '''\
import os, socket
_MARK = os.environ["NOCHECK_MARKER"]

def _trip(name):
    def f(*a, **k):
        with open(_MARK, "a") as fh:
            fh.write(name + "\\n")
        raise OSError("network blocked by test: " + name)
    return f

socket.socket.connect = _trip("socket.connect")
socket.socket.connect_ex = _trip("socket.connect_ex")
socket.create_connection = _trip("socket.create_connection")
socket.getaddrinfo = _trip("socket.getaddrinfo")
socket.gethostbyname = _trip("socket.gethostbyname")
'''

SAMPLE_FAILURE = {"hook_event_name": "PostToolUseFailure", "session_id": "s-net", "tool_name": "Bash",
                  "tool_input": {"command": "python3 x.py"}, "tool_use_id": "t1",
                  "error": "Exit code 1\nModuleNotFoundError: No module named 'PIL'"}


class StaticTests(unittest.TestCase):
    def test_no_network_imports_or_commands(self):
        files = sorted(SCRIPTS.glob("*.py"))
        self.assertTrue(files, "no scripts found")
        for path in files:
            tree = ast.parse(path.read_text(), filename=str(path))
            for node in ast.walk(tree):
                mods = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    mods = [node.module]
                for m in mods:
                    self.assertNotIn(m.split(".")[0], FORBIDDEN, f"{path.name}:{node.lineno} imports {m}")
                if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "__import__":
                    arg = node.args[0] if node.args else None
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        self.assertNotIn(arg.value.split(".")[0], FORBIDDEN, f"{path.name}:{node.lineno}")
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    self.assertIsNone(NET_CMD.match(node.value), f"{path.name}:{node.lineno} runs {node.value!r}")


class HookScriptTests(unittest.TestCase):
    def test_hooks_point_at_plain_shell_scripts(self):
        hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text())["hooks"]
        for event, groups in hooks.items():
            for g in groups:
                for h in g["hooks"]:
                    cmd = h["command"]
                    self.assertRegex(cmd, r"^\"\$\{CLAUDE_PLUGIN_ROOT\}/hooks/[a-z]+\.sh\"$", event)
                    path = ROOT / cmd.split("}/", 1)[1].rstrip('"')
                    self.assertTrue(os.access(path, os.X_OK), f"{path.name} is not executable")
                    body = path.read_text()
                    self.assertNotIn("$(", body)
                    self.assertNotIn("`", body)
                    self.assertEqual(set(re.findall(r"\$\{?([A-Za-z_]+)", body)), {"CLAUDE_PLUGIN_ROOT"})


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(os.path.realpath(self.tmp.name))
        self.guard = t / "guard"
        self.guard.mkdir()
        (self.guard / "sitecustomize.py").write_text(GUARD)
        self.home = t / "home"
        self.home.mkdir()
        self.data = t / "data"
        self.data.mkdir()
        self.proj = t / "proj"
        (self.proj / ".git").mkdir(parents=True)
        self.marker = t / "marker.txt"
        self.run_env = dict(os.environ, HOME=str(self.home), AGENT_CHECKUP_DATA=str(self.data),
                            PYTHONPATH=str(self.guard), NOCHECK_MARKER=str(self.marker), PYTHONDONTWRITEBYTECODE="1")
        self.run_env.pop("CLAUDE_PLUGIN_DATA", None)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, script, *args, stdin=""):
        return subprocess.run([sys.executable, str(SCRIPTS / script), *args], input=stdin, capture_output=True,
                              text=True, env=self.run_env, cwd=str(self.proj), timeout=60)

    def assertNoNetwork(self):
        hits = self.marker.read_text() if self.marker.exists() else ""
        self.assertEqual(hits, "", "network call attempted: " + hits)

    def need(self, name):
        if not (SCRIPTS / name).exists():
            self.skipTest(f"scripts/{name} not present yet")

    def seed(self):
        self.run_cli("capture.py", stdin=json.dumps(dict(SAMPLE_FAILURE, cwd=str(self.proj))))

    def test_guard_itself_works(self):
        code = "import socket\ntry:\n socket.create_connection(('127.0.0.1', 9))\nexcept OSError:\n pass\n"
        r = subprocess.run([sys.executable, "-c", code], env=self.run_env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("socket.create_connection", self.marker.read_text())

    def test_capture(self):
        self.need("capture.py")
        r = self.run_cli("capture.py", stdin=json.dumps(dict(SAMPLE_FAILURE, cwd=str(self.proj))))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNoNetwork()
        self.assertTrue(list((self.data / "facts").glob("*.jsonl")), "capture saved nothing")

    def test_checkup(self):
        self.need("checkup.py")
        self.seed()
        r = self.run_cli("checkup.py", "--json", "--project", str(self.proj))
        self.assertEqual(r.returncode, 0, r.stderr)
        json.loads(r.stdout)
        self.assertNoNetwork()

    def test_fix_propose(self):
        self.need("fix.py")
        self.seed()
        r = self.run_cli("fix.py", "propose", "--json", "--project", str(self.proj))
        self.assertEqual(r.returncode, 0, r.stderr)
        json.loads(r.stdout)
        self.assertNoNetwork()

    def test_predict_check(self):
        self.need("predict.py")
        self.seed()
        r = self.run_cli("predict.py", "check", "--json", "--project", str(self.proj))
        self.assertEqual(r.returncode, 0, r.stderr)
        json.loads(r.stdout)
        self.assertNoNetwork()


if __name__ == "__main__":
    unittest.main()
