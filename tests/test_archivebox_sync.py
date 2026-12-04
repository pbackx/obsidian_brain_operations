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


if __name__ == "__main__":
    unittest.main()
