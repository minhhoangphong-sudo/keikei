"""Kei Discord bot entry point. Feature implementations live in tools/."""
import asyncio
import os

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
            answer = await ask_llm(message, bot.http_session)
        first, *rest = split_message(answer) or ["..."]
        await message.reply(first)
        for part in rest:
            await message.channel.send(part)
        await mark_replied(message)
    except LLMError:
        await message.reply("The AI service is busy or out of quota. Try again later.")
        await mark_replied(message)
    except Exception as error:
        print("reply failed:", repr(error))
        await message.reply("Something went wrong, try again in a minute.")
        await mark_replied(message)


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
    async with bot:
        await bot.start(TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
