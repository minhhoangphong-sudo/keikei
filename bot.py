"""Kei Discord bot entry point. Feature implementations live in tools/."""
import asyncio
import os
import sys

# Make print-based diagnostics visible immediately in hosted service logs.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True)

import aiohttp
import discord
from discord import app_commands
from aiohttp import web

from tools.ai import LLMError
from tools.assistant import ask_llm
from tools.commands import register_commands
from tools.config import SUPERUSERS, TOKEN
from tools.storage import db, mark_replied, save, set_session, setup_schema
from tools.text import split_message


class KeiBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(
            intents=intents,
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=True, replied_user=False))
        self.tree = app_commands.CommandTree(self)
        self.http_session = None

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=120))
        set_session(self.http_session)
        await setup_schema()
        await self.tree.sync()

    async def close(self):
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()


bot = KeiBot()
register_commands(bot, SUPERUSERS)


async def notify_debug(message, reply_message, model):
    """DM opted-in superusers model metadata and links, never message contents."""
    try:
        enabled = await db("SELECT user FROM debug_notify")
    except Exception as error:
        print("debug preference lookup failed:", repr(error))
        return
    source_link = message.jump_url
    reply_link = reply_message.jump_url if reply_message else "No reply link available"
    for (user_id,) in enabled:
        try:
            user = bot.get_user(int(user_id)) or await bot.fetch_user(int(user_id))
            await user.send(
                f"**Kei reply diagnostics**\n"
                f"Model: `{discord.utils.escape_markdown(str(model))}`\n"
                f"Triggered by: {source_link}\n"
                f"Kei's reply: {reply_link}")
        except (discord.Forbidden, discord.NotFound) as error:
            print(f"could not DM debug info to {user_id}:", repr(error))
        except Exception as error:
            print(f"debug DM failed for {user_id}:", repr(error))


@bot.event
async def on_message(message):
    if message.author.bot and message.author != bot.user:
        return
    if not message.guild and str(message.author.id) in SUPERUSERS:
        if await db("SELECT 1 FROM debug WHERE user=?", message.author.id):
            return

    try:
        await save(message)
    except Exception as error:
        print("save failed:", error)

    if message.author == bot.user or (
            message.guild and bot.user not in message.mentions):
        return

    try:
        async with message.channel.typing():
            answer, model_used = await ask_llm(message, bot.http_session)
        first, *rest = split_message(answer) or ["..."]
        sent_reply = await message.reply(first)
        for part in rest:
            await message.channel.send(part)
        await mark_replied(message)
        await notify_debug(message, sent_reply, model_used)
    except LLMError:
        sent_reply = await message.reply("The AI service is busy or out of quota. Try again later.")
        await mark_replied(message)
        await notify_debug(message, sent_reply, "unavailable (all configured models failed)")
    except Exception as error:
        print("reply failed:", repr(error))
        sent_reply = await message.reply("Something went wrong, try again in a minute.")
        await mark_replied(message)
        await notify_debug(message, sent_reply, "error before a model reply was recorded")


@bot.event
async def on_raw_message_delete(payload):
    await db("DELETE FROM messages WHERE id=?", payload.message_id)


@bot.event
async def on_raw_message_edit(payload):
    content = payload.data.get("content")
    if content is not None:
        await db("UPDATE messages SET content=? WHERE id=?", content, payload.message_id)


async def main():
    app = web.Application()
    app.router.add_get("/", lambda _: web.Response(text="ok"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(
        runner, "0.0.0.0", int(os.getenv("PORT", 10000))).start()
    discord.utils.setup_logging()

    # Keep Render's health endpoint alive if Discord temporarily blocks login.
    # A short exponential backoff avoids tight restart/login loops that can
    # extend a Cloudflare rate limit.
    delay = 60
    try:
        while True:
            try:
                # Separate login from connect so a failed login does not close
                # the Client; discord.py clients cannot be restarted after close.
                await bot.login(TOKEN)
                break
            except discord.HTTPException as error:
                if error.status != 429:
                    raise
                print(
                    f"Discord login was rate-limited (HTTP 429); "
                    f"retrying in {delay} seconds."
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 900)
        await bot.connect(reconnect=True)
    finally:
        await bot.close()


if __name__ == "__main__":
    asyncio.run(main())
