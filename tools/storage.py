"""Turso database access and message-memory operations."""
import re

from .config import DB_TOKEN, DB_URL

_session = None


def set_session(session):
    global _session
    _session = session


async def db(sql, *args):
    if _session is None:
        raise RuntimeError("Database HTTP session has not been initialized.")
    body = {"requests": [
        {"type": "execute", "stmt": {"sql": sql,
         "args": [{"type": "text", "value": str(a)} for a in args]}},
        {"type": "close"}]}
    async with _session.post(
            f"{DB_URL}/v2/pipeline", json=body,
            headers={"Authorization": f"Bearer {DB_TOKEN}"}) as response:
        response.raise_for_status()
        result = (await response.json())["results"][0]
    if result["type"] == "error":
        raise RuntimeError(result["error"]["message"])
    return [[cell.get("value") for cell in row]
            for row in result["response"]["result"]["rows"]]


async def setup_schema():
    await db("""CREATE TABLE IF NOT EXISTS messages(
        id TEXT PRIMARY KEY, guild TEXT, channel TEXT,
        author TEXT, name TEXT, content TEXT)""")
    try:
        await db("ALTER TABLE messages ADD COLUMN important INTEGER NOT NULL DEFAULT 1")
    except RuntimeError as error:
        if "duplicate column name" not in str(error).lower():
            raise
    await db("""CREATE TABLE IF NOT EXISTS cleared(
        user TEXT, scope TEXT, upto TEXT, PRIMARY KEY(user, scope))""")
    await db("CREATE TABLE IF NOT EXISTS debug(user TEXT PRIMARY KEY)")
    await db("CREATE TABLE IF NOT EXISTS debug_notify(user TEXT PRIMARY KEY)")


def scope_of(guild):
    return str(guild.id) if guild else "dm"


async def trim_unimportant(scope):
    await db(
        "DELETE FROM messages WHERE guild=? AND important=0 "
        "AND id NOT IN (SELECT id FROM messages WHERE guild=? AND important=0 "
        "ORDER BY CAST(id AS INTEGER) DESC LIMIT 100)", scope, scope)


async def save(message):
    if message.content:
        await db(
            "INSERT OR REPLACE INTO messages "
            "(id, guild, channel, author, name, content, important) "
            "VALUES(?,?,?,?,?,?,0)", message.id, scope_of(message.guild),
            message.channel.id, message.author.id, message.author.display_name,
            message.content)
        await trim_unimportant(scope_of(message.guild))


async def mark_replied(message):
    await db("UPDATE messages SET important=1 WHERE id=?", message.id)


def public_channels(guild):
    return {str(channel.id) for channel in guild.text_channels
            if channel.permissions_for(guild.default_role).view_channel}


async def recall(message):
    text = re.sub(r"<[^>]+>", " ", message.content).lower()
    words = sorted(set(re.findall(r"\w{3,}", text)), key=len, reverse=True)[:5]
    if not words:
        return []
    where = " OR ".join(["content LIKE ?"] * len(words))
    rows = await db(
        f"SELECT channel, author, name, content FROM messages "
        f"WHERE guild=? AND id<>? AND ({where}) "
        f"ORDER BY CAST(id AS INTEGER) DESC LIMIT 60",
        scope_of(message.guild), message.id, *[f"%{word}%" for word in words])
    allowed = {str(message.channel.id)}
    if message.guild:
        allowed |= public_channels(message.guild)
    return [row for row in rows if row[0] in allowed][:15]
