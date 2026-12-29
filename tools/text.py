"""Discord message formatting helpers."""
import re

LIMIT = 1900  # Discord allows 2000; leave room to close code blocks


def _cut_point(text, room):
    """Best place to cut: paragraph, line, sentence, then word."""
    head = text[:room]
    for marker in ("\n\n", "\n", ". ", "! ", "? ", "。", "！", "？", " "):
        index = head.rfind(marker)
        if index > room // 2:
            return index + len(marker)
    # No natural break: at least do not cut through a ping or emoji.
    start = head.rfind("<")
    if start > room // 2 and ">" not in head[start:]:
        return start
    return room


def split_message(text, limit=LIMIT):
    """Split a long reply into parts, keeping code blocks intact."""
    parts = []
    while len(text) > limit:
        cut = _cut_point(text, limit - 4)
        part, text = text[:cut].rstrip(), text[cut:].lstrip("\n")
        if part.count("```") % 2:  # inside a code block: close and reopen
            language = re.findall(r"```(\w{0,20})", part)[-1]
            part += "\n```"
            text = f"```{language}\n{text}"
        parts.append(part)
    if text.strip():
        parts.append(text)
    return parts
