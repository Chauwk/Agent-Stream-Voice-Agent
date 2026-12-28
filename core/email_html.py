"""
HTML layout for the emails the voice agent writes with its send_email tool.

The agent still writes plain text. This wraps that text in a clean, email-safe
HTML design (inline styles, table layout) so it looks good in Gmail/Outlook.
The plain text is always sent too, for mail apps that do not show HTML.

Text rules understood:
- blank line            -> new paragraph
- line starting "- "    -> bullet point (consecutive ones form one list)
- line ending with ":"  -> small bold heading before a list
"""

import html

_ACCENT = "#1e40af"   # header / heading colour
_TEXT = "#1f2937"
_MUTED = "#6b7280"
_FONT = "Arial, Helvetica, sans-serif"


def _blocks(text: str):
    """Split plain text into ('p', [lines]) / ('ul', [items]) blocks."""
    blocks, para, items = [], [], []

    def flush_para():
        if para:
            blocks.append(("p", para[:]))
            para.clear()

    def flush_items():
        if items:
            blocks.append(("ul", items[:]))
            items.clear()

    for raw in (text or "").replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if not line:
            flush_para()
            flush_items()
        elif line.startswith(("- ", "* ", "• ")):
            flush_para()
            items.append(line[2:].strip())
        else:
            flush_items()
            para.append(line)
    flush_para()
    flush_items()
    return blocks


def render_email_html(body: str, subject: str = "") -> str:
    """Return a complete HTML email for the given plain-text body."""
    parts = []
    for kind, lines in _blocks(body):
        if kind == "ul":
            lis = "".join(
                f'<li style="margin:0 0 6px 0;">{html.escape(x)}</li>' for x in lines
            )
            parts.append(
                f'<ul style="margin:0 0 16px 0;padding-left:22px;color:{_TEXT};'
                f'font-size:15px;line-height:1.55;">{lis}</ul>'
            )
        elif len(lines) == 1 and lines[0].endswith(":") and len(lines[0]) <= 120:
            parts.append(
                f'<p style="margin:4px 0 8px 0;color:{_ACCENT};font-size:15px;'
                f'font-weight:bold;">{html.escape(lines[0])}</p>'
            )
        else:
            inner = "<br>".join(html.escape(x) for x in lines)
            parts.append(
                f'<p style="margin:0 0 16px 0;color:{_TEXT};font-size:15px;'
                f'line-height:1.6;">{inner}</p>'
            )

    title = html.escape(subject or "")
    title_row = (
        f'<tr><td style="background:{_ACCENT};padding:20px 28px;">'
        f'<div style="color:#ffffff;font-family:{_FONT};font-size:19px;font-weight:bold;'
        f'line-height:1.35;">{title}</div></td></tr>'
        if title else
        f'<tr><td style="background:{_ACCENT};height:6px;font-size:0;line-height:0;">&nbsp;</td></tr>'
    )

    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"></head>'
        f'<body style="margin:0;padding:0;background:#f3f4f6;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="background:#f3f4f6;padding:24px 12px;"><tr><td align="center">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="max-width:620px;background:#ffffff;border-radius:10px;overflow:hidden;'
        f'border:1px solid #e5e7eb;font-family:{_FONT};">'
        f'{title_row}'
        f'<tr><td style="padding:26px 28px 10px 28px;font-family:{_FONT};">{"".join(parts)}</td></tr>'
        f'<tr><td style="padding:14px 28px 22px 28px;border-top:1px solid #e5e7eb;'
        f'color:{_MUTED};font-family:{_FONT};font-size:12px;line-height:1.5;">'
        f'You received this email because you asked for these details during a call with us. '
        f'Simply reply to this email if you have any questions.</td></tr>'
        f'</table></td></tr></table></body></html>'
    )
