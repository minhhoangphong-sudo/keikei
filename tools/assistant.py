"""Build model context and generate a reply for a Discord message."""
import asyncio
import re
from datetime import datetime, timezone

from . import vision
from .ai import BROKEN_PING, LLMError, complete, research
from .config import RULES, personality
from .emoji import fix_emoji_markup
from .storage import db, recall


async def ask_llm(message, session):
    keys, names = {}, {}

    def add(user_id, name):
        user_id = str(user_id)
        if user_id not in keys:
            keys[user_id] = f"u{len(keys) + 1}"
            names[user_id] = name

    def hide(text):
        text = BROKEN_PING.sub("", text)
        return re.sub(r"<@!?(\d+)>",
                      lambda match: f"<@{keys[match[1]]}>" if match[1] in keys else "@someone", text)

    for user in [message.author, *message.mentions]:
        add(user.id, user.display_name)

    floor, cuts = 0, {}
    for user, upto in await db(
            "SELECT user, upto FROM cleared WHERE scope IN (?, '*')",
            str(message.guild.id) if message.guild else "dm"):
        if user == "*" or (not message.guild and user == str(message.author.id)):
            floor = max(floor, int(upto))
        elif message.guild:
            cuts[user] = int(upto)

    history = []
    async for previous in message.channel.history(limit=20, before=message):
        description = vision.describe(previous)
        if not description or previous.id < floor or previous.id < cuts.get(str(previous.author.id), 0):
            continue
        for user in [previous.author, *previous.mentions]:
            add(user.id, user.display_name)
        history.append((previous.author.display_name, description[:500]))

    old = []
    for _, author, name, content in await recall(message):
        add(author, name)
        old.append((name, content[:300]))

    def lines(items):
        return "\n".join(f"{name}: {hide(vision.readable(content))}"
                         for name, content in reversed(items))

    system = (f"{hide(personality())}\n\n{RULES}\n\nPeople:\n"
              + "\n".join(f"{names[user_id]} = {key}" for user_id, key in keys.items()))
    user = (f"Older saved messages:\n{lines(old)}\n\n"
            f"Recent chat:\n{lines(history)}\n\n"
            f"Reply to {message.author.display_name}: {hide(vision.describe(message))}")
    system += f"\nToday is {datetime.now(timezone.utc).date()}."
    question = re.sub(r"<@!?\d+>", "", vision.describe(message)).strip()

    async def search():
        if not question:
            return ""
        return await research(session, question, hide(lines(history[:6])))

    # These don't depend on each other, so run them at the same time.
    found, (emoji_text, emoji_previews), pictures = await asyncio.gather(
        search(),
        vision.emoji_catalog(message.guild, session),
        vision.collect(message, session))
    user += found
    if emoji_text:
        user += "\n\n" + emoji_text
    visual_parts = [*pictures, *emoji_previews]
    chat_messages = [
        {"role": "system", "content": system},
        {"role": "user", "content":
            [{"type": "text", "text": user}, *visual_parts] if visual_parts else user}]
    try:
        answer = await complete(session, chat_messages)
    except LLMError:
        if not visual_parts:
            raise
        chat_messages[1]["content"] = (
            user + "\n\n(Visual previews were sent but you could not view them. "
            "Do not claim to have inspected them.)")
        answer = await complete(session, chat_messages)

    real = {key: user_id for user_id, key in keys.items()}
    answer = re.sub(r"<@!?(\w+)>",
                    lambda match: f"<@{real[match[1]]}>" if match[1] in real else "@someone", answer)
    answer = re.sub(r"\{id:(u\d+)\}", lambda match: real.get(match[1], "unknown"), answer)
    return fix_emoji_markup(answer, message.guild)
