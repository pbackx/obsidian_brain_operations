#!/usr/bin/env python3
import json
import posixpath
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import git_repo_tool
from git_repo_tool import GitRepoToolError, NasGitConfig


SAMPLE_CHROOTED_LS = """\
sftp> cd "/"
sftp> ls -lan
drwxrwxrwx    ? 1028     100           120 Dec 12 14:00 .
drwxr-xr-x    ? 0        0             120 Dec 12 14:00 ..
drwxrwxrwx    ? 0        0              64 Nov  1 10:00 @eaDir
drwxrwxrwx    1 0        0              64 Nov  1 10:00 #recycle
drwxrwxrwx+   ? 1028     100           132 Dec  6 10:47 PortfolioApp
drwxrwxrwx    ? 1028     100           132 Jan 11  2026 media-deck.git
-rw-r--r--    ? 1028     100            12 Nov 10 03:15 README.txt
"""

SAMPLE_VIRTUAL_ROOT_LS = """\
sftp> cd "/"
sftp> ls -lan
drwxr-xr-x    1 0        0             120 Dec 12 14:00 .
drwxr-xr-x    1 0        0             120 Dec 12 14:00 ..
drwxrwxrwx    1 0        0             132 Nov 10 03:15 git_repos
drwxrwxrwx    1 1028     100           132 Nov 10 03:15 home
"""


class TestGitRepoTool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.cfg = NasGitConfig(
            ssh_host="nas-git-alias",
            ssh_user="ai-git",
            ssh_key="",
            ssh_port=22,
            volume_path="/volume1/git_repos",
            sftp_dir="auto",
            remote_base="ssh://nas-git-alias/volume1/git_repos",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_validate_repo_name_accepts_safe_names_and_blocks_unsafe(self):
        self.assertEqual(git_repo_tool.validate_repo_name("my-project"), "my-project")
        self.assertEqual(git_repo_tool.validate_repo_name("Project_2.0.git"), "Project_2.0.git")

        unsafe_names = [
            "",
            "   ",
            "../escape",
            "sub/dir",
            "sub\\dir",
            ".hidden",
            "-flag",
            "trailing.",
            "a..b",
            "space name",
            "@eaDir",
            "#recycle",
            "home",
            "homes.git",
            "git_repos",
            "git_repos.git",
        ]
        for bad in unsafe_names:
            with self.subTest(bad=bad):
                with self.assertRaises(GitRepoToolError):
                    git_repo_tool.validate_repo_name(bad, share_name="git_repos")

    def test_validate_branch_name(self):
        self.assertEqual(git_repo_tool.validate_branch_name("main"), "main")
        self.assertEqual(git_repo_tool.validate_branch_name("release/v1"), "release/v1")
        for bad in ("", "../main", "/main", "main/", "bad.lock", "-dash", "a//b"):
            with self.assertRaises(GitRepoToolError):
                git_repo_tool.validate_branch_name(bad)

    def test_auto_sftp_dir_resolves_chrooted_and_virtual_root(self):
        # Case 1: User is SFTP-chrooted directly into git_repos
        with mock.patch.object(
            git_repo_tool, "run_sftp_batch", return_value=(0, SAMPLE_CHROOTED_LS, "")
        ) as m_sftp:
            sftp_dir, repos = git_repo_tool.resolve_sftp_repo_dir(self.cfg)
            self.assertEqual(sftp_dir, "/")
            self.assertEqual(repos, ["media-deck.git", "PortfolioApp"])
            self.assertEqual(m_sftp.call_count, 1)

        # Case 2: User lands in Synology's virtual SFTP root containing /git_repos and /home
        def fake_virtual_sftp(_cfg, lines):
            if lines[0] == 'cd "/"':
                return (0, SAMPLE_VIRTUAL_ROOT_LS, "")
            if lines[0] == 'cd "/git_repos"':
                return (0, SAMPLE_CHROOTED_LS, "")
            raise AssertionError(f"Unexpected batch: {lines}")

        with mock.patch.object(git_repo_tool, "run_sftp_batch", side_effect=fake_virtual_sftp):
            sftp_dir, repos = git_repo_tool.resolve_sftp_repo_dir(self.cfg)
            self.assertEqual(sftp_dir, "/git_repos")
            self.assertEqual(repos, ["media-deck.git", "PortfolioApp"])

    def test_explicit_root_aborts_if_unchrooted_virtual_root_detected(self):
        explicit_root_cfg = NasGitConfig(
            ssh_host="nas-git-alias",
            volume_path="/volume1/git_repos",
            sftp_dir="/",
        )
        with mock.patch.object(
            git_repo_tool, "run_sftp_batch", return_value=(0, SAMPLE_VIRTUAL_ROOT_LS, "")
        ):
            with self.assertRaises(GitRepoToolError) as ctx:
                git_repo_tool.resolve_sftp_repo_dir(explicit_root_cfg)
            self.assertIn("unchrooted virtual root", str(ctx.exception))

    def test_collision_detection_blocks_case_and_dot_git_variants(self):
        with mock.patch.object(
            git_repo_tool, "run_sftp_batch", return_value=(0, SAMPLE_CHROOTED_LS, "")
        ):
            for duplicate in ("PortfolioApp", "portfolioapp", "portfolioapp.git", "media-deck", "MEDIA-DECK.GIT"):
                with self.subTest(duplicate=duplicate):
                    with self.assertRaises(GitRepoToolError) as ctx:
                        git_repo_tool.create_repository(
                            self.cfg,
                            raw_name=duplicate,
                            verify=False,
                        )
                    self.assertIn("already exists", str(ctx.exception))

    def test_end_to_end_simulated_sftp_upload_produces_valid_cloneable_bare_repo(self):
        fake_nas_share = self.tmp_path / "nas_git_repos"
        fake_nas_share.mkdir()

        def simulate_sftp(_cfg, batch_lines):
            if batch_lines == ['cd "/"', "ls -lan"]:
                return (0, "sftp> ls -lan\ndrwxrwxrwx 1 1028 100 64 Dec 12 14:00 .\n", "")

            for line in batch_lines:
                if line.startswith('mkdir "'):
                    rel = line[len('mkdir "') : -1].lstrip("/")
                    target = fake_nas_share / rel
                    if target.exists():
                        return (1, "", f"Couldn't create directory: Failure ({rel} exists)")
                    target.mkdir(parents=False)
                elif line.startswith('put "'):
                    parts = line[len("put ") :].split('" "')
                    local_src = Path(parts[0].lstrip('"'))
                    remote_dst = fake_nas_share / parts[1].rstrip('"').lstrip("/")
                    shutil.copyfile(local_src, remote_dst)
                else:
                    raise AssertionError(f"Unexpected SFTP command: {line}")
            return (0, "", "")

        local_work_init = self.tmp_path / "local_seed"
        with mock.patch.object(git_repo_tool, "run_sftp_batch", side_effect=simulate_sftp):
            res = git_repo_tool.create_repository(
                self.cfg,
                raw_name="homelab-widget",
                default_branch="main",
                description="Widget service repository",
                init_local=local_work_init,
                verify=False,
            )

        self.assertEqual(res["status"], "created")
        self.assertEqual(res["remote_url"], "ssh://nas-git-alias/volume1/git_repos/homelab-widget")

        uploaded_bare = fake_nas_share / "homelab-widget"
        self.assertTrue((uploaded_bare / "HEAD").is_file())
        self.assertFalse((uploaded_bare / "hooks").exists(), "No executable hooks should be uploaded")
        self.assertEqual(
            (uploaded_bare / "description").read_text(encoding="utf-8").strip(),
            "Widget service repository",
        )

        # Verify local_work_init had `origin` wired cleanly and will refuse conflicting re-wiring
        origin_out = subprocess.check_output(
            ["git", "-C", str(local_work_init), "remote", "get-url", "origin"], text=True
        ).strip()
        self.assertEqual(origin_out, "ssh://nas-git-alias/volume1/git_repos/homelab-widget")
        with self.assertRaises(GitRepoToolError):
            git_repo_tool.attach_local_directory(
                local_work_init, "ssh://nas-git-alias/volume1/git_repos/other-repo", "main"
            )

        # Verify the uploaded bare repository works with real `git clone` and `git push`
        clone_dir = self.tmp_path / "cloned_work"
        subprocess.run(["git", "clone", str(uploaded_bare), str(clone_dir)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(clone_dir), "config", "user.email", "ci@example.org"], check=True)
        subprocess.run(["git", "-C", str(clone_dir), "config", "user.name", "CI"], check=True)
        (clone_dir / "app.py").write_text("print('ok')\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(clone_dir), "add", "app.py"], check=True)
        subprocess.run(["git", "-C", str(clone_dir), "commit", "-m", "initial commit"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(clone_dir), "push", "-u", "origin", "main"], check=True, capture_output=True)

        head_log = subprocess.check_output(
            ["git", "-C", str(uploaded_bare), "log", "--oneline", "-1"], text=True
        ).strip()
        self.assertIn("initial commit", head_log)

    def test_parse_env_file_and_cli_json_list(self):
        env_file = self.tmp_path / "settings.env"
        env_file.write_text(
            'NAS_GIT_SSH_HOST="nas.example"\n'
            'NAS_GIT_SSH_USER="git-bot"\n'
            'NAS_GIT_SSH_PORT="2222"\n'
            'NAS_GIT_VOLUME_PATH="/volume1/git_repos"\n'
            'NAS_GIT_SFTP_DIR="auto"\n',
            encoding="utf-8",
        )
        cfg = git_repo_tool.load_config(env_file)
        self.assertEqual(cfg.ssh_host, "nas.example")
        self.assertEqual(cfg.ssh_user, "git-bot")
        self.assertEqual(cfg.ssh_port, 2222)
        self.assertEqual(
            cfg.build_remote_url("demo"),
            "ssh://git-bot@nas.example:2222/volume1/git_repos/demo",
        )

        with mock.patch.object(
            git_repo_tool, "run_sftp_batch", return_value=(0, SAMPLE_CHROOTED_LS, "")
        ):
            import io
            from contextlib import redirect_stdout

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = git_repo_tool.main(["--config", str(env_file), "list", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["count"], 2)
            self.assertEqual(payload["repositories"][0]["name"], "media-deck.git")


if __name__ == "__main__":
    unittest.main()
