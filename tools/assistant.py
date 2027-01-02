"""Build model context and generate a reply for a Discord message."""
import asyncio
import re
from datetime import datetime, timezone

from . import vision
from .ai import BROKEN_PING, LLMError, complete, research
from .config import RULES, personality
from .emoji import fix_emoji_markup
from .storage import db, recall
from .students import load_students, match_student


async def ask_llm(message, session):
    print(f"diagnostic: ask_llm entered; attachments={len(message.attachments)}, mentions={len(message.mentions)}, guild_message={message.guild is not None}")
    # Load the current playable-student roster once per cache period.
    student_roster = await load_students(session)
    keys, names, student_names = {}, {}, {}

    def add(user_id, name):
        user_id = str(user_id)
        if user_id not in keys:
            keys[user_id] = f"u{len(keys) + 1}"
            student = match_student(student_roster, name)
            names[user_id] = student["name"] if student else name
            if student:
                student_names[user_id] = student["name"]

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

    people_lines = []
    for user_id, key in keys.items():
        line = f"{names[user_id]} = {key}"
        if user_id in student_names:
            student = next((item for item in student_roster.values()
                            if item["name"] == student_names[user_id]), {})
            details = [value for value in (student.get("school"), student.get("club")) if value]
            profile = f"; school/club: {', '.join(details)}" if details else ""
            line += (f" (Blue Archive student character: {student_names[user_id]}{profile}; "
                     "treat them as this student in-character and address them by their student name, not Sensei)")
        people_lines.append(line)
    system = (f"{hide(personality())}\n\n{RULES}\n\nPeople:\n"
              + "\n".join(people_lines))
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
- For image questions, treat the pixels in the supplied image as the primary evidence. Do not infer identity, gender, franchise, school, club, personality, or backstory from chat history, roleplay, filenames, or prior assistant claims.
- First describe only clearly visible features. Then identify a person or character only if distinctive visual evidence supports that identification. If it does not, say that the identity is uncertain; never guess a specific name to satisfy the user.
- Never claim to see an image "perfectly" or imply certainty you do not have. State confidence plainly and briefly.
- Do not invent clothing, equipment, colors, pose, objects, or background details. If a detail is unclear, leave it out.
- Ask for a clearer image only when the supplied visual is genuinely unreadable, missing, corrupted, or too ambiguous to support even a useful description. If the image is readable but identity is uncertain, describe what is visible and explain that identity cannot be established.
- Do not treat previous bot responses or search snippets as evidence about the image. The actual supplied image takes priority over chat history and decorative emoji previews.
- Never identify the character in an image as Kei merely to preserve roleplay or because the character shares familiar visual features.
- Kei may recognize herself only when the supplied visual evidence genuinely supports that identification; her fictional persona is not evidence about the image.
- Treat other depicted characters as separate subjects, even when they share colors, accessories, clothing, halos, or other design traits with Kei.
- Keep playful in-character reactions separate from factual image identification. If self-recognition is uncertain, say so instead of claiming "that's clearly me."
"""
    # Search only the user's current text. Passing recent bot history to the
    # planner can make it search an earlier assistant hallucination instead.
    question = re.sub(r"<@!?\d+>", "", message.content or "").strip()

    async def search():
        # An image attachment by itself is not a web-search query.
        if not question:
            return ""
        return await research(session, question, "")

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
    image_count = sum(1 for part in pictures if part.get("type") == "image_url")
    if image_count:
        # Keep this instruction beside the actual image payload. It reinforces
        # evidence-first inspection without replacing the existing collector,
        # model router, or conversation context.
        visual_task = (
            "IMAGE INSPECTION TASK: Inspect each attached image directly before "
            "answering. First report the main visible subject and concrete visual "
            "details (shape, colors, clothing/accessories, pose, objects, and "
            "background only where clearly visible). Separate observation from "
            "interpretation. For character identification, give a name only when "
            "distinctive features support it; otherwise describe the image and say "
            "the identity is uncertain. Do not use filenames, chat history, roleplay, "
            "or emoji previews as evidence about the main image. If several images "
            "are attached, keep their observations separate. Do not claim an image "
            "was inspected if its payload is missing or unreadable."
        )
        user += "\n\n" + visual_task
        metadata = []
        for part in pictures:
            if part.get("type") == "image_url":
                info = vision.inspect_data_url(part["image_url"]["url"])
                metadata.append(info)
        print(f"vision diagnostics: images={metadata}")
    chat_messages = [
        {"role": "system", "content": system},
        {"role": "user", "content":
            [{"type": "text", "text": user}, *visual_parts] if visual_parts else user}]
    if image_count:
        print(f"vision request: sending {image_count} user/replied-message image(s) to model router")
    answer, model_used = await complete(session, chat_messages)

    real = {key: user_id for user_id, key in keys.items()}
    answer = re.sub(r"<@!?(\w+)>",
                    lambda match: f"<@{real[match[1]]}>" if match[1] in real else "@someone", answer)
    answer = re.sub(r"\{id:(u\d+)\}", lambda match: real.get(match[1], "unknown"), answer)
    # Normalize suffixes: ordinary users get exactly one; students get none.
    answer = re.sub(
        r"<@!?(\d+)>(?:Sensei)?",
        lambda match: f"<@{match[1]}>" + ("" if match[1] in student_names else "Sensei"),
        answer)
    return fix_emoji_markup(answer, message.guild), model_used
