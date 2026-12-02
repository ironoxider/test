"""Formatted emails to requesters: simple formatting in what IT types, and an HTML signature.

What you type (replies, the automatic reply, the closing email) can use a little formatting,
the same marks many chat apps use:

    **bold**   *italic*   [link text](https://...)   - bullet list   1. numbered list   ## Heading

Everything else is shown as typed (any HTML typed into a message is shown as text, not run).
The signature is HTML you can edit on Help Desk → Email setup; {logo} puts the school seal in it.
Each email also carries a plain-text copy for mail apps that don't show HTML.
"""

import html
import os
import re

from flask import current_app

import app_settings

LOGO_CID = "hudson-logo"
LOGO_FILE = "email-logo.png"

DEFAULT_SIGNATURE = """<table role="presentation" cellpadding="0" cellspacing="0" style="margin-top:18px;border-top:3px solid #a71e2f">
  <tr>
    <td style="padding:12px 14px 0 0;vertical-align:top">{logo}</td>
    <td style="padding-top:12px;font-family:Arial,Helvetica,sans-serif;font-size:13px;line-height:1.45;color:#333">
      <strong>{name}</strong><br>
      {team}<br>
      <span style="color:#a71e2f;font-weight:bold">{school}</span><br>
      <span style="color:#777">Hoboken, New Jersey</span>
    </td>
  </tr>
</table>"""
SIGNATURE_PLACEHOLDERS = {
    "name": "who is replying (left out of automatic emails)", "team": "the name on emails sent",
    "school": "The Hudson School", "logo": "the school seal (a small picture)",
}
BODY_STYLE = "font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.5;color:#1d1d22"

_LINK_RE = re.compile(r"\[([^\]\n]+)\]\(((?:https?://|mailto:)[^\s)]+)\)|(https?://[^\s<>()]+[^\s<>().,;:!?'\"])")
_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC_RE = re.compile(r"(?<![*\w])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![*\w])")
_BULLET_RE = re.compile(r"^\s*[-*•]\s+(.*)$")
_NUMBER_RE = re.compile(r"^\s*\d{1,3}[.)]\s+(.*)$")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+)$")


# ---------------------------------------------------------------- formatting what IT types


def _emphasis(escaped):
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    return _ITALIC_RE.sub(r"<em>\1</em>", escaped)


def inline_html(text):
    """One line: escape it, then links, **bold** and *italic*."""
    out, last = [], 0
    for m in _LINK_RE.finditer(text):
        out.append(_emphasis(html.escape(text[last:m.start()])))
        label, url = (m.group(1), m.group(2)) if m.group(2) else (m.group(3), m.group(3))
        out.append(f'<a href="{html.escape(url)}" style="color:#a71e2f">{_emphasis(html.escape(label))}</a>')
        last = m.end()
    out.append(_emphasis(html.escape(text[last:])))
    return "".join(out)


def to_html(text):
    """The message body as HTML (paragraphs, line breaks, lists, headings)."""
    parts = []
    for block in re.split(r"\n[ \t]*\n", (text or "").strip().replace("\r\n", "\n")):
        lines = [line.rstrip() for line in block.split("\n")]
        i = 0
        while i < len(lines):
            line = lines[i]
            heading = _HEADING_RE.match(line)
            if heading:
                size = {1: "20px", 2: "17px", 3: "15px"}[len(heading.group(1))]
                parts.append(f'<p style="margin:0 0 8px;font-size:{size};font-weight:bold">{inline_html(heading.group(2))}</p>')
                i += 1
                continue
            for pattern, tag in ((_BULLET_RE, "ul"), (_NUMBER_RE, "ol")):
                if pattern.match(line):
                    items = []
                    while i < len(lines) and pattern.match(lines[i]):
                        items.append(f"<li>{inline_html(pattern.match(lines[i]).group(1))}</li>")
                        i += 1
                    parts.append(f'<{tag} style="margin:0 0 12px;padding-left:24px">{"".join(items)}</{tag}>')
                    break
            else:
                run = []
                while i < len(lines) and not (_HEADING_RE.match(lines[i]) or _BULLET_RE.match(lines[i])
                                               or _NUMBER_RE.match(lines[i])):
                    run.append(inline_html(lines[i]))
                    i += 1
                if any(run):
                    parts.append('<p style="margin:0 0 12px">' + "<br>".join(run) + "</p>")
    return "".join(parts)


def to_text(text):
    """The plain-text copy: [text](link) becomes "text (link)" and ** and * marks go."""
    def link(m):
        if m.group(2):
            return m.group(1) if m.group(1) == m.group(2) else f"{m.group(1)} ({m.group(2)})"
        return m.group(0)
    out = _LINK_RE.sub(link, (text or "").strip().replace("\r\n", "\n"))
    out = _BOLD_RE.sub(r"\1", out)
    out = _ITALIC_RE.sub(r"\1", out)
    return re.sub(r"^#{1,3}\s+", "", out, flags=re.M)


# ---------------------------------------------------------------- the signature


def config():
    data = app_settings.load(current_app.config["SETTINGS_PATH"])
    return {"mail_html": data.get("mail_html", True), "mail_signature_on": data.get("mail_signature_on", True),
            "mail_signature": data.get("mail_signature") or ""}


def signature_html(template, name, cfg, logo_src=f"cid:{LOGO_CID}"):
    values = {"name": html.escape(name or ""), "team": html.escape(cfg.get("mail_from_name") or "IT Help Desk"),
              "school": html.escape(app_settings.SCHOOL_NAME),
              "logo": (f'<img src="{logo_src}" width="64" height="64" alt="{html.escape(app_settings.SCHOOL_NAME)}"'
                       ' style="display:block;border:0">')}
    filled = re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)),
                    (template or "").strip() or DEFAULT_SIGNATURE)
    # Drop what's left empty (e.g. <strong>{name}</strong><br> in an automatic email).
    return re.sub(r"<(strong|b|em|i|span)\b[^>]*>\s*</\1>\s*(<br\s*/?>)?", "", filled)


def html_to_plain(markup):
    """The signature's text: spacing in the HTML source counts for nothing, as in a browser."""
    import mailsync
    text = mailsync.html_to_text(re.sub(r"\s+", " ", markup))
    return "\n".join(line.strip() for line in text.split("\n") if line.strip())


def compose(body, cfg, name=None, logo_src=f"cid:{LOGO_CID}", fmt=None):
    """(plain text, HTML or None) for an email to a requester: the body, then the signature."""
    fmt = fmt or config()
    sig_html = signature_html(fmt["mail_signature"], name, cfg, logo_src) if fmt["mail_signature_on"] else ""
    sig_text = html_to_plain(sig_html) if sig_html else ""
    text = to_text(body) + (f"\n\n{sig_text}" if sig_text else "")
    if not fmt["mail_html"]:
        return text, None
    markup = f'<div style="{BODY_STYLE}">{to_html(body)}{sig_html}</div>'
    return text, markup


def logo_bytes():
    path = os.path.join(current_app.static_folder, LOGO_FILE)
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def add_html(msg, markup):
    """Add the HTML version to an EmailMessage, with the seal as an inline picture if it's used."""
    msg.add_alternative(markup, subtype="html")
    if f"cid:{LOGO_CID}" in markup:
        data = logo_bytes()
        if data:
            # "inline", not an attachment: mail apps show it where the signature puts it.
            msg.get_payload()[1].add_related(data, maintype="image", subtype="png", cid=f"<{LOGO_CID}>",
                                             disposition="inline", filename="hudson-logo.png")
