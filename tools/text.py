"""Discord message formatting helpers."""


def shorten(text, limit=2000):
    """Fit a reply to Discord's message limit at a natural boundary."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    for marker in ("\\n\\n", "\\n", ". ", "! ", "? ", "。", " "):
        index = head.rfind(marker)
        if index > limit // 2:
            return head[:index + len(marker)].rstrip()
    return head
