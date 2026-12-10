#!/usr/bin/env python3
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import freewrite_ingest
import vault_tool
import cover_tool


class TestVaultToolAndFreewrite(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "vault"
        (self.vault / "TODO" / "Archive").mkdir(parents=True)
        (self.vault / "Home automation" / "TODO").mkdir(parents=True)
        (self.vault / "Freewrite").mkdir(parents=True)
        (self.vault / "Brain_Operations").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_scan_only_picks_up_ai_queue_and_sorts_by_priority(self):
        # 1. Backlog task (must be ignored)
        (self.vault / "TODO" / "Backlog Task.md").write_text(
            "---\ntype: task\nstatus: backlog\ncategory: general\npriority: normal\n---\n\n# Backlog Task\n",
            encoding="utf-8",
        )
        # 2. Normal ai-queue task
        (self.vault / "TODO" / "Normal AI Task.md").write_text(
            "---\ntype: task\nstatus: ai-queue\ncategory: general\npriority: normal\n---\n\n# Normal AI Task\n",
            encoding="utf-8",
        )
        # 3. High-priority ai-queue task in domain folder
        (self.vault / "Home automation" / "TODO" / "Urgent HA Task.md").write_text(
            "---\ntype: task\nstatus: ai-queue\ncategory: home-automation\npriority: high\n---\n\n# Urgent HA Task\n",
            encoding="utf-8",
        )
        # 4. Archived task with status: ai-queue inside TODO/Archive (must be ignored)
        (self.vault / "TODO" / "Archive" / "Old Task.md").write_text(
            "---\ntype: task\nstatus: ai-queue\ncategory: general\npriority: high\n---\n\n# Old Task\n",
            encoding="utf-8",
        )

        tasks = vault_tool.scan_vault(self.vault)
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0]["file"], "Home automation/TODO/Urgent HA Task.md")
        self.assertEqual(tasks[0]["priority"], 12)
        self.assertEqual(tasks[1]["file"], "TODO/Normal AI Task.md")
        self.assertEqual(tasks[1]["priority"], 5)

    def test_update_task_note_in_place_without_duplicate_callouts(self):
        rel_path = "TODO/Test Task.md"
        task_path = self.vault / rel_path
        task_path.write_text(
            "---\ntype: task\nstatus: ai-queue\ncategory: general\npriority: normal\ncreated: 2026-10-27\nupdated: 2026-10-27\n---\n\n"
            "# Test Task\n\n## Notes & Remarks\n- Initial user remark\n",
            encoding="utf-8",
        )

        # First update: needs-clarification
        ok = vault_tool.update_task_note(
            self.vault,
            rel_path,
            new_status="needs-clarification",
            summary_text="Completed phase 1 analysis.",
            question_text="Which option do you prefer?",
        )
        self.assertTrue(ok)
        text1 = task_path.read_text(encoding="utf-8")
        fm1, _, body1 = vault_tool.parse_frontmatter(text1)
        self.assertEqual(fm1["status"], "needs-clarification")
        self.assertEqual(fm1["summary"], "Completed phase 1 analysis.")
        self.assertEqual(fm1["question"], "Which option do you prefer?")
        self.assertIn("> [!question] Latest AI Update", body1)
        self.assertIn("- Initial user remark", body1)

        # Second update: completed (must replace callout and remove stale question from frontmatter)
        ok2 = vault_tool.update_task_note(
            self.vault,
            rel_path,
            new_status="completed",
            summary_text="Implemented Option A.",
        )
        self.assertTrue(ok2)
        text2 = task_path.read_text(encoding="utf-8")
        fm2, _, body2 = vault_tool.parse_frontmatter(text2)
        self.assertEqual(fm2["status"], "completed")
        self.assertEqual(fm2["summary"], "Implemented Option A.")
        self.assertNotIn("question", fm2)
        self.assertEqual(body2.count("Latest AI Update"), 1)
        self.assertIn("> [!success] Latest AI Update", body2)

    def test_archive_tasks_moves_to_todo_archive(self):
        task_path = self.vault / "Home automation" / "TODO" / "Finished Task.md"
        task_path.write_text(
            "---\ntype: task\nstatus: archived\ncategory: home-automation\n---\n\n# Finished Task\n",
            encoding="utf-8",
        )
        moved = vault_tool.archive_tasks(self.vault)
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]["to"], "TODO/Archive/Finished Task.md")
        self.assertFalse(task_path.exists())
        self.assertTrue((self.vault / "TODO" / "Archive" / "Finished Task.md").exists())

    def test_freewrite_ingest_creates_task_and_handles_followup(self):
        postbox = Path(self.tmp.name) / "postbox"
        (postbox / "B").mkdir(parents=True)
        draft_file = postbox / "B" / "2026-10-27 Brainstorm idea.txt"
        draft_file.write_text("Brainstorm idea\n\nCan you research local voice assistants?", encoding="utf-8")

        results = freewrite_ingest.ingest_directory(
            source_dir=postbox,
            vault_dir=self.vault,
            folders_filter={"B"},
            ai_folders={"B"},
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["status"], "ai-queue")
        vault_note = self.vault / results[0]["vault_file"]
        self.assertTrue(vault_note.exists())

        # Verify vault_tool.py scan discovers the Freewrite note
        queued = vault_tool.scan_vault(self.vault)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["file"], results[0]["vault_file"])

        # Simulate agent marking it needs-clarification
        vault_tool.update_task_note(
            self.vault,
            results[0]["vault_file"],
            new_status="needs-clarification",
            summary_text="Evaluated Piper and Whisper.",
            question_text="Do you want to deploy on Proxmox?",
        )
        self.assertEqual(len(vault_tool.scan_vault(self.vault)), 0)

        # Simulate user adding a follow-up paragraph on the Freewrite typewriter
        draft_file.write_text(
            "Brainstorm idea\n\nCan you research local voice assistants?\n\nYes, please deploy on Proxmox.",
            encoding="utf-8",
        )
        results2 = freewrite_ingest.ingest_directory(
            source_dir=postbox,
            vault_dir=self.vault,
            folders_filter={"B"},
            ai_folders={"B"},
        )
        self.assertEqual(len(results2), 1)
        self.assertEqual(results2[0]["action"], "updated_followup")
        # Must be back in ai-queue!
        queued2 = vault_tool.scan_vault(self.vault)
        self.assertEqual(len(queued2), 1)
        updated_text = vault_note.read_text(encoding="utf-8")
        self.assertIn("## Freewrite Follow-Up", updated_text)
        self.assertIn("Yes, please deploy on Proxmox.", updated_text)

    def test_cover_tool_ensure_and_vault_tool_emoji_update(self):
        # 1. Backlog card (must NOT get a cover from ensure_board_covers)
        (self.vault / "TODO" / "Backlog Idea.md").write_text(
            "---\ntype: task\nstatus: backlog\ncategory: general\n---\n\n# Backlog Idea\n",
            encoding="utf-8",
        )
        # 2. Needs-clarification card on AI Workflow Board (must be backfilled)
        solar_rel = "Home automation/TODO/Solis Inverter Modbus.md"
        (self.vault / solar_rel).write_text(
            "---\ntype: task\nstatus: needs-clarification\ncategory: home-automation\nsummary: \"Audited Modbus.\"\n---\n\n"
            "# Solis Inverter Integration with Victron Battery via Modbus TCP\n",
            encoding="utf-8",
        )
        # 3. Newly queued ai-queue card (must get a cover during nightly ensure sweep)
        queue_rel = "TODO/Kanban Cover Test.md"
        (self.vault / queue_rel).write_text(
            "---\ntype: task\nstatus: ai-queue\ncategory: general\n---\n\n# Kanban Task Board Image Property\n",
            encoding="utf-8",
        )

        updated = cover_tool.ensure_board_covers(self.vault)
        self.assertEqual(len(updated), 2)

        # Backlog card remains untouched
        backlog_fm, _, _ = vault_tool.parse_frontmatter((self.vault / "TODO" / "Backlog Idea.md").read_text(encoding="utf-8"))
        self.assertNotIn("cover", backlog_fm)

        # Solar card has local SVG cover
        solar_fm, _, _ = vault_tool.parse_frontmatter((self.vault / solar_rel).read_text(encoding="utf-8"))
        self.assertEqual(solar_fm["cover"], "[[TODO/files/covers/solis-inverter-modbus.svg]]")
        svg_path = self.vault / "TODO/files/covers/solis-inverter-modbus.svg"
        self.assertTrue(svg_path.exists())
        svg_text = svg_path.read_text(encoding="utf-8")
        self.assertIn('viewBox="0 0 480 120"', svg_text)
        self.assertIn("#2a9d8f", svg_text)

        # Finance category cover test
        fin_svg = cover_tool.render_emoji_banner_svg(["💶", "📈", "💰"], category="finance")
        self.assertIn("#16a34a", fin_svg)
        self.assertIn("#14532d", fin_svg)

        # Updating a note with explicit --emoji overrides the cover SVG
        vault_tool.update_task_note(
            self.vault,
            queue_rel,
            new_status="completed",
            summary_text="Implemented local SVG emoji covers.",
            emoji_text="📋 🎨 ✨",
        )
        queue_fm, _, _ = vault_tool.parse_frontmatter((self.vault / queue_rel).read_text(encoding="utf-8"))
        self.assertEqual(queue_fm["cover"], "[[TODO/files/covers/kanban-cover-test.svg]]")
        queue_svg = (self.vault / "TODO/files/covers/kanban-cover-test.svg").read_text(encoding="utf-8")
        self.assertIn("📋", queue_svg)
        self.assertIn("🎨", queue_svg)

    def test_freewrite_whitespace_resave_after_archive_does_not_duplicate(self):
        postbox = Path(self.tmp.name) / "postbox_ws"
        (postbox / "B").mkdir(parents=True)
        draft_file = postbox / "B" / "2026-11-20 Sample draft.txt"
        draft_file.write_text(
            "Brainstorming architecture options.\nHow do we make this resilient in production\n?",
            encoding="utf-8",
        )

        res1 = freewrite_ingest.ingest_directory(
            source_dir=postbox,
            vault_dir=self.vault,
            folders_filter={"B"},
            ai_folders={"B"},
        )
        self.assertEqual(len(res1), 1)
        rel_note = res1[0]["vault_file"]
        note_path = self.vault / rel_note
        self.assertTrue(note_path.exists())

        # Simulate agent updating dossier and user archiving it to TODO/Archive/
        vault_tool.update_task_note(
            self.vault,
            rel_note,
            new_status="archived",
            summary_text="Completed architecture study.",
        )
        moved = vault_tool.archive_tasks(self.vault)
        self.assertEqual(len(moved), 1)
        self.assertFalse(note_path.exists())
        archived_path = self.vault / moved[0]["to"]
        self.assertTrue(archived_path.exists())

        # Simulate Postbox re-exporting with trailing newline collapsed (`production\n?` -> `production?`)
        draft_file.write_text(
            "Brainstorming architecture options.\nHow do we make this resilient in production?",
            encoding="utf-8",
        )
        res2 = freewrite_ingest.ingest_directory(
            source_dir=postbox,
            vault_dir=self.vault,
            folders_filter={"B"},
            ai_folders={"B"},
        )
        self.assertEqual(len(res2), 0)
        self.assertFalse(note_path.exists())
        self.assertEqual(len(vault_tool.scan_vault(self.vault)), 0)

        # State file must have updated sha256 and vault_rel_path pointing to TODO/Archive/
        state = freewrite_ingest.load_state(self.vault / "Brain_Operations" / ".freewrite_state.json")
        entry = state["files"]["B/2026-11-20 Sample draft.txt"]
        self.assertEqual(entry["sha256"], freewrite_ingest.compute_sha256(draft_file))
        self.assertEqual(entry["vault_rel_path"], moved[0]["to"])

        # Even if state entry is wiped, Guard 2 must avoid recreating an identical archived note
        (self.vault / "Brain_Operations" / ".freewrite_state.json").unlink()
        res3 = freewrite_ingest.ingest_directory(
            source_dir=postbox,
            vault_dir=self.vault,
            folders_filter={"B"},
            ai_folders={"B"},
        )
        self.assertEqual(len(res3), 0)
        self.assertFalse(note_path.exists())

    def test_freewrite_genuine_followup_on_archived_note_restores_to_board(self):
        postbox = Path(self.tmp.name) / "postbox_arch_fu"
        (postbox / "B").mkdir(parents=True)
        draft_file = postbox / "B" / "2026-11-20 Followup draft.txt"
        draft_file.write_text(
            "Initial research topic.\n\nCan we prototype the parser\n?",
            encoding="utf-8",
        )

        res1 = freewrite_ingest.ingest_directory(
            source_dir=postbox,
            vault_dir=self.vault,
            folders_filter={"B"},
            ai_folders={"B"},
        )
        rel_note = res1[0]["vault_file"]
        vault_tool.update_task_note(
            self.vault,
            rel_note,
            new_status="archived",
            summary_text="Initial research done.",
        )
        moved = vault_tool.archive_tasks(self.vault)
        archived_path = self.vault / moved[0]["to"]
        self.assertTrue(archived_path.exists())

        # User reopens draft on Freewrite (collapsing `\n?` -> `?`) AND appends a real follow-up paragraph
        draft_file.write_text(
            "Initial research topic.\n\nCan we prototype the parser?\n\nYes, build the parser module first!",
            encoding="utf-8",
        )
        res2 = freewrite_ingest.ingest_directory(
            source_dir=postbox,
            vault_dir=self.vault,
            folders_filter={"B"},
            ai_folders={"B"},
        )
        self.assertEqual(len(res2), 1)
        self.assertEqual(res2[0]["action"], "updated_followup")
        self.assertEqual(res2[0]["vault_file"], rel_note)
        self.assertFalse(archived_path.exists())
        restored_path = self.vault / rel_note
        self.assertTrue(restored_path.exists())

        restored_text = restored_path.read_text(encoding="utf-8")
        self.assertIn("Initial research done.", restored_text)
        self.assertIn("## Freewrite Follow-Up", restored_text)
        self.assertIn("Yes, build the parser module first!", restored_text)
        # Ensure only the delta was appended into the follow-up section, not the entire draft twice
        followup_part = restored_text.split("## Freewrite Follow-Up", 1)[1]
        self.assertNotIn("Initial research topic.", followup_part)
        self.assertEqual(len(vault_tool.scan_vault(self.vault)), 1)


if __name__ == "__main__":
    unittest.main()
