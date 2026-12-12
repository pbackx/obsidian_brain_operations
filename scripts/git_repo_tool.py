#!/usr/bin/env python3
"""
git_repo_tool.py - Safe private Git repository manager for the autonomous agent.

Provides a strictly scoped CLI (`list` and `create` only — never delete or overwrite)
to manage bare Git repositories on a private Synology NAS (DSM 7 Git Server).

How it works under the hood:
- Synology DSM 7 Git Server restricts non-admin Git users to a hardened `git-shell`
  that allows `git clone/fetch/pull/push` but blocks interactive SSH commands and
  `~/git-shell-commands`.
- This script encapsulates repository listing and bare repository initialization over
  non-interactive SFTP (`BatchMode=yes`), using a hook-free bare Git skeleton
  (`git init --bare --template=`) and verifying the created repository via `git ls-remote`.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")

IGNORED_NAS_DIRS = {
    ".",
    "..",
    "@eaDir",
    "@tmp",
    "#recycle",
    "lost+found",
}
RESERVED_REPO_NAMES_LOWER = {
    "eadir",
    "@eadir",
    "@tmp",
    "#recycle",
    "recycle",
    "home",
    "homes",
    "lost+found",
}


class GitRepoToolError(RuntimeError):
    """Raised on validation, configuration, collision, or transport errors."""


@dataclass(frozen=True)
class NasGitConfig:
    ssh_host: str
    ssh_user: str = ""
    ssh_key: str = ""
    ssh_port: int = 22
    volume_path: str = "/volume1/git_repos"
    sftp_dir: str = "auto"
    remote_base: str = ""
    timeout_seconds: int = 30

    @property
    def share_name(self) -> str:
        cleaned = self.volume_path.strip().rstrip("/")
        name = posixpath.basename(cleaned)
        if not name or name == "/":
            raise GitRepoToolError(f"Invalid NAS_GIT_VOLUME_PATH: {self.volume_path!r}")
        return name

    def ssh_target(self) -> str:
        if not self.ssh_host:
            raise GitRepoToolError(
                "NAS_GIT_SSH_HOST is not configured. Set it in config/settings.env "
                "(e.g. your ~/.ssh/config host alias or NAS hostname)."
            )
        if self.ssh_user and "@" not in self.ssh_host:
            return f"{self.ssh_user}@{self.ssh_host}"
        return self.ssh_host

    def build_remote_url(self, repo_dir_name: str) -> str:
        if self.remote_base:
            base = self.remote_base.rstrip("/")
            return f"{base}/{repo_dir_name}"

        host_part = self.ssh_host
        if self.ssh_user and "@" not in host_part:
            host_part = f"{self.ssh_user}@{host_part}"
        if self.ssh_port and self.ssh_port != 22:
            host_part = f"{host_part}:{self.ssh_port}"

        vol = "/" + self.volume_path.strip("/")
        return f"ssh://{host_part}{vol}/{repo_dir_name}"


def parse_env_file(config_path: Path) -> Dict[str, str]:
    """Lightweight parser for simple KEY=VALUE lines in config/settings.env."""
    values: Dict[str, str] = {}
    if not config_path.is_file():
        return values

    env_context = dict(os.environ)
    for raw_line in config_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        val = raw_val.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            quote = val[0]
            val = val[1:-1]
            if quote == '"':
                val = _expand_vars(val, {**env_context, **values})
        else:
            # Strip trailing inline comments for unquoted values
            if " #" in val:
                val = val.split(" #", 1)[0].rstrip()
            val = _expand_vars(val, {**env_context, **values})
        values[key] = val
    return values


def _expand_vars(text: str, mapping: Dict[str, str]) -> str:
    def repl(match: re.Match[str]) -> str:
        var_name = match.group(1) or match.group(2) or ""
        return mapping.get(var_name, os.environ.get(var_name, ""))

    return re.sub(r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})", repl, text)


def load_config(config_file: Optional[Path] = None) -> NasGitConfig:
    default_cfg = Path(__file__).resolve().parent.parent / "config" / "settings.env"
    cfg_path = config_file or Path(os.environ.get("BRAIN_OPS_CONFIG_FILE", str(default_cfg)))
    file_vars = parse_env_file(cfg_path)

    def get_setting(name: str, default: str = "") -> str:
        if name in os.environ and os.environ[name] != "":
            return os.environ[name]
        return file_vars.get(name, default)

    port_raw = get_setting("NAS_GIT_SSH_PORT", "22").strip() or "22"
    if not port_raw.isdigit() or not (1 <= int(port_raw) <= 65535):
        raise GitRepoToolError(f"Invalid NAS_GIT_SSH_PORT: {port_raw!r}")

    key_raw = get_setting("NAS_GIT_SSH_KEY", "").strip()
    key_expanded = str(Path(key_raw).expanduser()) if key_raw else ""

    timeout_raw = get_setting("NAS_GIT_TIMEOUT", "30").strip() or "30"
    if not timeout_raw.isdigit() or int(timeout_raw) < 5:
        raise GitRepoToolError(f"Invalid NAS_GIT_TIMEOUT: {timeout_raw!r}")

    return NasGitConfig(
        ssh_host=get_setting("NAS_GIT_SSH_HOST", "").strip(),
        ssh_user=get_setting("NAS_GIT_SSH_USER", "").strip(),
        ssh_key=key_expanded,
        ssh_port=int(port_raw),
        volume_path=get_setting("NAS_GIT_VOLUME_PATH", "/volume1/git_repos").strip() or "/volume1/git_repos",
        sftp_dir=get_setting("NAS_GIT_SFTP_DIR", "auto").strip() or "auto",
        remote_base=get_setting("NAS_GIT_REMOTE_BASE", "").strip(),
        timeout_seconds=int(timeout_raw),
    )


def validate_repo_name(raw_name: str, share_name: str = "git_repos") -> str:
    """Strictly validate a repository directory name to prevent path traversal or reserved collisions."""
    name = raw_name.strip()
    if not name:
        raise GitRepoToolError("Repository name cannot be empty.")
    if "/" in name or "\\" in name or ".." in name:
        raise GitRepoToolError(
            f"Invalid repository name {raw_name!r}: slashes and '..' are forbidden."
        )
    if name.endswith("."):
        raise GitRepoToolError(f"Invalid repository name {raw_name!r}: cannot end with a dot.")
    if not REPO_NAME_RE.match(name):
        raise GitRepoToolError(
            f"Invalid repository name {raw_name!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,99}}$."
        )

    stem_lower = repo_canonical_stem(name)
    if name.lower() in RESERVED_REPO_NAMES_LOWER or stem_lower in RESERVED_REPO_NAMES_LOWER:
        raise GitRepoToolError(f"Repository name {raw_name!r} is reserved.")
    if stem_lower == share_name.lower():
        raise GitRepoToolError(
            f"Repository name {raw_name!r} cannot match the shared folder name {share_name!r}."
        )
    return name


def validate_branch_name(branch: str) -> str:
    cleaned = branch.strip()
    if (
        not cleaned
        or ".." in cleaned
        or cleaned.startswith("/")
        or cleaned.endswith("/")
        or "//" in cleaned
        or cleaned.endswith(".lock")
        or not BRANCH_NAME_RE.match(cleaned)
    ):
        raise GitRepoToolError(f"Invalid default branch name: {branch!r}")
    return cleaned


def repo_canonical_stem(name: str) -> str:
    """Normalize 'MyRepo.git' and 'myrepo' to the same lowercase stem 'myrepo' for collision detection."""
    lower = name.strip().lower()
    if lower.endswith(".git") and len(lower) > 4:
        return lower[:-4]
    return lower


def validate_sftp_posix_path(path: str) -> str:
    cleaned = path.strip()
    if not cleaned:
        raise GitRepoToolError("SFTP directory path cannot be empty.")
    if any(ch in cleaned for ch in ('"', "\n", "\r", "\x00")):
        raise GitRepoToolError(f"Unsafe characters in SFTP path: {path!r}")
    norm = posixpath.normpath(cleaned)
    if not norm.startswith("/"):
        norm = "/" + norm
    return norm


def sftp_quote(path: str) -> str:
    if any(ch in path for ch in ('"', "\n", "\r", "\x00", "\\")):
        raise GitRepoToolError(f"Refusing to encode unsafe SFTP path: {path!r}")
    return f'"{path}"'


def build_sftp_command(cfg: NasGitConfig) -> List[str]:
    cmd = [
        "sftp",
        "-b",
        "-",
        "-P",
        str(cfg.ssh_port),
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={min(cfg.timeout_seconds, 15)}",
    ]
    if cfg.ssh_key:
        key_path = Path(cfg.ssh_key).expanduser()
        if not key_path.is_file():
            raise GitRepoToolError(f"Configured SSH private key does not exist: {key_path}")
        cmd.extend(["-i", str(key_path), "-o", "IdentitiesOnly=yes"])
    cmd.append(cfg.ssh_target())
    return cmd


def run_sftp_batch(cfg: NasGitConfig, batch_lines: Sequence[str]) -> Tuple[int, str, str]:
    """Execute a sequence of SFTP batch commands in a single non-interactive session."""
    cmd = build_sftp_command(cfg)
    batch_payload = "\n".join(batch_lines) + "\n"
    try:
        proc = subprocess.run(
            cmd,
            input=batch_payload,
            text=True,
            capture_output=True,
            timeout=cfg.timeout_seconds,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GitRepoToolError("'sftp' binary not found on system PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitRepoToolError(
            f"SFTP connection to {cfg.ssh_target()} timed out after {cfg.timeout_seconds}s."
        ) from exc
    return proc.returncode, proc.stdout, proc.stderr


def parse_sftp_ls_la(stdout: str) -> List[Tuple[str, bool]]:
    """
    Parse OpenSSH `sftp` `ls -la` output into a list of (entry_name, is_dir).

    Handles standard POSIX long-listing lines such as:
      drwxrwxrwx    1 ai-git   users         132 Nov 10 03:15 tubedeck
      -rw-rw-rw-    1 ai-git   users          23 Nov 10 03:15 HEAD
    """
    entries: List[Tuple[str, bool]] = []
    line_re = re.compile(
        r"^([d\-lcbps][rwxstST\-]{9}[+@.]?)\s+"
        r"(?:\d+|\?)\s+"
        r"\S+\s+"
        r"\S+\s+"
        r"\d+\s+"
        r"[A-Za-z]{3}\s+"
        r"\d{1,2}\s+"
        r"\S+\s+"
        r"(.+)$"
    )
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("sftp>"):
            continue
        match = line_re.match(line)
        if not match:
            continue
        mode, name = match.group(1), match.group(2).strip()
        # Strip any path prefix if sftp echoed full path
        if "/" in name:
            name = posixpath.basename(name.rstrip("/"))
        if not name or name in (".", ".."):
            continue
        entries.append((name, mode.startswith("d")))
    return entries


def resolve_sftp_repo_dir(cfg: NasGitConfig) -> Tuple[str, List[str]]:
    """
    Resolve the SFTP directory containing Git repositories and return (sftp_dir, existing_repo_dirs).

    Supports:
    - NAS_GIT_SFTP_DIR="auto": detects whether the user is SFTP-chrooted directly into the
      Git shared folder (`/`) or placed in Synology's default virtual root (`/<share_name>`).
    - Explicit NAS_GIT_SFTP_DIR (e.g. "/" or "/git_repos"), with a safety check preventing
      accidental writes to an unchrooted DSM virtual root.
    """
    share = cfg.share_name

    if cfg.sftp_dir.lower() == "auto":
        rc, out, err = run_sftp_batch(cfg, ['cd "/"', "ls -lan"])
        if rc != 0:
            raise GitRepoToolError(_format_sftp_failure("Failed to list SFTP root '/'", err, out))

        root_entries = parse_sftp_ls_la(out)
        root_dirs = {name for name, is_dir in root_entries if is_dir}

        if share in root_dirs:
            # Verify whether /<share> is the shared folder (no HEAD file) rather than a bare repo
            share_path = f"/{share}"
            rc_sub, out_sub, err_sub = run_sftp_batch(cfg, [f"cd {sftp_quote(share_path)}", "ls -lan"])
            if rc_sub == 0:
                sub_entries = parse_sftp_ls_la(out_sub)
                sub_files = {name for name, is_dir in sub_entries if not is_dir}
                if "HEAD" not in sub_files:
                    repos = _filter_repo_dirs(sub_entries)
                    return share_path, repos

        return "/", _filter_repo_dirs(root_entries)

    target_dir = validate_sftp_posix_path(cfg.sftp_dir)
    rc, out, err = run_sftp_batch(cfg, [f"cd {sftp_quote(target_dir)}", "ls -lan"])
    if rc != 0:
        raise GitRepoToolError(
            _format_sftp_failure(f"Failed to access SFTP directory {target_dir!r}", err, out)
        )

    entries = parse_sftp_ls_la(out)
    dirs = {name for name, is_dir in entries if is_dir}
    if target_dir == "/" and share in dirs and "home" in dirs:
        raise GitRepoToolError(
            f"Safety check failed: SFTP '/' appears to be Synology's unchrooted virtual root "
            f"(found both '/{share}' and '/home'). Either jail the SFTP user to '{share}' in DSM "
            f"(Control Panel -> File Services -> FTP -> Advanced Settings -> Change user root directories), "
            f"or set NAS_GIT_SFTP_DIR='/{share}' (or 'auto')."
        )
    return target_dir, _filter_repo_dirs(entries)


def _filter_repo_dirs(entries: Sequence[Tuple[str, bool]]) -> List[str]:
    repos = [
        name
        for name, is_dir in entries
        if is_dir and name not in IGNORED_NAS_DIRS and not name.startswith(".")
    ]
    return sorted(repos, key=lambda s: s.lower())


def _format_sftp_failure(prefix: str, stderr: str, stdout: str) -> str:
    detail = (stderr.strip() or stdout.strip() or "unknown SFTP error").splitlines()[-1]
    hint = ""
    lowered = f"{stderr}\n{stdout}".lower()
    if "subsystem request failed" in lowered or "connection closed" in lowered or "permission denied" in lowered:
        hint = (
            " (Verify on Synology DSM that SFTP is enabled under Control Panel -> File Services -> FTP -> SFTP, "
            "and that the 'ai-git' user has FTP = Allow under Control Panel -> User & Group -> Applications "
            "plus Read/Write permission on the Git shared folder.)"
        )
    return f"{prefix}: {detail}{hint}"


def list_repositories(cfg: NasGitConfig) -> Dict[str, object]:
    sftp_dir, repo_names = resolve_sftp_repo_dir(cfg)
    items = [
        {
            "name": name,
            "remote_url": cfg.build_remote_url(name),
        }
        for name in repo_names
    ]
    return {
        "host": cfg.ssh_host,
        "volume_path": cfg.volume_path,
        "sftp_dir": sftp_dir,
        "count": len(items),
        "repositories": items,
    }


def init_local_bare_skeleton(
    dest_dir: Path,
    default_branch: str = "main",
    description: str = "",
) -> None:
    """Create a minimal, hook-free bare Git repository in dest_dir."""
    cmd = [
        "git",
        "init",
        "--bare",
        "--template=",
        f"--initial-branch={default_branch}",
        str(dest_dir),
    ]
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        raise GitRepoToolError(
            f"Local 'git init --bare' failed: {proc.stderr.strip() or proc.stdout.strip()}"
        )

    # Extra defense-in-depth: ensure no hooks directory or executable scripts exist
    hooks_dir = dest_dir / "hooks"
    if hooks_dir.exists():
        raise GitRepoToolError("Unexpected hooks directory present in bare skeleton.")

    if description.strip():
        clean_desc = description.strip().replace("\r", " ").replace("\n", " ")
        (dest_dir / "description").write_text(clean_desc + "\n", encoding="utf-8")


def build_upload_batch(local_bare_dir: Path, remote_parent_dir: str, repo_name: str) -> List[str]:
    """
    Build deterministic, fail-fast SFTP batch commands to create and populate a bare repository.

    Every command omits the leading '-' so OpenSSH `sftp -b` aborts immediately on any error
    (including atomic `mkdir` failure if the target directory already exists on the NAS).
    """
    parent_norm = validate_sftp_posix_path(remote_parent_dir)
    remote_repo_root = posixpath.join(parent_norm, repo_name)

    lines: List[str] = [f"mkdir {sftp_quote(remote_repo_root)}"]

    rel_dirs: List[Path] = []
    rel_files: List[Path] = []
    for root, dirs, files in os.walk(local_bare_dir):
        dirs.sort()
        files.sort()
        rel_root = Path(root).relative_to(local_bare_dir)
        for d in dirs:
            rel_dirs.append(rel_root / d)
        for f in files:
            rel_files.append(rel_root / f)

    for rel_d in rel_dirs:
        remote_sub = posixpath.join(remote_repo_root, rel_d.as_posix())
        lines.append(f"mkdir {sftp_quote(remote_sub)}")

    for rel_f in rel_files:
        local_file = local_bare_dir / rel_f
        remote_file = posixpath.join(remote_repo_root, rel_f.as_posix())
        lines.append(f"put {sftp_quote(str(local_file))} {sftp_quote(remote_file)}")

    return lines


def verify_remote_git_access(cfg: NasGitConfig, remote_url: str) -> None:
    """Verify via `git ls-remote` that Synology Git Server (`git-shell`) serves the new repository."""
    env = dict(os.environ)
    ssh_parts = [
        "ssh",
        "-p",
        str(cfg.ssh_port),
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={min(cfg.timeout_seconds, 15)}",
    ]
    if cfg.ssh_key:
        ssh_parts.extend(["-i", cfg.ssh_key, "-o", "IdentitiesOnly=yes"])
    env["GIT_SSH_COMMAND"] = " ".join(shlex.quote(p) for p in ssh_parts)

    try:
        proc = subprocess.run(
            ["git", "ls-remote", remote_url],
            text=True,
            capture_output=True,
            timeout=cfg.timeout_seconds,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitRepoToolError(f"'git ls-remote {remote_url}' timed out.") from exc

    if proc.returncode != 0:
        raise GitRepoToolError(
            f"Repository files were uploaded, but 'git ls-remote {remote_url}' failed: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )


def attach_local_directory(local_dir: Path, remote_url: str, default_branch: str) -> str:
    """Optionally initialize a local working directory and add `origin` pointing to `remote_url`."""
    target = local_dir.expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)

    git_dir = target / ".git"
    if not git_dir.exists():
        proc = subprocess.run(
            ["git", "init", f"--initial-branch={default_branch}", str(target)],
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise GitRepoToolError(
                f"Failed to initialize local repo at {target}: {proc.stderr.strip()}"
            )

    remotes_proc = subprocess.run(
        ["git", "-C", str(target), "remote", "get-url", "origin"],
        text=True,
        capture_output=True,
        check=False,
    )
    if remotes_proc.returncode == 0:
        existing_url = remotes_proc.stdout.strip()
        if existing_url != remote_url:
            raise GitRepoToolError(
                f"Local repository at {target} already has remote 'origin' set to {existing_url!r}; "
                f"refusing to overwrite it."
            )
        return str(target)

    add_proc = subprocess.run(
        ["git", "-C", str(target), "remote", "add", "origin", remote_url],
        text=True,
        capture_output=True,
        check=False,
    )
    if add_proc.returncode != 0:
        raise GitRepoToolError(
            f"Failed to set 'origin' on {target}: {add_proc.stderr.strip()}"
        )
    return str(target)


def create_repository(
    cfg: NasGitConfig,
    raw_name: str,
    default_branch: str = "main",
    description: str = "",
    init_local: Optional[Path] = None,
    verify: bool = True,
    dry_run: bool = False,
) -> Dict[str, object]:
    repo_name = validate_repo_name(raw_name, share_name=cfg.share_name)
    branch = validate_branch_name(default_branch)

    sftp_dir, existing_repos = resolve_sftp_repo_dir(cfg)
    requested_stem = repo_canonical_stem(repo_name)
    for existing in existing_repos:
        if existing.lower() == repo_name.lower() or repo_canonical_stem(existing) == requested_stem:
            raise GitRepoToolError(
                f"Repository already exists on NAS as {existing!r} "
                f"({cfg.build_remote_url(existing)}). Refusing to overwrite."
            )

    remote_url = cfg.build_remote_url(repo_name)

    with tempfile.TemporaryDirectory(prefix="nas_git_bare_") as tmp_str:
        bare_dir = Path(tmp_str) / repo_name
        init_local_bare_skeleton(bare_dir, default_branch=branch, description=description)
        batch_lines = build_upload_batch(bare_dir, sftp_dir, repo_name)

        if dry_run:
            return {
                "status": "dry-run",
                "name": repo_name,
                "default_branch": branch,
                "sftp_dir": sftp_dir,
                "remote_url": remote_url,
                "sftp_operations": len(batch_lines),
            }

        rc, out, err = run_sftp_batch(cfg, batch_lines)
        if rc != 0:
            raise GitRepoToolError(
                _format_sftp_failure(f"Failed to upload bare repository {repo_name!r}", err, out)
            )

    if verify:
        verify_remote_git_access(cfg, remote_url)

    initialized_local_path: Optional[str] = None
    if init_local is not None:
        initialized_local_path = attach_local_directory(init_local, remote_url, branch)

    result: Dict[str, object] = {
        "status": "created",
        "name": repo_name,
        "default_branch": branch,
        "sftp_dir": sftp_dir,
        "remote_url": remote_url,
        "verified": verify,
    }
    if initialized_local_path:
        result["local_path"] = initialized_local_path
    return result


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="List or create private bare Git repositories on the Synology NAS."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Optional path to settings.env (defaults to config/settings.env).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    list_p = sub.add_parser("list", help="List existing repositories on the NAS.")
    list_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    create_p = sub.add_parser(
        "create",
        help="Create a new bare Git repository on the NAS (never overwrites existing repositories).",
    )
    create_p.add_argument(
        "name",
        help="Repository name (letters, digits, '.', '_', '-'; e.g. 'my-project').",
    )
    create_p.add_argument(
        "--default-branch",
        default="main",
        help="Initial HEAD branch name (default: main).",
    )
    create_p.add_argument(
        "--description",
        default="",
        help="Optional one-line Git repository description.",
    )
    create_p.add_argument(
        "--init-local",
        type=Path,
        default=None,
        help="Optional local project directory to 'git init' and wire 'origin' to the new NAS remote.",
    )
    create_p.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip post-upload 'git ls-remote' check.",
    )
    create_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Check NAS collisions and build upload plan without writing to the NAS.",
    )
    create_p.add_argument("--json", action="store_true", help="Emit JSON output.")

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
        if args.command == "list":
            res = list_repositories(cfg)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                repos = res["repositories"]
                assert isinstance(repos, list)
                print(f"Repositories on {res['host']} ({res['volume_path']}, count={res['count']}):")
                if not repos:
                    print("  (none)")
                for item in repos:
                    assert isinstance(item, dict)
                    print(f"  - {item['name']}  ->  {item['remote_url']}")
            return 0

        if args.command == "create":
            res = create_repository(
                cfg=cfg,
                raw_name=args.name,
                default_branch=args.default_branch,
                description=args.description,
                init_local=args.init_local,
                verify=not args.no_verify,
                dry_run=args.dry_run,
            )
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                prefix = "[DRY-RUN] Would create" if args.dry_run else "Created"
                print(f"{prefix} private repository '{res['name']}':")
                print(f"  Remote URL:     {res['remote_url']}")
                print(f"  Default branch: {res['default_branch']}")
                if res.get("local_path"):
                    print(f"  Local repo:     {res['local_path']} (remote 'origin' configured)")
                else:
                    print(f"  Clone command:  git clone {res['remote_url']}")
            return 0

    except GitRepoToolError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
