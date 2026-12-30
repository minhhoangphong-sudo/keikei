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
    print(f"diagnostic: ask_llm entered; attachments={len(message.attachments)}, mentions={len(message.mentions)}, guild_message={message.guild is not None}")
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
    system += """

FACTUAL ACCURACY AND SOURCE DISCIPLINE:
- Treat web search excerpts as leads, not proof. They can be incomplete, outdated, mislabelled, or contradictory.
- Never invent names, titles, group names, member lists, dates, quotes, numbers, or lore to fill gaps.
- Before stating a specific fact, make sure a retrieved source explicitly supports that exact claim. Do not infer a full roster from a partial list or turn a descriptive phrase into an official group name.
- Prefer official announcements, official game sites, developer/publisher material, and primary sources. Use reputable secondary sources only when primary sources are unavailable.
- If sources do not establish the answer, say what could not be verified. If sources disagree, explain the disagreement rather than silently choosing a version.
- Do not attach a source link to a claim unless that source actually supports the claim. Never fabricate citations or imply that a search result confirmed something it did not.
- Separate visible observations from guesses when discussing images, but do not let uncertainty prevent a useful answer.
- ALWAYS inspect and describe the actual supplied image first. If it is visibly readable, give concrete observations about the subject, colors, clothing, pose, objects, and background before attempting identification.
- Make a best-effort identification when the image contains enough recognizable information. Give the most likely answer and briefly state confidence; if useful, mention one plausible alternative. Do not demand a clearer image merely because absolute certainty is unavailable.
- Use calibrated wording such as "This looks like...", "I think that's...", or "I'm fairly sure..." when identification is likely but not certain. A tentative, evidence-based answer is better than refusing to answer.
- Ask for a clearer image only when the supplied visual is genuinely unreadable, missing, corrupted, or too ambiguous to support even a useful description. Never claim that you cannot see details that are plainly visible.
- If identity is uncertain, still answer what can be established from the image and explain exactly what remains uncertain. Do not fabricate details.
- The user's actual image or attachment is more important than decorative emoji previews. Analyze the supplied image itself before drawing conclusions.
"""
    question = re.sub(r"<@!?\d+>", "", vision.describe(message)).strip()

    async def search():
        if not question:
            return ""
        return await research(session, question, hide(lines(history[:6])))

    # These don't depend on each other, so run them at the same time.
    emoji_ids = [eid for _, _, eid in vision.EMOJI.findall(message.content)]
    print(f"diagnostic: about to call vision.collect; attachments={len(message.attachments)}")
    found, (emoji_text, emoji_previews), pictures = await asyncio.gather(
        search(),
        vision.emoji_catalog(message.guild, session, preview_ids=emoji_ids),
        vision.collect(message, session))
    user += found
    if emoji_text:
        user += "\n\n" + emoji_text
    visual_parts = [*pictures, *emoji_previews]
    chat_messages = [
        {"role": "system", "content": system},
        {"role": "user", "content":
            [{"type": "text", "text": user}, *visual_parts] if visual_parts else user}]
    if pictures:
        print(f"vision request: sending {sum(1 for part in pictures if part.get('type') == 'image_url')} user/replied-message image(s) to model router")
    answer, model_used = await complete(session, chat_messages)

    real = {key: user_id for user_id, key in keys.items()}
    answer = re.sub(r"<@!?(\w+)>",
                    lambda match: f"<@{real[match[1]]}>" if match[1] in real else "@someone", answer)
    answer = re.sub(r"\{id:(u\d+)\}", lambda match: real.get(match[1], "unknown"), answer)
    return fix_emoji_markup(answer, message.guild), model_used
