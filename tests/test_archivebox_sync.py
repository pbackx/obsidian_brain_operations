#!/usr/bin/env python3
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import archivebox_sync


class TestArchiveBoxSync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "vault"
        (self.vault / "Development").mkdir(parents=True)
        (self.vault / "Japans").mkdir(parents=True)
        (self.vault / "Brain_Operations").mkdir(parents=True)
        (self.vault / "Fitness and Sports" / "Biohacker Summits" / "2024").mkdir(parents=True)
        self.state_file = Path(self.tmp.name) / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_url_cleaning_and_private_filtering(self):
        # Balanced Wikipedia parens preserved; outer markdown paren stripped
        self.assertEqual(
            archivebox_sync.clean_markdown_url("https://en.wikipedia.org/wiki/Rust_(programming_language))"),
            "https://en.wikipedia.org/wiki/Rust_(programming_language)",
        )
        # Private/loopback/local TLDs rejected without hardcoding LAN subnets
        self.assertIsNone(archivebox_sync.canonicalize_url("http://127.0.0.1:8080/test"))
        self.assertIsNone(archivebox_sync.canonicalize_url("http://mybox.local/admin"))
        self.assertIsNone(archivebox_sync.canonicalize_url("https://example.com/demo"))

        # YouTube short URL normalized & tracking param `si` stripped
        self.assertEqual(
            archivebox_sync.canonicalize_url("https://youtu.be/dQw4w9WgXcQ?si=secret123&t=42"),
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42",
        )

    def test_scan_vault_derives_git_roots_and_classifies_youtube(self):
        (self.vault / "Development" / "Tools.md").write_text(
            "# Tools\n"
            "- Deep file link: [Readme](https://github.com/ArchiveBox/ArchiveBox/blob/main/README.md)\n"
            "- Direct repo: https://codeberg.org/readeck/readeck.git\n"
            "- Code block ignored:\n"
            "```bash\n"
            "curl https://should-not-be-scanned.org/install.sh\n"
            "```\n"
            "- Inline code ignored: `https://inline-ignored.org/api`\n",
            encoding="utf-8",
        )
        (self.vault / "Japans" / "Listening.md").write_text(
            "# Listening\n"
            "- Channel: https://www.youtube.com/@SayuriSaying\n"
            "- Video: https://www.youtube.com/watch?v=abc123XYZ&utm_source=share\n",
            encoding="utf-8",
        )
        # Excluded directories must be skipped
        (self.vault / "Brain_Operations" / "Log.md").write_text(
            "https://ignored-brain-ops.org/page\n",
            encoding="utf-8",
        )
        (self.vault / "Fitness and Sports" / "Biohacker Summits" / "2024" / "Talk.md").write_text(
            "https://player.vimeo.com/video/999999\n",
            encoding="utf-8",
        )

        records = {r["url"]: r for r in archivebox_sync.scan_vault_links(self.vault)}
        self.assertNotIn("https://should-not-be-scanned.org/install.sh", records)
        self.assertNotIn("https://inline-ignored.org/api", records)
        self.assertNotIn("https://ignored-brain-ops.org/page", records)
        self.assertNotIn("https://player.vimeo.com/video/999999", records)

        # Deep GitHub link kept AND canonical repo root emitted as git-repo
        self.assertIn("https://github.com/ArchiveBox/ArchiveBox/blob/main/README.md", records)
        self.assertEqual(records["https://github.com/ArchiveBox/ArchiveBox/blob/main/README.md"]["kind"], "web")
        self.assertIn("https://github.com/ArchiveBox/ArchiveBox", records)
        self.assertEqual(records["https://github.com/ArchiveBox/ArchiveBox"]["kind"], "git-repo")

        # Codeberg .git link emits clean root too
        self.assertIn("https://codeberg.org/readeck/readeck", records)
        self.assertEqual(records["https://codeberg.org/readeck/readeck"]["kind"], "git-repo")

        # YouTube video vs channel classified accurately
        self.assertEqual(records["https://www.youtube.com/watch?v=abc123XYZ"]["kind"], "youtube-video")
        self.assertEqual(records["https://www.youtube.com/@SayuriSaying"]["kind"], "youtube-collection")

    def test_incremental_sync_and_state_persistence(self):
        (self.vault / "Japans" / "Listening.md").write_text(
            "- https://www.youtube.com/@SayuriSaying\n"
            "- https://www.youtube.com/watch?v=abc123XYZ\n",
            encoding="utf-8",
        )

        calls = []

        def fake_submit(base_url, api_key, urls, tags, plugins="", timeout=45):
            calls.append({"urls": urls, "tags": tags, "plugins": plugins})
            return {"success": True, "errors": [], "result": {"crawl_id": "crawl-001", "num_snapshots": len(urls)}}

        with mock.patch.object(archivebox_sync, "resolve_reachable_base_url", return_value="http://archivebox.test:5797"), \
             mock.patch.object(archivebox_sync, "submit_archivebox_add", side_effect=fake_submit):
            res1 = archivebox_sync.run_sync(
                vault_dir=self.vault,
                state_file=self.state_file,
                base_url="http://archivebox.test:5797",
                api_key="tok-123",
                limit=10,
            )
            self.assertEqual(res1["queued_count"], 2)
            self.assertEqual(len(calls), 2)
            plugins_by_url = {c["urls"][0]: c["plugins"] for c in calls}
            self.assertEqual(plugins_by_url["https://www.youtube.com/watch?v=abc123XYZ"], "")
            self.assertEqual(plugins_by_url["https://www.youtube.com/@SayuriSaying"], archivebox_sync.PAGE_ONLY_PLUGINS)

            # Second run must skip already-synced URLs with zero API calls
            calls.clear()
            res2 = archivebox_sync.run_sync(
                vault_dir=self.vault,
                state_file=self.state_file,
                base_url="http://archivebox.test:5797",
                api_key="tok-123",
                limit=10,
            )
            self.assertEqual(res2["queued_count"], 0)
            self.assertEqual(res2["already_synced"], 2)
            self.assertEqual(len(calls), 0)


    def test_removed_link_tagged_and_restored_untagged(self):
        note = self.vault / "Development" / "Links.md"
        url_keep = "https://keep-me.org/article"
        url_drop = "https://drop-me.org/page"
        note.write_text(f"- {url_keep}\n- {url_drop}\n", encoding="utf-8")

        def fake_submit(base_url, api_key, urls, tags, plugins="", timeout=45):
            return {"success": True, "errors": [], "result": {"crawl_id": "crawl-100", "num_snapshots": len(urls)}}

        snap_tags = {
            url_keep: ["obsidian", "vault-development"],
            url_drop: ["obsidian", "vault-development"],
        }
        tag_ops = []

        def fake_fetch(base_url, api_key, url, timeout=30):
            if url in snap_tags:
                return [{"id": f"snap-{abs(hash(url)) % 10000}", "url": url, "tags": list(snap_tags[url])}]
            return []

        def fake_update_tag(base_url, api_key, snapshot_id, tag_name, action, timeout=30):
            tag_ops.append((snapshot_id, tag_name, action))
            for u, tags in snap_tags.items():
                if f"snap-{abs(hash(u)) % 10000}" == snapshot_id:
                    if action == "add" and tag_name not in tags:
                        tags.append(tag_name)
                    elif action == "remove" and tag_name in tags:
                        tags.remove(tag_name)
            return {"success": True, "tag_id": 99, "tag_name": tag_name}

        with mock.patch.object(archivebox_sync, "resolve_reachable_base_url", return_value="http://archivebox.test"),              mock.patch.object(archivebox_sync, "submit_archivebox_add", side_effect=fake_submit),              mock.patch.object(archivebox_sync, "fetch_snapshots_by_url", side_effect=fake_fetch),              mock.patch.object(archivebox_sync, "update_snapshot_tag", side_effect=fake_update_tag):

            # 1. Initial sync queues both URLs
            r1 = archivebox_sync.run_sync(self.vault, self.state_file, "http://archivebox.test", "tok", limit=10)
            self.assertEqual(r1["queued_count"], 2)
            self.assertEqual(tag_ops, [])

            # 2. Remove url_drop from Obsidian note; dry-run reports it without tagging
            note.write_text(f"- {url_keep}\n", encoding="utf-8")
            r_dry = archivebox_sync.run_sync(
                self.vault, self.state_file, "http://archivebox.test", "tok", limit=10, dry_run=True
            )
            self.assertEqual(r_dry["removed_pending_count"], 1)
            self.assertEqual(r_dry["removed_tagged_count"], 0)
            self.assertEqual(tag_ops, [])

            # 3. Live sync tags url_drop with obsidian-removed even though 0 new URLs were queued
            r2 = archivebox_sync.run_sync(self.vault, self.state_file, "http://archivebox.test", "tok", limit=10)
            self.assertEqual(r2["queued_count"], 0)
            self.assertEqual(r2["removed_tagged_count"], 1)
            self.assertEqual(len(tag_ops), 1)
            self.assertEqual(tag_ops[0][1:], (archivebox_sync.REMOVED_TAG, "add"))
            self.assertIn(archivebox_sync.REMOVED_TAG, snap_tags[url_drop])

            state = archivebox_sync.load_state(self.state_file)
            self.assertIn("removed_at", state["urls"][url_drop])
            self.assertNotIn("removed_at", state["urls"][url_keep])

            # 4. Subsequent sync is idempotent (no duplicate tag API calls)
            tag_ops.clear()
            r3 = archivebox_sync.run_sync(self.vault, self.state_file, "http://archivebox.test", "tok", limit=10)
            self.assertEqual(r3["removed_pending_count"], 0)
            self.assertEqual(r3["removed_total_count"], 1)
            self.assertEqual(tag_ops, [])

            # 5. Re-add url_drop back into Obsidian -> tag is removed cleanly
            note.write_text(f"- {url_keep}\n- {url_drop}\n", encoding="utf-8")
            r4 = archivebox_sync.run_sync(self.vault, self.state_file, "http://archivebox.test", "tok", limit=10)
            self.assertEqual(r4["queued_count"], 0)
            self.assertEqual(r4["restored_untagged_count"], 1)
            self.assertEqual(len(tag_ops), 1)
            self.assertEqual(tag_ops[0][1:], (archivebox_sync.REMOVED_TAG, "remove"))
            self.assertNotIn(archivebox_sync.REMOVED_TAG, snap_tags[url_drop])

            state = archivebox_sync.load_state(self.state_file)
            self.assertNotIn("removed_at", state["urls"][url_drop])

    def test_removed_tag_safety_guard_on_empty_vault(self):
        # Pre-populate ledger with synced URLs, but vault has no markdown files at all
        archivebox_sync.save_state(
            self.state_file,
            {
                "version": 1,
                "urls": {
                    "https://example-real-site.org/a": {"queued_at": "2026-12-04T00:00:00Z", "tags": ["obsidian"]},
                    "https://example-real-site.org/b": {"queued_at": "2026-12-04T00:00:00Z", "tags": ["obsidian"]},
                },
            },
        )
        with mock.patch.object(archivebox_sync, "fetch_snapshots_by_url") as mock_fetch,              mock.patch.object(archivebox_sync, "update_snapshot_tag") as mock_tag:
            res = archivebox_sync.run_sync(self.vault, self.state_file, "http://archivebox.test", "tok", limit=10)
            self.assertEqual(res.get("removed_sync_skipped_reason"), "empty_vault_no_markdown_files")
            self.assertEqual(res["removed_tagged_count"], 0)
            mock_fetch.assert_not_called()
            mock_tag.assert_not_called()

    def test_removed_tag_safety_guard_on_full_wipe(self):
        # Vault has a markdown file, but all >=20 synced URLs vanished at once
        (self.vault / "Development" / "Empty.md").write_text("# No links here\n", encoding="utf-8")
        urls = {
            f"https://site-{i}.org/page": {"queued_at": "2026-12-04T00:00:00Z", "tags": ["obsidian"]}
            for i in range(25)
        }
        archivebox_sync.save_state(self.state_file, {"version": 1, "urls": urls})
        with mock.patch.object(archivebox_sync, "fetch_snapshots_by_url") as mock_fetch,              mock.patch.object(archivebox_sync, "update_snapshot_tag") as mock_tag:
            res = archivebox_sync.run_sync(self.vault, self.state_file, "http://archivebox.test", "tok", limit=10)
            self.assertEqual(res.get("removed_sync_skipped_reason"), "safety_guard_all_urls_missing")
            self.assertEqual(res["removed_tagged_count"], 0)
            mock_fetch.assert_not_called()
            mock_tag.assert_not_called()

    def test_removed_snapshot_missing_in_archivebox_and_404_remove_idempotent(self):
        (self.vault / "Development" / "Keep.md").write_text("- https://still-here.org/ok\n", encoding="utf-8")
        archivebox_sync.save_state(
            self.state_file,
            {
                "version": 1,
                "urls": {
                    "https://still-here.org/ok": {"queued_at": "2026-12-04T00:00:00Z", "tags": ["obsidian"]},
                    "https://manually-deleted-in-abx.org/gone": {"queued_at": "2026-12-04T00:00:00Z", "tags": ["obsidian"]},
                },
            },
        )
        with mock.patch.object(archivebox_sync, "resolve_reachable_base_url", return_value="http://archivebox.test"),              mock.patch.object(archivebox_sync, "fetch_snapshots_by_url", return_value=[]):
            res = archivebox_sync.run_sync(self.vault, self.state_file, "http://archivebox.test", "tok", limit=10)
            self.assertEqual(res["removed_not_found_count"], 1)
            self.assertEqual(res["removed_tagged_count"], 0)
            state = archivebox_sync.load_state(self.state_file)
            self.assertTrue(state["urls"]["https://manually-deleted-in-abx.org/gone"].get("missing_in_archivebox"))
            self.assertIn("removed_at", state["urls"]["https://manually-deleted-in-abx.org/gone"])

        # Verify HTTP 404 on remove-from-snapshot is treated as idempotent success
        import urllib.error
        err_404 = urllib.error.HTTPError("http://archivebox.test/api/v1/core/tags/remove-from-snapshot/", 404, "Not Found", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=err_404):
            out = archivebox_sync.update_snapshot_tag("http://archivebox.test", "tok", "snap-1", "obsidian-removed", "remove")
            self.assertTrue(out["success"])
            self.assertTrue(out.get("already_absent"))


if __name__ == "__main__":
    unittest.main()
