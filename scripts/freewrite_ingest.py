#!/usr/bin/env python3
"""
freewrite_ingest.py - Ingest drafts from Astrohaus Freewrite Postbox (Google Drive / NAS / local)
into an Obsidian Vault as 1-file-per-task notes compatible with Obsidian Bases & Kanban.

Features:
- Supports Postbox directory hierarchy (Postbox/A, Postbox/B, Postbox/C) or flat folders.
- Parses .txt, .md, and .docx files natively using only the Python standard library
  (extracts paragraphs from .docx via zipfile + xml.etree.ElementTree with zero pip dependencies).
- Creates 1-file-per-task notes in `Freewrite/YYYY-MM-DD - <Title>.md` with YAML frontmatter:
    * `type: task`
    * `category: freewrite`
    * `status: ai-queue` (when in designated `--ai-folders` like Folder B, or when `#ai` / `AI:` shorthand is present)
      or `status: backlog` (for non-AI drafts).
- Seamless follow-ups: if a previously processed Freewrite draft (`status: needs-clarification` or `completed`)
  is edited on the Freewrite and synced again, appends `## Freewrite Follow-Up (YYYY-MM-DD HH:MM)` and resets
  `status: ai-queue` in frontmatter so the nightly operator picks it up automatically.
- Idempotent SHA-256 state tracking (`Brain_Operations/.freewrite_state.json`).
"""

import argparse
import hashlib
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SUPPORTED_EXTENSIONS = {'.txt', '.md', '.docx'}

AI_TAG_REGEX = re.compile(r'#ai(?:/[a-zA-Z0-9_\-]+)?\b', re.IGNORECASE)
CHECKBOX_REGEX = re.compile(r'^(\s*)- \[[ xX\t]\]\s+(.*)$')
PREFIX_AI_REGEX = re.compile(r'^(\s*)(?:AI|TODO-AI|ASK-AI)\s*:\s*(.+)$', re.IGNORECASE)
STANDALONE_AI_LINE_REGEX = re.compile(r'^\s*#ai(?:/[a-zA-Z0-9_\-]+)?\s*$', re.IGNORECASE)


def compute_sha256(file_path: Path) -> str:
    h = hashlib.sha256()
    with open(file_path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def strip_whitespace(text: str) -> str:
    """Removes all whitespace characters for strict non-whitespace equivalence checks."""
    return re.sub(r'\s+', '', text or '')


def extract_followup_delta(prev_raw: str, raw_text: str) -> str:
    """
    Isolates newly appended text when a Freewrite draft is re-synced.
    Uses a linear whitespace-insensitive prefix scan so Postbox .docx line-wrap changes
    (e.g. `afternoon\\n?` -> `afternoon?`) return '' when no text was added, and return
    only the newly appended trailing text when a follow-up paragraph was added.
    """
    if not raw_text or not raw_text.strip():
        return ""
    if not prev_raw or not prev_raw.strip():
        return raw_text.strip()

    if strip_whitespace(prev_raw) == strip_whitespace(raw_text):
        return ""

    # Linear two-pointer scan matching prev_raw as a whitespace-insensitive prefix of raw_text
    i, n_prev = 0, len(prev_raw)
    j, n_curr = 0, len(raw_text)
    matched_prefix = True
    while True:
        while i < n_prev and prev_raw[i].isspace():
            i += 1
        if i >= n_prev:
            break
        while j < n_curr and raw_text[j].isspace():
            j += 1
        if j >= n_curr or prev_raw[i] != raw_text[j]:
            matched_prefix = False
            break
        i += 1
        j += 1

    if matched_prefix:
        return raw_text[j:].strip()

    return raw_text.strip()


def locate_existing_freewrite_note(
    vault_dir: Path,
    vault_subdir: str,
    prev_rel_path: Optional[str],
    rel_source_key: str,
) -> Optional[Path]:
    """
    Finds an existing Freewrite task note even if the user or `vault_tool.py archive`
    moved it out of `Freewrite/` into `TODO/Archive/`.
    """
    if prev_rel_path:
        direct = vault_dir / prev_rel_path
        if direct.exists():
            return direct
        archived_by_name = vault_dir / "TODO" / "Archive" / Path(prev_rel_path).name
        if archived_by_name.exists():
            return archived_by_name

    # Scan Freewrite/ and TODO/Archive/ for matching `freewrite_file:` frontmatter
    escaped_key = re.escape(rel_source_key)
    fm_pattern = re.compile(
        rf'^freewrite_file:\s*["\']?{escaped_key}["\']?\s*$',
        re.MULTILINE,
    )
    for search_dir in (vault_dir / vault_subdir, vault_dir / "TODO" / "Archive"):
        if not search_dir.exists() or not search_dir.is_dir():
            continue
        for candidate in sorted(search_dir.glob("*.md")):
            try:
                head = candidate.read_text(encoding='utf-8', errors='replace')[:2048]
            except Exception:
                continue
            if fm_pattern.search(head):
                return candidate

    return None


def extract_text_from_docx(file_path: Path) -> str:
    """Extracts plain text paragraphs from a .docx file using only Python stdlib."""
    paragraphs: List[str] = []
    try:
        with zipfile.ZipFile(file_path, 'r') as zf:
            if 'word/document.xml' not in zf.namelist():
                return ""
            xml_bytes = zf.read('word/document.xml')
        root = ET.fromstring(xml_bytes)
        for p in root.iter('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p'):
            texts: List[str] = []
            for elem in p.iter():
                if elem.tag == '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t' and elem.text:
                    texts.append(elem.text)
                elif elem.tag == '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}br':
                    texts.append('\n')
                elif elem.tag == '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}tab':
                    texts.append('\t')
            para_text = ''.join(texts).rstrip()
            paragraphs.append(para_text)
    except Exception as e:
        print(f"Warning: Failed to parse DOCX {file_path}: {e}", file=sys.stderr)
        return ""

    cleaned: List[str] = []
    blank_count = 0
    for p in paragraphs:
        if not p.strip():
            blank_count += 1
            if blank_count <= 1:
                cleaned.append("")
        else:
            blank_count = 0
            cleaned.append(p)
    return '\n'.join(cleaned).strip()


def read_draft_content(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    if ext == '.docx':
        return extract_text_from_docx(file_path)
    try:
        with open(file_path, 'r', encoding='utf-8-sig', errors='replace') as f:
            content = f.read()
        return content.replace('\r\n', '\n').replace('\r', '\n').strip()
    except Exception as e:
        print(f"Warning: Could not read {file_path}: {e}", file=sys.stderr)
        return ""


def sanitize_filename(name: str, max_length: int = 70) -> str:
    clean = re.sub(r'^#+\s*', '', name).strip()
    clean = AI_TAG_REGEX.sub('', clean).strip()
    clean = re.sub(r'^(?:AI|TODO-AI|ASK-AI|TODO)\s*:\s*', '', clean, flags=re.IGNORECASE).strip()
    clean = re.sub(r'^- \[[ xX\t]\]\s*', '', clean).strip()
    clean = re.sub(r'[\\/*?:"<>|\[\]#^]', '', clean)
    clean = re.sub(r'\s+', ' ', clean).strip(' .-')
    if len(clean) > max_length:
        truncated = clean[:max_length].rsplit(' ', 1)[0]
        clean = truncated if truncated else clean[:max_length]
    return clean or "Freewrite Draft"


def derive_title_and_body(raw_text: str, fallback_stem: str) -> Tuple[str, str]:
    lines = raw_text.split('\n')
    non_empty_indices = [i for i, l in enumerate(lines) if l.strip()]
    if not non_empty_indices:
        return sanitize_filename(fallback_stem), ""

    first_idx = non_empty_indices[0]
    first_line = lines[first_idx].strip()

    if STANDALONE_AI_LINE_REGEX.match(first_line) and len(non_empty_indices) > 1:
        second_idx = non_empty_indices[1]
        candidate = lines[second_idx].strip()
        title = sanitize_filename(candidate)
        remaining_lines = [l for i, l in enumerate(lines) if i != first_idx]
        return title, '\n'.join(remaining_lines).strip()

    if first_line.startswith('#'):
        title = sanitize_filename(first_line)
        remaining = '\n'.join(lines[first_idx + 1:]).strip()
        return title, remaining if remaining else first_line

    if len(first_line) <= 80 and not CHECKBOX_REGEX.match(first_line) and not PREFIX_AI_REGEX.match(first_line):
        if len(lines) == first_idx + 1 or not lines[first_idx + 1].strip():
            title = sanitize_filename(first_line)
            remaining = '\n'.join(lines[first_idx + 1:]).strip()
            if remaining:
                return title, remaining

    first_sentence = re.split(r'[.!?]\s+', first_line, maxsplit=1)[0]
    title = sanitize_filename(first_sentence if len(first_sentence) >= 4 else fallback_stem)
    return title, raw_text


def classify_freewrite_draft(body: str, force_ai_task: bool = False) -> Tuple[str, str, str, int]:
    """
    Determines whether a Freewrite draft should be queued for the nightly AI operator (`ai-queue`)
    or placed in `backlog`. Also cleans standalone `#ai` lines.
    Returns (cleaned_body, status, priority, ai_task_count).
    """
    has_ai_tag = bool(AI_TAG_REGEX.search(body))
    has_ai_prefix = any(PREFIX_AI_REGEX.match(line) for line in body.split('\n'))
    is_focus = bool(re.search(r'#ai/focus\b', body, re.IGNORECASE))

    lines = [l for l in body.split('\n') if not STANDALONE_AI_LINE_REGEX.match(l)]
    cleaned_body = '\n'.join(lines).strip()

    if force_ai_task or has_ai_tag or has_ai_prefix:
        status = "ai-queue"
        ai_tasks = 1
    else:
        status = "backlog"
        ai_tasks = 0

    priority = "high" if is_focus else "normal"
    return cleaned_body, status, priority, ai_tasks


def detect_postbox_folder(source_root: Path, file_path: Path) -> str:
    try:
        rel = file_path.relative_to(source_root)
        if len(rel.parts) > 1:
            top_folder = rel.parts[0].upper()
            if top_folder in {'A', 'B', 'C', 'FOLDER A', 'FOLDER B', 'FOLDER C'}:
                return top_folder.replace('FOLDER ', '')
            return rel.parts[0]
    except ValueError:
        pass
    return "Root"


def load_state(state_file: Path) -> Dict[str, Any]:
    if state_file.exists():
        try:
            with open(state_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"Warning: Could not read state file {state_file}: {e}", file=sys.stderr)
    return {"files": {}}


def save_state(state_file: Path, state: Dict[str, Any]) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    with open(state_file, 'w', encoding='utf-8') as f:
        json.dump(state, f, indent=2, sort_keys=True)


def ingest_directory(
    source_dir: Path,
    vault_dir: Path,
    vault_subdir: str = "Freewrite",
    folders_filter: Optional[set] = None,
    ai_folders: Optional[set] = None,
    state_file: Optional[Path] = None,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    if state_file is None:
        state_file = vault_dir / "Brain_Operations" / ".freewrite_state.json"

    state = load_state(state_file)
    tracked_files: Dict[str, Any] = state.setdefault("files", {})
    results: List[Dict[str, Any]] = []
    state_dirty = False

    if not source_dir.exists() or not source_dir.is_dir():
        print(f"Freewrite source directory not found or not mounted: {source_dir}", file=sys.stderr)
        return results

    target_base = vault_dir / vault_subdir
    archive_dir = vault_dir / "TODO" / "Archive"

    for root, dirs, files in os.walk(source_dir):
        dirs[:] = [d for d in sorted(dirs) if not d.startswith('.')]
        for fname in sorted(files):
            if fname.startswith('.') or fname.startswith('~$'):
                continue
            fpath = Path(root) / fname
            if fpath.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue

            folder_slot = detect_postbox_folder(source_dir, fpath)
            if folders_filter and folder_slot.upper() not in folders_filter:
                continue

            rel_source_key = str(fpath.relative_to(source_dir))
            file_hash = compute_sha256(fpath)

            prev_entry = tracked_files.get(rel_source_key)
            if prev_entry and prev_entry.get("sha256") == file_hash:
                continue

            raw_text = read_draft_content(fpath)
            if not raw_text.strip():
                continue

            # Guard 1: Ignore whitespace-only / metadata-only Postbox .docx re-saves
            if prev_entry and prev_entry.get("raw_text"):
                if strip_whitespace(raw_text) == strip_whitespace(prev_entry["raw_text"]):
                    if not dry_run:
                        existing_note = locate_existing_freewrite_note(
                            vault_dir,
                            vault_subdir,
                            prev_entry.get("vault_rel_path"),
                            rel_source_key,
                        )
                        prev_entry["sha256"] = file_hash
                        prev_entry["raw_text"] = raw_text
                        if existing_note is not None:
                            prev_entry["vault_rel_path"] = str(existing_note.relative_to(vault_dir))
                        state_dirty = True
                    continue

            mtime = datetime.fromtimestamp(fpath.stat().st_mtime)
            fname_date_match = re.match(r'^(\d{4}-\d{2}-\d{2})\b', fpath.stem)
            date_str = fname_date_match.group(1) if fname_date_match else mtime.strftime('%Y-%m-%d')
            iso_ts = mtime.strftime('%Y-%m-%d %H:%M')
            today_str = datetime.now().strftime('%Y-%m-%d')

            title, body = derive_title_and_body(raw_text, fpath.stem)
            force_ai = bool(ai_folders and folder_slot.upper() in ai_folders)
            cleaned_body, status, priority, ai_tasks = classify_freewrite_draft(body, force_ai_task=force_ai)

            existing_note = locate_existing_freewrite_note(
                vault_dir,
                vault_subdir,
                prev_entry.get("vault_rel_path") if prev_entry else None,
                rel_source_key,
            )

            # Guard 2: If state was lost/reset but an identical note already exists (e.g. in TODO/Archive), skip
            if existing_note is not None and not prev_entry:
                existing_text_probe = existing_note.read_text(encoding='utf-8', errors='replace')
                if strip_whitespace(cleaned_body) in strip_whitespace(existing_text_probe):
                    if not dry_run:
                        tracked_files[rel_source_key] = {
                            "sha256": file_hash,
                            "vault_rel_path": str(existing_note.relative_to(vault_dir)),
                            "folder": folder_slot,
                            "title": title,
                            "ai_tasks": ai_tasks,
                            "ingested_at": datetime.now().isoformat(timespec='seconds'),
                            "raw_text": raw_text,
                        }
                        state_dirty = True
                    continue

            if existing_note is not None:
                target_file = existing_note
                vault_rel_path = str(target_file.relative_to(vault_dir))
            elif prev_entry and prev_entry.get("vault_rel_path"):
                vault_rel_path = prev_entry["vault_rel_path"]
                target_file = vault_dir / vault_rel_path
            else:
                safe_name = f"{date_str} - {title}.md"
                target_file = target_base / safe_name
                counter = 2
                while target_file.exists() and (not prev_entry or prev_entry.get("vault_rel_path") != str(target_file.relative_to(vault_dir))):
                    target_file = target_base / f"{date_str} - {title} ({counter}).md"
                    counter += 1
                vault_rel_path = str(target_file.relative_to(vault_dir))

            note_markdown = (
                f"---\n"
                f"type: task\n"
                f"status: {status}\n"
                f"category: freewrite\n"
                f"priority: {priority}\n"
                f"title: \"{title}\"\n"
                f"source: freewrite\n"
                f"freewrite_folder: \"{folder_slot}\"\n"
                f"freewrite_file: \"{rel_source_key}\"\n"
                f"created: {date_str}\n"
                f"updated: {date_str}\n"
                f"synced: {iso_ts}\n"
                f"---\n\n"
                f"# {title}\n\n"
                f"## Original Freewrite Draft\n\n"
                f"{cleaned_body}\n"
            )

            action = "created"
            archived_source_to_remove: Optional[Path] = None
            if target_file.exists():
                existing_content = target_file.read_text(encoding='utf-8', errors='replace')
                if re.search(r'^status:\s*(?:completed|needs-clarification|in-progress|backlog|archived)\b', existing_content, re.MULTILINE):
                    prev_raw = prev_entry.get("raw_text", "") if prev_entry else ""
                    new_addition = extract_followup_delta(prev_raw, raw_text)
                    if not new_addition:
                        if not dry_run:
                            tracked_files[rel_source_key] = {
                                "sha256": file_hash,
                                "vault_rel_path": vault_rel_path,
                                "folder": folder_slot,
                                "title": title,
                                "ai_tasks": ai_tasks,
                                "ingested_at": datetime.now().isoformat(timespec='seconds'),
                                "raw_text": raw_text,
                            }
                            state_dirty = True
                        continue

                    action = "updated_followup"
                    updated_existing = existing_content
                    should_requeue = (status == "ai-queue") or bool(AI_TAG_REGEX.search(new_addition))
                    if should_requeue:
                        updated_existing = re.sub(
                            r'^status:\s*\S+',
                            'status: ai-queue',
                            updated_existing,
                            count=1,
                            flags=re.MULTILINE,
                        )
                        ai_tasks = 1
                        # If the note was previously archived in TODO/Archive/, move it back to Freewrite/
                        # so vault_tool.py scan picks up the new follow-up on the active board.
                        try:
                            target_file.relative_to(archive_dir)
                            is_in_archive = True
                        except ValueError:
                            is_in_archive = False
                        if is_in_archive:
                            restored_file = target_base / target_file.name
                            counter = 2
                            while restored_file.exists():
                                restored_file = target_base / f"{target_file.stem} ({counter}){target_file.suffix}"
                                counter += 1
                            archived_source_to_remove = target_file
                            target_file = restored_file
                            vault_rel_path = str(target_file.relative_to(vault_dir))

                    updated_existing = re.sub(
                        r'^updated:\s*\S+',
                        f'updated: {today_str}',
                        updated_existing,
                        count=1,
                        flags=re.MULTILINE,
                    )
                    updated_existing = re.sub(
                        r'^synced:\s*.*$',
                        f'synced: {iso_ts}',
                        updated_existing,
                        count=1,
                        flags=re.MULTILINE,
                    )
                    note_markdown = (
                        f"{updated_existing.rstrip()}\n\n"
                        f"## Freewrite Follow-Up ({iso_ts})\n\n"
                        f"{new_addition}\n"
                    )
                else:
                    action = "updated"

            if not dry_run:
                target_file.parent.mkdir(parents=True, exist_ok=True)
                target_file.write_text(note_markdown, encoding='utf-8')
                if archived_source_to_remove is not None and archived_source_to_remove.exists() and archived_source_to_remove != target_file:
                    archived_source_to_remove.unlink()
                tracked_files[rel_source_key] = {
                    "sha256": file_hash,
                    "vault_rel_path": vault_rel_path,
                    "folder": folder_slot,
                    "title": title,
                    "ai_tasks": ai_tasks,
                    "ingested_at": datetime.now().isoformat(timespec='seconds'),
                    "raw_text": raw_text,
                }
                state_dirty = True

            results.append({
                "action": action,
                "source_file": rel_source_key,
                "vault_file": vault_rel_path,
                "folder": folder_slot,
                "title": title,
                "status": status,
                "ai_tasks": ai_tasks,
            })

    if not dry_run and (results or state_dirty):
        save_state(state_file, state)

    return results


def main():
    parser = argparse.ArgumentParser(
        description="Ingest Freewrite Postbox drafts (from Google Drive / NAS / local folder) into Obsidian Vault."
    )
    parser.add_argument("--source", required=True, help="Path to local or mounted Postbox folder (containing A, B, C or draft files)")
    parser.add_argument("--vault", required=True, help="Path to local Obsidian vault")
    parser.add_argument("--subdir", default="Freewrite", help="Target subdirectory inside the Obsidian vault (default: Freewrite)")
    parser.add_argument("--folders", default="", help="Comma-separated Postbox folders to ingest (e.g., 'A,B,C' or 'B'; default: all)")
    parser.add_argument("--ai-folders", default="", help="Comma-separated Postbox folders where every draft is automatically queued with status: ai-queue (e.g., 'B')")
    parser.add_argument("--dry-run", action="store_true", help="Preview ingestion without writing files")
    parser.add_argument("--json", action="store_true", help="Output results as JSON")

    args = parser.parse_args()
    source_dir = Path(args.source).expanduser().resolve()
    vault_dir = Path(args.vault).expanduser().resolve()

    folders_filter = {f.strip().upper() for f in args.folders.split(',') if f.strip()} if args.folders else None
    ai_folders = {f.strip().upper() for f in args.ai_folders.split(',') if f.strip()} if args.ai_folders else None

    results = ingest_directory(
        source_dir=source_dir,
        vault_dir=vault_dir,
        vault_subdir=args.subdir,
        folders_filter=folders_filter,
        ai_folders=ai_folders,
        dry_run=args.dry_run,
    )

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        if not results:
            print("No new or modified Freewrite drafts to ingest.")
        else:
            mode_str = "[DRY-RUN] " if args.dry_run else ""
            print(f"{mode_str}Ingested {len(results)} Freewrite draft(s):")
            for r in results:
                print(f"  - [{r['action'].upper()}] {r['source_file']} -> {r['vault_file']} (Folder: {r['folder']}, status: {r['status']})")


if __name__ == "__main__":
    main()
