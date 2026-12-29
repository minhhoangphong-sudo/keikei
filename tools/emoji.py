"""Custom server emoji markup validation and repair."""
import re


def fix_emoji_markup(text, guild):
    if guild is None:
        return text
    by_id = {str(emoji.id): str(emoji) for emoji in guild.emojis}
    by_name = {emoji.name.lower(): str(emoji) for emoji in guild.emojis}
    text = re.sub(r"<a?:@(?:\\w+:)?(\\d+):?>",
                  lambda match: by_id.get(match.group(1), ""), text)
    text = re.sub(r"<a?:([A-Za-z0-9_]+):>",
                  lambda match: by_name.get(match.group(1).lower(), match.group(0)), text)
    return re.sub(
        r"(?<![A-Za-z0-9_]):([A-Za-z0-9_]{2,}):(?![A-Za-z0-9_])",
        lambda match: by_name.get(match.group(1).lower(), match.group(0)), text)
