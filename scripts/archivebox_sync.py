#!/usr/bin/env python3
"""
archivebox_sync.py - Outbound Obsidian Vault -> ArchiveBox anti-link-rot scanner & sync utility.

Features:
- Passively scans Markdown notes in the Obsidian vault (sorted newest-modified first so newly added
  links are always archived immediately on tonight's run).
- Strips fenced code blocks and inline code spans to avoid archiving CLI snippets or API placeholders.
- Skips RFC1918/loopback/link-local IPs (via stdlib `ipaddress`) and special-use local TLDs (`.arpa`, `.local`, etc.).
- Canonicalizes tracking query parameters (`si`, `utm_*`, `fbclid`, etc.) to prevent duplicate snapshots.
- Automatically emits canonical Git repository root URLs (`https://github.com/<owner>/<repo>`) alongside
  deep sub-page links (`/blob/...`, `/issues/...`, `/wiki/...`) so ArchiveBox's `git` plugin clones the repo.
- Classifies YouTube links into single videos (`ytdlp` MP4 backup enabled) vs. channel/playlist index pages
  (page snapshot only, preventing accidental multi-hundred-video channel downloads).
- Maintains an incremental local state ledger (`logs/archivebox_synced_urls.json`) and pushes new batches to
  ArchiveBox's v1 REST API (`POST /api/v1/cli/add`, `bg=True`).
- Never deletes snapshots; instead reconciles removed vault links by adding the `obsidian-removed` tag in
  ArchiveBox (and removing that tag again if a previously removed URL reappears in Obsidian).
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

DEFAULT_EXCLUDE_DIRS = {
    ".obsidian",
    ".git",
    ".trash",
    "Brain_Operations",
    "Templates",
    "node_modules",
    ".agents",
}
DEFAULT_EXCLUDE_PREFIXES = (
    "Fitness and Sports/Biohacker Summits/",
)

LOCAL_DOMAIN_SUFFIXES = (
    ".arpa",
    ".local",
    ".localhost",
    ".internal",
    ".lan",
    ".invalid",
    ".test",
    ".example",
)
PLACEHOLDER_HOSTS = {
    "localhost",
    "example.com",
    "www.example.com",
    "example.org",
    "www.example.org",
    "example.net",
    "www.example.net",
}
NON_ARCHIVE_HOSTS = {
    "api.github.com",
    "api.openai.com",
    "openrouter.ai",
    "pypi.org",
    "registry.npmjs.org",
}

GIT_HOSTS = {"github.com", "www.github.com", "gitlab.com", "www.gitlab.com", "codeberg.org", "www.codeberg.org"}
GIT_RESERVED_OWNERS = {
    "about",
    "account",
    "Admin",
    "admin",
    "apps",
    "blog",
    "collections",
    "contact",
    "customer-stories",
    "dashboard",
    "enterprise",
    "events",
    "explore",
    "features",
    "gist",
    "global",
    "help",
    "issues",
    "join",
    "login",
    "logout",
    "marketplace",
    "new",
    "notifications",
    "orgs",
    "pricing",
    "pulls",
    "readme",
    "search",
    "security",
    "session",
    "settings",
    "signup",
    "site",
    "sponsors",
    " team",
    "team",
    "topics",
    "trending",
    "users",
    "watching",
}

TRACKING_QUERY_PARAMS = {
    "si",
    "pp",
    "feature",
    "fbclid",
    "gclid",
    "igshid",
    "mc_cid",
    "mc_eid",
    "ref_src",
    "ref_url",
    "s",
    "spm",
}

FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
URL_CANDIDATE_RE = re.compile(r"https?://[^\s<>\"'`\[\]]+")

# Plugins used when snapshotting a YouTube channel/playlist overview page without downloading every video
PAGE_ONLY_PLUGINS = "title,favicon,headers,singlefile,pdf,screenshot,dom,readability"
REMOVED_TAG = "obsidian-removed"
SAFETY_MIN_SYNCED_FOR_FULL_WIPE_GUARD = 20


def strip_code_blocks(markdown_text: str) -> str:
    text = FENCED_CODE_RE.sub(" ", markdown_text)
    text = INLINE_CODE_RE.sub(" ", text)
    return text


def clean_markdown_url(raw_url: str) -> str:
    """
    Trims trailing Markdown punctuation and unbalanced closing parentheses
    while preserving valid Wikipedia-style balanced parentheses like `Foo_(bar)`.
    """
    url = raw_url.strip()
    while url:
        if url[-1] in ".,;:!?*\\'\"":
            url = url[:-1]
            continue
        if url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
            continue
        break
    return url


def is_private_or_placeholder_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return True
    if host in PLACEHOLDER_HOSTS or host in NON_ARCHIVE_HOSTS:
        return True
    if host.endswith(LOCAL_DOMAIN_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        pass
    if "." not in host:
        return True
    return False


def canonicalize_url(raw_url: str) -> Optional[str]:
    url = clean_markdown_url(raw_url)
    if not url or any(tok in url for tok in ("<", ">", "{", "}", "...")):
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None

    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    hostname = (parsed.hostname or "").lower()
    if is_private_or_placeholder_host(hostname):
        return None

    # Normalize YouTube short links `youtu.be/<id>` -> `https://www.youtube.com/watch?v=<id>`
    # so identical videos pasted in short vs long form deduplicate cleanly.
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc
    path = parsed.path or ""
    query = parsed.query

    if hostname == "youtu.be":
        vid = path.strip("/").split("/")[0]
        if vid:
            extra_q = [
                (k, v)
                for k, v in urllib.parse.parse_qsl(query, keep_blank_values=False)
                if k.lower() not in TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_") and k != "v"
            ]
            new_q = [("v", vid)] + extra_q
            return urllib.parse.urlunsplit(("https", "www.youtube.com", "/watch", urllib.parse.urlencode(new_q), ""))

    # Strip ephemeral tracking query params while preserving meaningful params (like ?v=, ?id=, ?t=, ?page=)
    if query:
        q_pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
        filtered = [
            (k, v)
            for k, v in q_pairs
            if k.lower() not in TRACKING_QUERY_PARAMS and not k.lower().startswith("utm_")
        ]
        query = urllib.parse.urlencode(filtered, doseq=True)

    # Drop URL fragment (#section) so multiple anchors to the same page archive once
    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def classify_url(url: str) -> str:
    """
    Returns one of:
      - 'youtube-video'
      - 'youtube-collection' (channel / user / playlist overview)
      - 'git-repo'
      - 'web'
    """
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""

    if host == "youtu.be" or host.endswith(".youtube.com") or host == "youtube.com":
        if host == "youtu.be" or path.startswith(("/watch", "/shorts/", "/live/", "/embed/", "/clip/")):
            return "youtube-video"
        if path.startswith(("/playlist", "/@", "/c/", "/channel/", "/user/")):
            return "youtube-collection"
        return "youtube-collection"

    if host in GIT_HOSTS:
        segments = [s for s in path.split("/") if s]
        if len(segments) == 2 and segments[0] not in GIT_RESERVED_OWNERS:
            return "git-repo"

    return "web"


def derive_git_repo_root(url: str) -> Optional[str]:
    """
    If `url` points inside a GitHub/GitLab/Codeberg repository (e.g. `/blob/main/README.md`,
    `/wiki/...`, `/issues/12`, or `.git`), returns the canonical `https://<host>/<owner>/<repo>`
    root URL so ArchiveBox's `git` extractor also clones the repository.
    """
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host not in GIT_HOSTS:
        return None
    canon_host = host.removeprefix("www.")
    segments = [s for s in (parsed.path or "").split("/") if s]
    if len(segments) < 2:
        return None
    owner, repo = segments[0], segments[1]
    if owner in GIT_RESERVED_OWNERS:
        return None
    repo_clean = repo.removesuffix(".git")
    if not repo_clean:
        return None
    root = f"https://{canon_host}/{owner}/{repo_clean}"
    return root if root != url else None


def sanitize_tag(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.:-]+", "-", raw.strip()).strip("-")
    return cleaned[:48] if cleaned else "general"


def scan_vault_links(
    vault_dir: Path,
    exclude_dirs: Optional[Set[str]] = None,
    exclude_prefixes: Iterable[str] = DEFAULT_EXCLUDE_PREFIXES,
) -> List[Dict[str, Any]]:
    """
    Scans Markdown files in `vault_dir` (ordered by modification time descending so newest notes
    are queued first) and returns deduplicated link records.
    """
    excl_dirs = exclude_dirs if exclude_dirs is not None else DEFAULT_EXCLUDE_DIRS
    prefixes = tuple(exclude_prefixes)

    md_files: List[Tuple[float, Path, str]] = []
    for path in vault_dir.rglob("*.md"):
        rel = path.relative_to(vault_dir).as_posix()
        parts = rel.split("/")
        if any(part in excl_dirs for part in parts[:-1]):
            continue
        if prefixes and rel.startswith(prefixes):
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        md_files.append((mtime, path, rel))

    # Newest modified notes first!
    md_files.sort(key=lambda item: (-item[0], item[2]))

    records: Dict[str, Dict[str, Any]] = {}

    def register(url: str, rel_note: str, top_folder: str, derived_from: Optional[str] = None) -> None:
        kind = classify_url(url)
        folder_tag = f"vault-{sanitize_tag(top_folder.lower())}"
        tags = {"obsidian", folder_tag}
        if kind == "youtube-video":
            tags.add("youtube")
        elif kind == "youtube-collection":
            tags.add("youtube-channel")
        elif kind == "git-repo":
            tags.add("git-repo")

        if url not in records:
            records[url] = {
                "url": url,
                "kind": kind,
                "tags": sorted(tags),
                "source_note": rel_note,
                "derived_from": derived_from,
            }
        else:
            existing_tags = set(records[url]["tags"]) | tags
            records[url]["tags"] = sorted(existing_tags)

    for _, md_path, rel in md_files:
        top_folder = rel.split("/")[0] if "/" in rel else "root"
        try:
            raw_text = md_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        clean_text = strip_code_blocks(raw_text)
        for match in URL_CANDIDATE_RE.findall(clean_text):
            canon = canonicalize_url(match)
            if not canon:
                continue
            register(canon, rel, top_folder)
            repo_root = derive_git_repo_root(canon)
            if repo_root:
                register(repo_root, rel, top_folder, derived_from=canon)

    return list(records.values())


def load_state(state_file: Path) -> Dict[str, Any]:
    if not state_file.exists():
        return {"version": 1, "urls": {}}
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("urls"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "urls": {}}


def save_state(state_file: Path, state: Dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = state_file.with_suffix(".tmp")
    tmp_file.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    tmp_file.replace(state_file)


def discover_lxc_ip_from_proxmox(vmid: int) -> Optional[str]:
    """
    Optional resilience fallback: if ARCHIVEBOX_URL hostname/IP is unreachable (e.g. DHCP lease changed),
    queries the Proxmox API using PROXMOX_* environment variables to locate the container's live IPv4.
    """
    host = os.environ.get("PROXMOX_HOST")
    user = os.environ.get("PROXMOX_USER")
    token_id = os.environ.get("PROXMOX_TOKEN_ID")
    token_secret = os.environ.get("PROXMOX_TOKEN_SECRET")
    node = os.environ.get("PROXMOX_NODE", "proxmox")
    port = os.environ.get("PROXMOX_PORT", "8006")
    if not (host and user and token_id and token_secret):
        return None

    auth = f"{user}!{token_id}={token_secret}" if "!" not in token_id else f"{token_id}={token_secret}"
    url = f"https://{host}:{port}/api2/json/nodes/{node}/lxc/{vmid}/interfaces"
    ctx = ssl._create_unverified_context()
    req = urllib.request.Request(url, headers={"Authorization": f"PVEAPIToken={auth}"})
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=10) as resp:
            ifaces = json.loads(resp.read().decode("utf-8")).get("data", [])
            for iface in ifaces:
                if iface.get("name") == "eth0":
                    inet = iface.get("inet", "")
                    if inet and not inet.startswith("127."):
                        return inet.split("/")[0]
    except Exception:
        return None
    return None


def resolve_reachable_base_url(configured_url: str, proxmox_vmid: Optional[int] = None) -> str:
    base = configured_url.rstrip("/")
    try:
        req = urllib.request.Request(f"{base}/health/", method="GET")
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status < 500:
                return base
    except Exception:
        pass

    if proxmox_vmid:
        live_ip = discover_lxc_ip_from_proxmox(proxmox_vmid)
        if live_ip:
            parsed = urllib.parse.urlsplit(base)
            port_suffix = f":{parsed.port}" if parsed.port else ""
            fallback = f"{parsed.scheme or 'http'}://{live_ip}{port_suffix}"
            try:
                req = urllib.request.Request(f"{fallback}/health/", method="GET")
                with urllib.request.urlopen(req, timeout=5) as resp:
                    if resp.status < 500:
                        return fallback
            except Exception:
                pass
    return base


def submit_archivebox_add(
    base_url: str,
    api_key: str,
    urls: List[str],
    tags: List[str],
    plugins: str = "",
    timeout: int = 45,
) -> Dict[str, Any]:
    endpoint = f"{base_url.rstrip('/')}/api/v1/cli/add"
    payload = {
        "urls": urls,
        "tag": ",".join(tags),
        "depth": 0,
        "only_new": True,
        "plugins": plugins,
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-ArchiveBox-API-Key": api_key,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_snapshots_by_url(
    base_url: str,
    api_key: str,
    url: str,
    timeout: int = 30,
) -> List[Dict[str, Any]]:
    """
    Looks up existing ArchiveBox snapshots matching `url` via GET /api/v1/core/snapshots.
    Falls back to toggling a trailing slash only when an exact lookup returns nothing.
    """
    base = base_url.rstrip("/")

    def _query(candidate_url: str) -> List[Dict[str, Any]]:
        qs = urllib.parse.urlencode({"url": candidate_url, "limit": 50})
        endpoint = f"{base}/api/v1/core/snapshots?{qs}"
        req = urllib.request.Request(
            endpoint,
            method="GET",
            headers={
                "Accept": "application/json",
                "X-ArchiveBox-API-Key": api_key,
            },
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        items = data.get("items", []) if isinstance(data, dict) else []
        return [it for it in items if isinstance(it, dict) and it.get("url") == candidate_url]

    matches = _query(url)
    if matches:
        return matches

    alt_url = url.rstrip("/") if url.endswith("/") else f"{url}/"
    if alt_url != url:
        return _query(alt_url)
    return []


def update_snapshot_tag(
    base_url: str,
    api_key: str,
    snapshot_id: str,
    tag_name: str,
    action: str,
    timeout: int = 30,
) -> Dict[str, Any]:
    """
    Adds or removes `tag_name` on `snapshot_id` using ArchiveBox REST API v1.
    `action` must be 'add' or 'remove'. Removing a tag that does not exist (HTTP 404)
    is treated as an idempotent no-op.
    """
    if action == "add":
        path = "/api/v1/core/tags/add-to-snapshot/"
    elif action == "remove":
        path = "/api/v1/core/tags/remove-from-snapshot/"
    else:
        raise ValueError(f"Unsupported tag action: {action!r}")

    endpoint = f"{base_url.rstrip('/')}{path}"
    body = json.dumps({"snapshot_id": snapshot_id, "tag_name": tag_name}).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-ArchiveBox-API-Key": api_key,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        if action == "remove" and err.code == 404:
            return {"success": True, "already_absent": True, "tag_name": tag_name}
        raise


def _has_any_markdown_files(
    vault_dir: Path,
    exclude_dirs: Optional[Set[str]] = None,
    exclude_prefixes: Iterable[str] = DEFAULT_EXCLUDE_PREFIXES,
) -> bool:
    excl_dirs = exclude_dirs if exclude_dirs is not None else DEFAULT_EXCLUDE_DIRS
    prefixes = tuple(exclude_prefixes)
    for path in vault_dir.rglob("*.md"):
        rel = path.relative_to(vault_dir).as_posix()
        parts = rel.split("/")
        if any(part in excl_dirs for part in parts[:-1]):
            continue
        if prefixes and rel.startswith(prefixes):
            continue
        return True
    return False


def run_sync(
    vault_dir: Path,
    state_file: Path,
    base_url: str,
    api_key: str,
    limit: int = 100,
    chunk_size: int = 25,
    dry_run: bool = False,
    proxmox_vmid: Optional[int] = None,
    tag_removed: bool = True,
    removed_tag: str = REMOVED_TAG,
) -> Dict[str, Any]:
    all_records = scan_vault_links(vault_dir)
    current_urls = {rec["url"] for rec in all_records}
    state = load_state(state_file)
    synced_map: Dict[str, Any] = state.setdefault("urls", {})

    pending = [rec for rec in all_records if rec["url"] not in synced_map]
    selected = pending[:limit] if limit and limit > 0 else pending

    # Detect previously synced URLs removed from the vault (or restored back into it)
    removed_sync_skipped_reason: Optional[str] = None
    to_mark_removed: List[str] = []
    to_restore: List[str] = []
    removed_total_count = 0

    if tag_removed and synced_map:
        all_missing_urls = [u for u in synced_map if u not in current_urls]
        removed_total_count = len(all_missing_urls)

        # Safety guard: avoid mass-tagging everything as removed if the vault sync is empty/broken
        if all_missing_urls and not _has_any_markdown_files(vault_dir):
            removed_sync_skipped_reason = "empty_vault_no_markdown_files"
        elif (
            len(synced_map) >= SAFETY_MIN_SYNCED_FOR_FULL_WIPE_GUARD
            and len(all_records) == 0
        ):
            removed_sync_skipped_reason = "safety_guard_all_urls_missing"
        else:
            for url in sorted(all_missing_urls):
                entry = synced_map.get(url) or {}
                if not entry.get("removed_at"):
                    to_mark_removed.append(url)
            for url in sorted(current_urls):
                entry = synced_map.get(url)
                if isinstance(entry, dict) and entry.get("removed_at"):
                    to_restore.append(url)

    summary: Dict[str, Any] = {
        "total_discovered": len(all_records),
        "already_synced": len(all_records) - len(pending),
        "pending_total": len(pending),
        "selected_count": len(selected),
        "queued_count": 0,
        "remaining_after_run": max(0, len(pending) - len(selected)),
        "by_kind": defaultdict(int),
        "crawls": [],
        "removed_tag": removed_tag,
        "removed_total_count": removed_total_count,
        "removed_pending_count": len(to_mark_removed),
        "restored_pending_count": len(to_restore),
        "removed_tagged_count": 0,
        "restored_untagged_count": 0,
        "removed_not_found_count": 0,
        "tag_errors": [],
    }
    if removed_sync_skipped_reason:
        summary["removed_sync_skipped_reason"] = removed_sync_skipped_reason

    for rec in selected:
        summary["by_kind"][rec["kind"]] += 1
    summary["by_kind"] = dict(summary["by_kind"])

    has_work = bool(selected or to_mark_removed or to_restore)
    if dry_run or not has_work:
        return summary

    target_base_url = resolve_reachable_base_url(base_url, proxmox_vmid=proxmox_vmid)
    summary["resolved_base_url"] = target_base_url
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Queue newly discovered URLs (grouped by plugin profile & tags)
    if selected:
        groups: Dict[Tuple[str, Tuple[str, ...]], List[Dict[str, Any]]] = defaultdict(list)
        for rec in selected:
            plugins = PAGE_ONLY_PLUGINS if rec["kind"] == "youtube-collection" else ""
            tag_tuple = tuple(rec["tags"])
            groups[(plugins, tag_tuple)].append(rec)

        for (plugins, tag_tuple), items in groups.items():
            for idx in range(0, len(items), chunk_size):
                chunk = items[idx : idx + chunk_size]
                urls = [it["url"] for it in chunk]
                resp = submit_archivebox_add(
                    base_url=target_base_url,
                    api_key=api_key,
                    urls=urls,
                    tags=list(tag_tuple),
                    plugins=plugins,
                )
                if not resp.get("success", False):
                    raise RuntimeError(f"ArchiveBox API reported error: {resp.get('errors')}")
                res_info = resp.get("result") or {}
                crawl_id = res_info.get("crawl_id", "")
                summary["crawls"].append(
                    {
                        "crawl_id": crawl_id,
                        "urls": len(urls),
                        "tags": list(tag_tuple),
                        "plugins": plugins or "default",
                    }
                )
                for it in chunk:
                    synced_map[it["url"]] = {
                        "queued_at": now_iso,
                        "crawl_id": crawl_id,
                        "kind": it["kind"],
                        "tags": it["tags"],
                        "source_note": it["source_note"],
                    }
                summary["queued_count"] += len(urls)
                save_state(state_file, state)

    # 2. Tag snapshots whose URLs were removed from Obsidian
    for url in to_mark_removed:
        try:
            snapshots = fetch_snapshots_by_url(target_base_url, api_key, url)
            if not snapshots:
                entry = synced_map.get(url)
                if isinstance(entry, dict):
                    entry["removed_at"] = now_iso
                    entry["missing_in_archivebox"] = True
                    save_state(state_file, state)
                summary["removed_not_found_count"] += 1
                continue

            for snap in snapshots:
                existing_tags = set(snap.get("tags") or [])
                if removed_tag not in existing_tags:
                    resp = update_snapshot_tag(
                        base_url=target_base_url,
                        api_key=api_key,
                        snapshot_id=snap["id"],
                        tag_name=removed_tag,
                        action="add",
                    )
                    if not resp.get("success", False):
                        raise RuntimeError(f"Failed to add tag {removed_tag!r} to {snap['id']}: {resp}")

            entry = synced_map.get(url)
            if isinstance(entry, dict):
                entry["removed_at"] = now_iso
                entry.pop("missing_in_archivebox", None)
                tags_list = list(entry.get("tags") or [])
                if removed_tag not in tags_list:
                    tags_list.append(removed_tag)
                    entry["tags"] = sorted(tags_list)
                save_state(state_file, state)
            summary["removed_tagged_count"] += 1
        except Exception as exc:
            summary["tag_errors"].append({"url": url, "action": "add", "error": str(exc)})

    # 3. Untag snapshots whose URLs reappeared in Obsidian
    for url in to_restore:
        try:
            snapshots = fetch_snapshots_by_url(target_base_url, api_key, url)
            for snap in snapshots:
                snap_tags = snap.get("tags")
                if snap_tags is None or removed_tag in snap_tags:
                    resp = update_snapshot_tag(
                        base_url=target_base_url,
                        api_key=api_key,
                        snapshot_id=snap["id"],
                        tag_name=removed_tag,
                        action="remove",
                    )
                    if not resp.get("success", False):
                        raise RuntimeError(f"Failed to remove tag {removed_tag!r} from {snap['id']}: {resp}")

            entry = synced_map.get(url)
            if isinstance(entry, dict):
                entry.pop("removed_at", None)
                entry.pop("missing_in_archivebox", None)
                tags_list = [t for t in (entry.get("tags") or []) if t != removed_tag]
                entry["tags"] = sorted(tags_list)
                save_state(state_file, state)
            summary["restored_untagged_count"] += 1
        except Exception as exc:
            summary["tag_errors"].append({"url": url, "action": "remove", "error": str(exc)})

    return summary


def build_arg_parser() -> argparse.ArgumentParser:
    default_vault = os.environ.get("VAULT_LOCAL") or str(Path.home() / "vault_sync" / "ObsidianVault")
    default_state = os.environ.get("ARCHIVEBOX_STATE_FILE") or str(
        Path(__file__).resolve().parent.parent / "logs" / "archivebox_synced_urls.json"
    )
    default_url = os.environ.get("ARCHIVEBOX_URL", "")
    default_key = os.environ.get("ARCHIVEBOX_API_KEY", "")
    default_limit = int(os.environ.get("ARCHIVEBOX_BATCH_LIMIT", "100"))
    default_vmid_raw = os.environ.get("ARCHIVEBOX_PROXMOX_VMID", "").strip()
    default_vmid = int(default_vmid_raw) if default_vmid_raw.isdigit() else None

    parser = argparse.ArgumentParser(description="Scan Obsidian vault external links and sync to ArchiveBox.")
    sub = parser.add_subparsers(dest="command", required=True)

    scan_p = sub.add_parser("scan", help="Scan vault links and display pending statistics without pushing.")
    scan_p.add_argument("--vault", default=default_vault, help="Path to Obsidian vault directory.")
    scan_p.add_argument("--state-file", default=default_state, help="Path to local synced URL state JSON.")
    scan_p.add_argument("--limit", type=int, default=default_limit, help="Batch limit preview (0 = all).")
    scan_p.add_argument("--removed-tag", default=REMOVED_TAG, help="Tag used for archived URLs no longer in Obsidian.")
    scan_p.add_argument("--json", action="store_true", help="Output JSON summary.")

    sync_p = sub.add_parser("sync", help="Push newly discovered vault links to ArchiveBox REST API v1.")
    sync_p.add_argument("--vault", default=default_vault, help="Path to Obsidian vault directory.")
    sync_p.add_argument("--state-file", default=default_state, help="Path to local synced URL state JSON.")
    sync_p.add_argument("--url", default=default_url, help="ArchiveBox base URL (or ARCHIVEBOX_URL env).")
    sync_p.add_argument("--api-key", default=default_key, help="ArchiveBox API key (or ARCHIVEBOX_API_KEY env).")
    sync_p.add_argument("--limit", type=int, default=default_limit, help="Max new URLs to queue per run (0 = unlimited).")
    sync_p.add_argument("--chunk-size", type=int, default=25, help="Max URLs per API POST call.")
    sync_p.add_argument("--proxmox-vmid", type=int, default=default_vmid, help="Optional Proxmox LXC VMID for DHCP fallback.")
    sync_p.add_argument("--removed-tag", default=REMOVED_TAG, help="Tag applied to snapshots whose URLs were removed from Obsidian.")
    sync_p.add_argument("--no-tag-removed", action="store_true", help="Skip tagging/untagging removed Obsidian links.")
    sync_p.add_argument("--dry-run", action="store_true", help="Preview batch without calling ArchiveBox API.")
    sync_p.add_argument("--json", action="store_true", help="Output JSON summary.")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    vault_dir = Path(args.vault).expanduser()
    state_file = Path(args.state_file).expanduser()

    if not vault_dir.is_dir():
        print(f"ERROR: Vault directory not found: {vault_dir}", file=sys.stderr)
        return 1

    if args.command == "scan":
        res = run_sync(
            vault_dir=vault_dir,
            state_file=state_file,
            base_url="",
            api_key="",
            limit=args.limit,
            dry_run=True,
            removed_tag=args.removed_tag,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            removed_info = ""
            if res["removed_total_count"] or res["restored_pending_count"]:
                removed_info = (
                    f"; removed_from_vault={res['removed_total_count']} "
                    f"(to_tag={res['removed_pending_count']}, to_restore={res['restored_pending_count']})"
                )
            print(
                f"Discovered {res['total_discovered']} archivable URLs "
                f"({res['already_synced']} already synced, {res['pending_total']} pending; "
                f"next batch={res['selected_count']}: {res['by_kind']}{removed_info})"
            )
        return 0

    if args.command == "sync":
        if not args.dry_run and (not args.url or not args.api_key):
            print("ERROR: --url (ARCHIVEBOX_URL) and --api-key (ARCHIVEBOX_API_KEY) are required for sync.", file=sys.stderr)
            return 1
        res = run_sync(
            vault_dir=vault_dir,
            state_file=state_file,
            base_url=args.url,
            api_key=args.api_key,
            limit=args.limit,
            chunk_size=args.chunk_size,
            dry_run=args.dry_run,
            proxmox_vmid=args.proxmox_vmid,
            tag_removed=not args.no_tag_removed,
            removed_tag=args.removed_tag,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            mode = "DRY-RUN" if args.dry_run else "SYNCED"
            removed_note = ""
            if res.get("removed_sync_skipped_reason"):
                removed_note = f", removed-tag skipped: {res['removed_sync_skipped_reason']}"
            elif (
                res["removed_pending_count"]
                or res["restored_pending_count"]
                or res["removed_tagged_count"]
                or res["restored_untagged_count"]
            ):
                if args.dry_run:
                    removed_note = (
                        f", to tag {res['removed_tag']}: {res['removed_pending_count']}, "
                        f"to restore: {res['restored_pending_count']}"
                    )
                else:
                    removed_note = (
                        f", tagged {res['removed_tag']}: {res['removed_tagged_count']}, "
                        f"restored: {res['restored_untagged_count']}"
                    )
                    if res["removed_not_found_count"]:
                        removed_note += f", missing in ArchiveBox: {res['removed_not_found_count']}"
                    if res["tag_errors"]:
                        removed_note += f", tag errors: {len(res['tag_errors'])}"
            print(
                f"[{mode}] Queued {res['queued_count']}/{res['selected_count']} URLs "
                f"(already synced: {res['already_synced']}, remaining backlog: {res['remaining_after_run']}, "
                f"types: {res['by_kind']}{removed_note})"
            )
            if res["tag_errors"]:
                for err in res["tag_errors"]:
                    print(
                        f"WARNING: tag {err['action']} failed for {err['url']}: {err['error']}",
                        file=sys.stderr,
                    )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
