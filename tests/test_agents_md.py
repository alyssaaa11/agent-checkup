"""agents_md: marked blocks, byte-exact edits, the @AGENTS.md line. Run: python3 -m unittest discover -s tests"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
tempfile.tempdir = os.path.realpath(tempfile.gettempdir())   # macOS /var -> /private/var: projects are real paths
os.environ.setdefault("AGENT_CHECKUP_PROJECTS", tempfile.mkdtemp(prefix="no-transcripts-"))   # never read real ~/.claude
os.environ["AGENT_CHECKUP_NO_CACHE"] = "1"
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import agents_md  # noqa: E402
import core  # noqa: E402

META = "signature: Bash|npm test|error | promise: 40 -> 8"


class Base(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.TemporaryDirectory()
        self.proj = tempfile.TemporaryDirectory()
        os.environ["AGENT_CHECKUP_DATA"] = self.data.name
        self.p = self.proj.name
        self.agents = Path(self.p, "AGENTS.md")
        self.claude = Path(self.p, "CLAUDE.md")

    def tearDown(self):
        os.environ.pop("AGENT_CHECKUP_DATA", None)
        self.data.cleanup()
        self.proj.cleanup()


class BlockTests(Base):
    def test_creates_file_with_heading(self):
        agents_md.add_block(self.p, "fx-aaaa1111", "Run npm install first.", META)
        text = self.agents.read_text()
        self.assertTrue(text.startswith("# Agent instructions\n"))
        self.assertIn("<!-- agent-checkup:fix fx-aaaa1111 -->\nRun npm install first.\n<!-- " + META, text)
        self.assertEqual([b["id"] for b in agents_md.list_blocks(self.p)], ["fx-aaaa1111"])
        self.assertEqual(agents_md.list_blocks(self.p)[0]["rule"], "Run npm install first.")

    def roundtrip(self, original: bytes):
        self.agents.write_bytes(original)
        agents_md.add_block(self.p, "fx-aaaa1111", "Rule one.", META)
        agents_md.add_block(self.p, "fx-bbbb2222", "Rule two.", META)
        self.assertTrue(self.agents.read_bytes().startswith(original))
        agents_md.add_block(self.p, "fx-aaaa1111", "Rule one, better.", META)   # replace in place
        text = self.agents.read_bytes()
        self.assertEqual(text.count(b"agent-checkup:fix fx-aaaa1111 -->"), 2)    # one start, one end
        self.assertIn(b"Rule one, better.", text)
        self.assertNotIn(b"Rule one.\n", text)
        self.assertLess(text.index(b"fx-aaaa1111"), text.index(b"fx-bbbb2222"))
        self.assertTrue(agents_md.remove_block(self.p, "fx-bbbb2222"))
        self.assertTrue(agents_md.remove_block(self.p, "fx-aaaa1111"))
        self.assertEqual(self.agents.read_bytes(), original)

    def test_user_lines_kept_byte_for_byte(self):
        self.roundtrip(b"# Mine\n\nUse tabs.\n  indented  \n")

    def test_no_trailing_newline(self):
        self.roundtrip(b"# Mine\nlast line without newline")

    def test_crlf_file(self):
        self.roundtrip(b"# Mine\r\n\r\nUse tabs.\r\n")
        self.agents.write_bytes(b"a\r\nb\r\n")
        agents_md.add_block(self.p, "fx-aaaa1111", "Rule.", META)
        self.assertNotIn(b"\n", self.agents.read_bytes().replace(b"\r\n", b""))   # every new line is CRLF too

    def test_crlf_no_trailing_newline(self):
        self.roundtrip(b"a\r\nb")

    def test_trailing_blank_lines_and_empty_file(self):
        self.roundtrip(b"a\n\n\n")
        self.roundtrip(b"")

    def test_user_text_after_block_survives_remove(self):
        agents_md.add_block(self.p, "fx-aaaa1111", "Rule.", META)
        with open(self.agents, "a") as fh:
            fh.write("\nuser wrote this later\n")
        agents_md.remove_block(self.p, "fx-aaaa1111")
        self.assertIn("user wrote this later\n", self.agents.read_text())
        self.assertNotIn("agent-checkup", self.agents.read_text())

    def test_remove_missing_returns_false(self):
        self.assertFalse(agents_md.remove_block(self.p, "fx-nope0000"))
        self.agents.write_bytes(b"x\n")
        self.assertFalse(agents_md.remove_block(self.p, "fx-nope0000"))
        self.assertEqual(self.agents.read_bytes(), b"x\n")

    def test_bad_input_rejected(self):
        for fid, rule in [("bad id", "r"), ("fx-1", ""), ("fx-1", "<!-- agent-checkup:fix x -->")]:
            with self.assertRaises(ValueError):
                agents_md.add_block(self.p, fid, rule, META)

    def test_secrets_in_rule_are_redacted(self):
        secret = "sk" + "-" + "abcdefghijklmnop1234"
        agents_md.add_block(self.p, "fx-aaaa1111", "Never use " + secret, META)
        self.assertNotIn(secret, self.agents.read_text())

    def test_meta_cannot_close_comment_early(self):
        agents_md.add_block(self.p, "fx-aaaa1111", "Rule.", "a --> b")
        self.assertEqual(self.agents.read_text().count("-->"), 3)  # start, meta, end


class ImportLineTests(Base):
    def test_added_once_and_recorded(self):
        self.assertTrue(agents_md.ensure_claude_import(self.p))
        self.assertFalse(agents_md.ensure_claude_import(self.p))
        self.assertEqual(self.claude.read_text(), "@AGENTS.md\n")
        st = json.loads((Path(self.data.name) / "claude_md_added.json").read_text())
        self.assertTrue(st[self.p]["claude_line"])

    def test_not_added_when_present(self):
        for form in ("@AGENTS.md", "@./AGENTS.md"):
            self.claude.write_bytes(("# Mine\n" + form + "\nmore\n").encode())
            before = self.claude.read_bytes()
            self.assertFalse(agents_md.ensure_claude_import(self.p))
            self.assertEqual(self.claude.read_bytes(), before)
        self.assertFalse((Path(self.data.name) / "claude_md_added.json").exists())

    def test_appended_after_user_text_exactly(self):
        for original in (b"# Mine\n", b"# Mine", b"# Mine\r\n", b""):
            self.claude.write_bytes(original)
            agents_md.ensure_claude_import(self.p)
            self.assertTrue(self.claude.read_bytes().startswith(original))
            agents_md.add_block(self.p, "fx-aaaa1111", "R.", META)
            agents_md.undo_all(self.p)
            self.assertEqual(self.claude.read_bytes(), original)


class UndoAllTests(Base):
    def test_removes_only_plugin_parts(self):
        user_agents = b"# Mine\n\nKeep me.\n"
        user_claude = b"# Claude\nhello"
        self.agents.write_bytes(user_agents)
        self.claude.write_bytes(user_claude)
        agents_md.add_block(self.p, "fx-aaaa1111", "R1.", META)
        agents_md.add_block(self.p, "fx-bbbb2222", "R2.", META)
        agents_md.ensure_claude_import(self.p)
        res = agents_md.undo_all(self.p)
        self.assertEqual(sorted(res["removed"]), ["fx-aaaa1111", "fx-bbbb2222"])
        self.assertTrue(res["claude_line_removed"])
        self.assertEqual(self.agents.read_bytes(), user_agents)
        self.assertEqual(self.claude.read_bytes(), user_claude)

    def test_leaves_preexisting_import_line(self):
        self.claude.write_bytes(b"@AGENTS.md\nmine\n")
        agents_md.add_block(self.p, "fx-aaaa1111", "R1.", META)
        agents_md.ensure_claude_import(self.p)
        res = agents_md.undo_all(self.p)
        self.assertFalse(res["claude_line_removed"])
        self.assertEqual(self.claude.read_bytes(), b"@AGENTS.md\nmine\n")

    def test_files_the_plugin_created_go_away(self):
        agents_md.add_block(self.p, "fx-aaaa1111", "R1.", META)
        agents_md.ensure_claude_import(self.p)
        agents_md.undo_all(self.p)
        self.assertFalse(self.agents.exists())
        self.assertFalse(self.claude.exists())

    def test_created_file_kept_if_user_added_text(self):
        agents_md.add_block(self.p, "fx-aaaa1111", "R1.", META)
        with open(self.agents, "a") as fh:
            fh.write("\nmine\n")
        agents_md.undo_all(self.p)
        self.assertTrue(self.agents.exists())
        self.assertIn("mine", self.agents.read_text())

    def test_user_line_in_claude_md_kept_if_user_removed_ours(self):
        agents_md.ensure_claude_import(self.p)
        self.claude.write_bytes(b"mine only\n")      # the user took the line out themselves
        res = agents_md.undo_all(self.p)
        self.assertFalse(res["claude_line_removed"])
        self.assertEqual(self.claude.read_bytes(), b"mine only\n")


class CriticFixTests(Base):
    def test_user_added_second_import_line_survives_undo(self):
        self.claude.write_bytes(b"# Claude\n")
        agents_md.add_block(self.p, "fx-aaaa1111", "R1.", META)
        agents_md.ensure_claude_import(self.p)
        self.claude.write_bytes(self.claude.read_bytes() + b"notes\n@AGENTS.md\n")   # the user adds their own
        before = self.claude.read_bytes()
        agents_md.undo_all(self.p)
        self.assertEqual(self.claude.read_bytes(), before)


class ReviewerFixTests(Base):
    def test_symlinked_agents_md_stays_a_link_and_target_gets_the_rule(self):
        target = Path(self.p, "shared-rules.md")
        target.write_bytes(b"# Shared\n")
        self.agents.symlink_to("shared-rules.md")
        agents_md.add_block(self.p, "fx-aaaa1111", "R1.", META)
        self.assertTrue(self.agents.is_symlink())
        self.assertIn(b"R1.", target.read_bytes())
        agents_md.undo_all(self.p)
        self.assertTrue(self.agents.is_symlink())
        self.assertEqual(target.read_bytes(), b"# Shared\n")

    def test_claude_md_linked_to_agents_md_gets_no_import(self):
        self.agents.write_bytes(b"# Rules\n")
        self.claude.symlink_to("AGENTS.md")
        agents_md.add_block(self.p, "fx-aaaa1111", "R1.", META)
        self.assertFalse(agents_md.ensure_claude_import(self.p))
        self.assertTrue(self.claude.is_symlink())
        self.assertNotIn(b"@AGENTS.md", self.agents.read_bytes())
        agents_md.undo_all(self.p)
        self.assertTrue(self.claude.is_symlink())
        self.assertEqual(self.agents.read_bytes(), b"# Rules\n")

    def test_marker_text_in_a_code_fence_is_the_users(self):
        user = (b"# Mine\n\n```\n<!-- agent-checkup:fix fx-demo1 -->\nexample\n<!-- /agent-checkup:fix fx-demo1 -->\n```\n")
        self.agents.write_bytes(user)
        self.assertEqual(agents_md.list_blocks(self.p), [])
        agents_md.add_block(self.p, "fx-demo1", "R1.", META)
        agents_md.undo_all(self.p)
        self.assertEqual(self.agents.read_bytes(), user)

    def test_stray_start_marker_keeps_users_lines(self):
        user = b"# Mine\n<!-- agent-checkup:fix fx-aaaa1111 -->\nnote\n"
        self.agents.write_bytes(user)
        agents_md.add_block(self.p, "fx-aaaa1111", "R1.", META)
        self.assertEqual([b["id"] for b in agents_md.list_blocks(self.p)], ["fx-aaaa1111"])
        agents_md.remove_block(self.p, "fx-aaaa1111")
        self.assertEqual(self.agents.read_bytes(), user)


class TempFileTests(Base):
    def test_existing_file_with_the_old_temp_name_is_untouched(self):
        other = Path(self.p, "AGENTS.md.agent-checkup.tmp")
        other.write_bytes(b"someone else's file\n")
        agents_md.add_block(self.p, "fx-aaaa1111", "R1.", META)
        self.assertEqual(other.read_bytes(), b"someone else's file\n")
        self.assertEqual(sorted(x.name for x in Path(self.p).iterdir()), ["AGENTS.md", "AGENTS.md.agent-checkup.tmp"])


if __name__ == "__main__":
    unittest.main()
