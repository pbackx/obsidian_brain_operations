#!/usr/bin/env python3
"""newsletter_tool.py - Obsidian Markdown -> Buttondown draft e-mail.

The vault's newsletter stack is **Buttondown** (decided 2026-12-08, see
``Development/TODO/Investigate Marketing or Mailing Providers.md``). This
tool does exactly three things, all Buttondown-specific:

    render   Convert an Obsidian note into a responsive HTML e-mail file.
    push     Render the note and create a DRAFT e-mail in Buttondown.
    migrate  Convert a MailerLite subscriber CSV export into the CSV layout
             Buttondown's importer expects (dropping unsubscribed/bounced
             contacts) so the list can be moved over safely.

Rules followed: zero third-party dependencies beyond ``requests`` (Flask Vibe
philosophy: tiny, flat, explicit), no build step, plain HTTP calls only.

Nothing is ever sent. Buttondown's ``POST /v1/emails`` defaults a new e-mail
to a *sendable* status, so this tool always sets ``status: draft`` explicitly
and refuses to touch an existing (already scheduled/sent) e-mail.

Examples
    python3 newsletter_tool.py render \
        --file "Marketing Ideas/Newsletter 2026-12.md" --out /tmp/news.html

    python3 newsletter_tool.py push \
        --file "Marketing Ideas/Newsletter 2026-12.md" \
        --subject "December update" --token "$BUTTONDOWN_API_KEY"

    python3 newsletter_tool.py migrate \
        --in ~/Downloads/mailerlite-subscribers.csv \
        --out ~/buttondown-import.csv

Obsidian syntax handled: YAML frontmatter (stripped), ``[[Note|Alias]]`` /
``[[Note]]`` wikilinks, ``![[image.png]]`` embeds, ``> [!note]`` callouts,
``%%comments%%``, ``==highlight==``, GFM tables, fenced code, task lists.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import os
import re
import sys
from typing import Iterable

# --------------------------------------------------------------------------
# Inline CSS. E-mail clients ignore <style> more often than not, so the
# renderer inlines the essentials and only keeps a small <style> block for
# dark mode / mobile tweaks.
# --------------------------------------------------------------------------
STYLE = {
    "body": "margin:0;padding:0;background:#f6f5f2;",
    "wrapper": (
        "max-width:640px;margin:0 auto;padding:28px 24px;"
        "background:#ffffff;font-family:-apple-system,BlinkMacSystemFont,"
        "'Segoe UI',Roboto,Helvetica,Arial,sans-serif;font-size:17px;"
        "line-height:1.6;color:#1f2328;"
    ),
    "h1": "font-size:27px;line-height:1.25;margin:0 0 18px;color:#111418;",
    "h2": "font-size:22px;line-height:1.3;margin:30px 0 12px;color:#111418;",
    "h3": "font-size:19px;line-height:1.3;margin:24px 0 10px;color:#111418;",
    "p": "margin:0 0 16px;",
    "a": "color:#0b62d6;text-decoration:underline;",
    "ul": "margin:0 0 16px;padding-left:22px;",
    "ol": "margin:0 0 16px;padding-left:22px;",
    "li": "margin:0 0 8px;",
    "blockquote": (
        "margin:0 0 16px;padding:12px 18px;border-left:4px solid #b6c2cf;"
        "background:#f4f6f8;color:#3d4550;font-style:normal;"
    ),
    "code": (
        "font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;"
        "font-size:14px;background:#eef1f4;padding:2px 5px;border-radius:4px;"
    ),
    "pre": (
        "margin:0 0 16px;padding:14px 16px;background:#11171f;color:#e6edf3;"
        "border-radius:8px;overflow-x:auto;font-size:14px;line-height:1.45;"
    ),
    "table": "border-collapse:collapse;width:100%;margin:0 0 18px;font-size:15px;",
    "th": (
        "border:1px solid #d6dde4;background:#f0f3f6;padding:9px 11px;"
        "text-align:left;font-weight:600;"
    ),
    "td": "border:1px solid #d6dde4;padding:9px 11px;vertical-align:top;",
    "hr": "border:0;border-top:1px solid #dde3e9;margin:26px 0;",
    "img": "max-width:100%;height:auto;border:0;display:block;margin:0 0 16px;",
    "footer": (
        "max-width:640px;margin:0 auto;padding:14px 24px 30px;font-size:13px;"
        "line-height:1.5;color:#6a737d;font-family:-apple-system,"
        "BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
    ),
}


def _st(tag: str, extra: str = "") -> str:
    """Return a ``style="..."`` attribute for a tag, optionally extended."""
    base = STYLE.get(tag, "")
    css = f"{base} {extra}".strip()
    return f' style="{css}"' if css else ""


# --------------------------------------------------------------------------
# Obsidian pre-processing
# --------------------------------------------------------------------------
FRONTMATTER_RE = re.compile(r"\A---\n.*?\n---\n", re.S)
COMMENT_RE = re.compile(r"%%.*?%%", re.S)
CALLOUT_RE = re.compile(r"^>\s*\[!(\w+)\][+-]?\s*(.*)$")


def strip_frontmatter(text: str) -> str:
    return FRONTMATTER_RE.sub("", text, count=1)


def obsidian_to_markdown(text: str) -> str:
    """Normalise Obsidian-only syntax into portable Markdown."""
    text = COMMENT_RE.sub("", text)

    # ![[file.png|Alt text]] -> image, [[Note|Alias]] -> plain link
    def _embed(m: re.Match) -> str:
        target = m.group(1).strip()
        alt = (m.group(2) or "").strip() or os.path.basename(target)
        # Vault paths contain spaces; e-mail clients need them percent-encoded.
        url = target.replace(" ", "%20")
        if re.search(r"\.(png|jpe?g|gif|webp|svg)$", target, re.I):
            return f"![{alt}]({url})"
        return f"[{alt}]({url})"

    text = re.sub(r"!?\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", _embed, text)
    text = re.sub(r"==(.+?)==", r"**\1**", text)  # highlight -> bold
    return text


# --------------------------------------------------------------------------
# Block-level Markdown -> HTML
# --------------------------------------------------------------------------
def _inline(text: str) -> str:
    """Inline spans: escape first, then apply emphasis/links/code."""
    placeholders: list[str] = []

    def _hold(fragment: str) -> str:
        placeholders.append(fragment)
        return f"\x00{len(placeholders) - 1}\x00"

    # Inline code is protected before escaping so its content stays literal.
    text = re.sub(
        r"`([^`]+)`",
        lambda m: _hold(f"<code{_st('code')}>{html.escape(m.group(1))}</code>"),
        text,
    )
    text = html.escape(text, quote=False)
    # Images then links (images first: the syntax is a superset).
    text = re.sub(
        r"!\[([^\]]*)\]\(([^)\s]+)\)",
        lambda m: _hold(
            f'<img src="{html.escape(m.group(2), quote=True)}" '
            f'alt="{html.escape(m.group(1), quote=True)}"{_st("img")}>'
        ),
        text,
    )
    text = re.sub(
        r"\[([^\]]+)\]\(([^)\s]+)\)",
        lambda m: _hold(
            f'<a href="{html.escape(m.group(2), quote=True)}"{_st("a")}>'
            f"{m.group(1)}</a>"
        ),
        text,
    )
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\w)__(.+?)__(?!\w)", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", text)
    text = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"<em>\1</em>", text)
    text = re.sub(r"~~(.+?)~~", r"<del>\1</del>", text)
    text = re.sub(r" {2,}\n", "<br>\n", text)

    def _restore(m: re.Match) -> str:
        return placeholders[int(m.group(1))]

    return re.sub(r"\x00(\d+)\x00", _restore, text)


def _table(rows: list[str]) -> str:
    def cells(line: str) -> list[str]:
        line = line.strip().strip("|")
        return [c.strip() for c in re.split(r"(?<!\\)\|", line)]

    header = cells(rows[0])
    out = [f"<table{_st('table')}>", "<thead><tr>"]
    out += [f"<th{_st('th')}>{_inline(c)}</th>" for c in header]
    out.append("</tr></thead><tbody>")
    for row in rows[2:]:
        out.append("<tr>")
        out += [f"<td{_st('td')}>{_inline(c)}</td>" for c in cells(row)]
        out.append("</tr>")
    out.append("</tbody></table>")
    return "".join(out)


def md_to_html(text: str) -> str:
    """Convert Markdown to inline-styled HTML e-mail body."""
    lines = text.split("\n")
    out: list[str] = []
    i, n = 0, len(lines)
    list_stack: list[str] = []
    para: list[str] = []

    def flush_para() -> None:
        if para:
            joined = "\n".join(para).strip()
            if joined:
                out.append(f"<p{_st('p')}>{_inline(joined)}</p>")
            para.clear()

    def close_lists(to_len: int = 0) -> None:
        while len(list_stack) > to_len:
            out.append(f"</{list_stack.pop()}>")

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # fenced code
        if stripped.startswith("```"):
            flush_para()
            close_lists()
            lang = stripped[3:].strip()
            i += 1
            buf: list[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            out.append(
                f"<pre{_st('pre')}><code>"
                f"{html.escape(chr(10).join(buf))}</code></pre>"
            )
            _ = lang
            continue

        # blank line
        if not stripped:
            flush_para()
            # A blank line closes lists unless the next block is list content.
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            nxt = lines[j].strip() if j < n else ""
            if not re.match(r"^([-*+]|\d+[.)])\s", nxt):
                close_lists()
            i += 1
            continue

        # heading
        m = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if m:
            flush_para()
            close_lists()
            level = min(len(m.group(1)), 3)
            out.append(f"<h{level}{_st(f'h{level}')}>{_inline(m.group(2))}</h{level}>")
            i += 1
            continue

        # horizontal rule
        if re.match(r"^(-{3,}|\*{3,}|_{3,})$", stripped):
            flush_para()
            close_lists()
            out.append(f"<hr{_st('hr')}>")
            i += 1
            continue

        # table
        if "|" in stripped and i + 1 < n and re.match(
            r"^\s*\|?[\s:|-]+\|[\s:|-]*$", lines[i + 1]
        ):
            flush_para()
            close_lists()
            block = [lines[i], lines[i + 1]]
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                block.append(lines[i])
                i += 1
            out.append(_table(block))
            continue

        # callout / blockquote
        if stripped.startswith(">"):
            flush_para()
            close_lists()
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                raw = lines[i].strip()[1:].strip()
                cm = CALLOUT_RE.match(lines[i].strip())
                if cm:
                    kind, title = cm.group(1).lower(), cm.group(2).strip()
                    label = title or kind.capitalize()
                    icon = {
                        "warning": "⚠️",
                        "caution": "⚠️",
                        "danger": "🚨",
                        "tip": "💡",
                        "note": "📝",
                        "info": "ℹ️",
                        "success": "✅",
                        "question": "❓",
                        "example": "🧪",
                        "quote": "❝",
                    }.get(kind, "📝")
                    buf.append(f"**{icon} {label}**")
                    _ = raw
                elif raw:
                    buf.append(raw)
                i += 1
            inner = "<br>".join(_inline(b) for b in buf)
            out.append(f"<blockquote{_st('blockquote')}>{inner}</blockquote>")
            continue

        # lists
        lm = re.match(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$", line)
        if lm:
            flush_para()
            indent = len(lm.group(1).replace("\t", "    "))
            ordered = bool(re.match(r"\d", lm.group(2)))
            depth = indent // 2 + 1
            while len(list_stack) > depth:
                out.append(f"</{list_stack.pop()}>")
            if len(list_stack) == depth:
                want = "ol" if ordered else "ul"
                if list_stack[-1] != want:
                    out.append(f"</{list_stack.pop()}>")
                    out.append(f"<{want}{_st(want)}>")
                    list_stack.append(want)
                elif list_stack[-1] != want:
                    pass
            else:
                want = "ol" if ordered else "ul"
                out.append(f"<{want}{_st(want)}>")
                list_stack.append(want)
            item = lm.group(3)
            tm = re.match(r"^\[( |x|X)\]\s+(.*)$", item)
            if tm:
                mark = "☑" if tm.group(1).lower() == "x" else "☐"
                item = f"{mark} {tm.group(2)}"
            out.append(f"<li{_st('li')}>{_inline(item)}</li>")
            i += 1
            continue

        para.append(line)
        i += 1

    flush_para()
    close_lists()
    return "\n".join(out)


# --------------------------------------------------------------------------
# Document wrapper
# --------------------------------------------------------------------------
def render_email(
    markdown_text: str,
    subject: str = "",
    preheader: str = "",
    footer_note: str = "You are receiving this e-mail because you subscribed.",
    unsubscribe_url: str = "{{unsubscribe_url}}",
) -> str:
    body = md_to_html(obsidian_to_markdown(strip_frontmatter(markdown_text)))
    pre = (
        f'<div style="display:none;font-size:1px;color:#f6f5f2;'
        f'line-height:1px;max-height:0;max-width:0;opacity:0;overflow:hidden;">'
        f"{html.escape(preheader)}</div>"
        if preheader
        else ""
    )
    footer = (
        f'<div{_st("footer")}>{html.escape(footer_note)}<br>'
        f'<a href="{html.escape(unsubscribe_url, quote=True)}"{_st("a")}>'
        f"Unsubscribe</a></div>"
    )
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{html.escape(subject)}</title>"
        "<style>@media (max-width:600px){"
        "table,pre{font-size:15px!important;}"
        "h1{font-size:24px!important;}}</style></head>\n"
        f'<body style="{STYLE["body"]}">{pre}\n'
        f'<div{_st("wrapper")}>\n{body}\n</div>\n{footer}\n</body></html>\n'
    )


# --------------------------------------------------------------------------
# Buttondown - every "push" creates a DRAFT only.
# --------------------------------------------------------------------------
BUTTONDOWN_API = "https://api.buttondown.com/v1"


class PushError(RuntimeError):
    pass


def _post(url: str, headers: dict, payload: dict) -> dict:
    import requests

    resp = requests.post(url, headers=headers, json=payload, timeout=30)
    if resp.status_code >= 300:
        raise PushError(f"{url} -> HTTP {resp.status_code}: {resp.text[:400]}")
    try:
        return resp.json()
    except ValueError:
        return {}


def push_buttondown(html_body: str, args) -> dict:
    """Create a DRAFT e-mail in Buttondown and return its edit URL."""
    payload = {
        "subject": args.subject,
        "body": html_body,
        "status": "draft",
        "email_type": args.email_type,
    }
    if args.slug:
        payload["slug"] = args.slug
    if args.description:
        payload["description"] = args.description
    data = _post(
        f"{BUTTONDOWN_API}/emails",
        {"Authorization": f"Token {args.token}", "Content-Type": "application/json"},
        payload,
    )
    eid = data.get("id")
    return {
        "provider": "buttondown",
        "email_id": eid,
        "status": data.get("status", "draft"),
        "edit_url": f"https://buttondown.com/emails/{eid}" if eid else "",
    }


def submit_import(csv_path: str, args) -> dict:
    """Upload a prepared CSV to Buttondown's subscriber importer."""
    import requests

    path = os.path.expanduser(csv_path)
    with open(path, "rb") as fh:
        resp = requests.post(
            f"{BUTTONDOWN_API}/imports",
            headers={"Authorization": f"Token {args.token}"},
            files={"file": (os.path.basename(path), fh, "text/csv")},
            data={"metadata": json.dumps({"source": args.source})} if args.source else {},
            timeout=120,
        )
    if resp.status_code >= 300:
        raise PushError(f"import -> HTTP {resp.status_code}: {resp.text[:400]}")
    try:
        data = resp.json()
    except ValueError:
        data = {}
    return {
        "provider": "buttondown",
        "import_id": data.get("id"),
        "status": data.get("status", "queued"),
        "results": data.get("results"),
    }


# --------------------------------------------------------------------------
# MailerLite export -> Buttondown import CSV
# --------------------------------------------------------------------------
# MailerLite CSV exports use human column names whose exact casing varies with
# the account language/UI version, so every lookup is normalised.
ACTIVE_STATUSES = {"active", "subscribed", "confirmed"}

EMAIL_KEYS = ("email", "e-mail", "e-mailadres", "email address")
DATE_KEYS = ("subscribed_at", "opt_in_date", "optin_date", "subscribed at",
             "date", "created_at", "signup_date")
TAG_KEYS = ("groups", "group", "tags", "tag", "lists")
NAME_KEYS = ("name", "first_name", "voornaam", "first name")
LASTNAME_KEYS = ("last_name", "lastname", "achternaam", "last name")
STATUS_KEYS = ("status", "state")


def _norm(key: str) -> str:
    return re.sub(r"[\s_\-]+", " ", (key or "").strip().lower())


def _pick(row: dict, keys: tuple) -> str:
    normed = {_norm(k): (v or "") for k, v in row.items()}
    for key in keys:
        if _norm(key) in normed and normed[_norm(key)].strip():
            return normed[_norm(key)].strip()
    return ""


def _buttondown_date(value: str) -> str:
    """Buttondown wants ``Month/Day/Year``; pass through anything unparseable."""
    value = value.strip()
    if not value:
        return ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d",
                "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            return dt.datetime.strptime(value[: len(fmt) + 2].strip(), fmt).strftime("%m/%d/%Y")
        except ValueError:
            continue
    return value


def mailerlite_csv_to_buttondown(in_path: str, out_path: str = "", keep_bad: bool = False) -> dict:
    """Rewrite a MailerLite subscriber export as a Buttondown import CSV.

    Unsubscribed/bounced/junk/complained contacts are dropped by default: they
    must never be imported into a fresh sending domain (deliverability + GDPR
    consent hygiene).
    """
    in_path = os.path.expanduser(in_path)
    with open(in_path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        fieldnames = reader.fieldnames or []
        if not any(_norm(f) in {_norm(k) for k in EMAIL_KEYS} for f in fieldnames):
            raise PushError(f"no e-mail column found in {in_path} (columns: {fieldnames})")
        rows, kept, dropped, seen = [], 0, 0, set()
        for row in reader:
            email = _pick(row, EMAIL_KEYS)
            status = _pick(row, STATUS_KEYS).lower()
            if not email or "@" not in email:
                dropped += 1
                continue
            if email.lower() in seen:
                dropped += 1
                continue
            if not keep_bad and status and status not in ACTIVE_STATUSES:
                dropped += 1
                continue
            seen.add(email.lower())
            name = " ".join(x for x in (_pick(row, NAME_KEYS), _pick(row, LASTNAME_KEYS)) if x)
            rows.append(
                {
                    "email": email,
                    "date": _buttondown_date(_pick(row, DATE_KEYS)),
                    "tags": _pick(row, TAG_KEYS),
                    "name": name,
                }
            )
            kept += 1

    out_path = os.path.expanduser(out_path or os.path.splitext(in_path)[0] + "-buttondown.csv")
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["email", "date", "tags", "name"])
        writer.writeheader()
        writer.writerows(rows)
    return {"in": in_path, "out": out_path, "kept": kept, "dropped": dropped}




# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _read(path: str) -> str:
    with open(os.path.expanduser(path), encoding="utf-8") as fh:
        return fh.read()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("render", help="render a note into an HTML e-mail")
    r.add_argument("--file", required=True, help="Markdown/note file to render")
    r.add_argument("--out", help="Write HTML here (default: stdout)")
    r.add_argument("--subject", default="", help="Subject (used in <title>)")
    r.add_argument("--preheader", default="", help="Hidden preheader text")
    r.add_argument("--footer-note", default="You are receiving this e-mail because you subscribed.")

    s = sub.add_parser("push", help="render + create a DRAFT e-mail in Buttondown")
    s.add_argument("--file", required=True)
    s.add_argument("--subject", required=True)
    s.add_argument("--token", default=os.environ.get("BUTTONDOWN_API_KEY", ""))
    s.add_argument("--slug", default="", help="Optional URL slug for the archive")
    s.add_argument("--description", default="", help="Internal note shown in the dashboard")
    s.add_argument(
        "--email-type",
        default="regular",
        choices=("regular", "premium"),
        help="Buttondown e-mail type (premium = paid-subscriber only)",
    )
    s.add_argument("--preheader", default="")
    s.add_argument("--dry-run", action="store_true", help="Render + print JSON, no HTTP")

    m = sub.add_parser("migrate", help="MailerLite subscriber CSV -> Buttondown import CSV")
    m.add_argument("--in", dest="in_path", required=True, help="MailerLite CSV export")
    m.add_argument("--out", default="", help="Output CSV (default: <in>-buttondown.csv)")
    m.add_argument(
        "--keep-bad",
        action="store_true",
        help="Also keep unsubscribed/bounced/junk contacts (not recommended)",
    )

    i = sub.add_parser("import", help="upload a prepared CSV to Buttondown's importer")
    i.add_argument("--file", required=True)
    i.add_argument("--token", default=os.environ.get("BUTTONDOWN_API_KEY", ""))
    i.add_argument("--source", default="", help="Optional source hint, e.g. mailerlite")
    i.add_argument("--dry-run", action="store_true", help="Show the request, no HTTP")
    return p


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    md = _read(args.file) if args.command in ("render", "push") else ""

    if args.command == "render":
        out = render_email(
            md,
            subject=args.subject,
            preheader=args.preheader,
            footer_note=args.footer_note,
        )
        if args.out:
            with open(os.path.expanduser(args.out), "w", encoding="utf-8") as fh:
                fh.write(out)
            print(f"Wrote {args.out} ({len(out)} bytes)")
        else:
            sys.stdout.write(out)
        return 0

    if args.command == "push":
        html_body = render_email(md, subject=args.subject, preheader=args.preheader)
        if args.dry_run:
            print(
                json.dumps(
                    {
                        "provider": "buttondown",
                        "endpoint": f"{BUTTONDOWN_API}/emails",
                        "status": "draft",
                        "subject": args.subject,
                        "bytes": len(html_body),
                        "preview": html_body[:220],
                    },
                    indent=2,
                )
            )
            return 0
        if not args.token:
            print("error: --token (or BUTTONDOWN_API_KEY) is required", file=sys.stderr)
            return 2
        try:
            result = push_buttondown(html_body, args)
        except PushError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2))
        return 0

    try:
        if args.command == "migrate":
            print(
                json.dumps(
                    mailerlite_csv_to_buttondown(args.in_path, args.out, args.keep_bad),
                    indent=2,
                )
            )
            return 0
        if args.command == "import":
            if args.dry_run:
                print(
                    json.dumps(
                        {
                            "endpoint": f"{BUTTONDOWN_API}/imports",
                            "file": os.path.expanduser(args.file),
                            "source": args.source or None,
                        },
                        indent=2,
                    )
                )
                return 0
            if not args.token:
                print("error: --token (or BUTTONDOWN_API_KEY) is required", file=sys.stderr)
                return 2
            print(json.dumps(submit_import(args.file, args), indent=2))
            return 0
    except PushError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
