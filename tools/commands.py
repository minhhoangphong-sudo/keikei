"""Slash commands and the superuser debug panel."""
from typing import Literal

import discord
from discord import app_commands

from .storage import db


def register_commands(bot, superusers):
    ai = app_commands.Group(name="ai", description="AI settings")
    memory = app_commands.Group(name="memory", description="AI memory", parent=ai)

    async def mark_cleared(user, scope, upto):
        await db("INSERT OR REPLACE INTO cleared VALUES(?,?,?)", user, scope, upto)

    @memory.command(name="clear", description="Clear what the AI remembers about you")
    async def memory_clear(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if interaction.guild_id:
            scope = interaction.guild_id
            await db("DELETE FROM messages WHERE guild=? AND author=?", scope, interaction.user.id)
        else:
            scope = "dm"
            await db("DELETE FROM messages WHERE guild='dm' AND channel=?", interaction.channel_id)
        await mark_cleared(interaction.user.id, scope, interaction.id)
        await interaction.followup.send("Cleared your memory.", ephemeral=True)

    @memory.command(name="delete", description="Delete all AI memory of this server")
    async def memory_delete(interaction: discord.Interaction):
        if not interaction.guild_id:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return
        if not (str(interaction.user.id) in superusers or interaction.permissions.manage_guild):
            await interaction.response.send_message("Only superusers or server managers can do that.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await db("DELETE FROM messages WHERE guild=?", interaction.guild_id)
        await mark_cleared("*", interaction.guild_id, interaction.id)
        await interaction.followup.send("Deleted this server's memory.", ephemeral=True)

    @memory.command(name="truereset", description="Delete ALL AI memory, DMs included")
    async def memory_truereset(interaction: discord.Interaction):
        if str(interaction.user.id) not in superusers:
            await interaction.response.send_message("Only superusers can do that.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await db("DELETE FROM messages")
        await db("DELETE FROM cleared")
        await mark_cleared("*", "*", interaction.id)
        await interaction.followup.send("All memory has been deleted.", ephemeral=True)

    @ai.command(name="debug", description="DM model and message-link diagnostics to you")
    async def ai_debug(interaction: discord.Interaction, toggle: Literal["on", "off"]):
        if str(interaction.user.id) not in superusers:
            await interaction.response.send_message(
                "Only configured superusers can use this command.", ephemeral=True)
            return
        if toggle == "on":
            await db("INSERT OR IGNORE INTO debug_notify VALUES(?)", interaction.user.id)
            message = "Reply diagnostics enabled. I'll DM you the model used and links to the triggering message and my reply whenever I respond."
        else:
            await db("DELETE FROM debug_notify WHERE user=?", interaction.user.id)
            message = "Reply diagnostics disabled."
        await interaction.response.send_message(message, ephemeral=True)

    bot.tree.add_command(ai)

    async def send_list(interaction, title, entries):
        pages, page = [], ""
        for entry in entries or ["Nothing yet."]:
            if len(page) + len(entry) > 3800:
                pages.append(page)
                page = ""
            page += entry + "\n\n"
        pages.append(page)
        for number, page_text in enumerate(pages, 1):
            embed = discord.Embed(title=f"{title} ({number}/{len(pages)})",
                                  description=page_text, color=discord.Color.blurple())
            await interaction.followup.send(embed=embed, ephemeral=True)

    class DebugPanel(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=900)

        async def interaction_check(self, interaction):
            return str(interaction.user.id) in superusers

        @discord.ui.button(label="Fetch guild metadata", style=discord.ButtonStyle.primary)
        async def guilds(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.defer(ephemeral=True)
            entries = []
            for guild in bot.guilds:
                joined = guild.me.joined_at if guild.me else None
                entries.append(
                    f"**{discord.utils.escape_markdown(guild.name)}**\n"
                    f"ID: `{guild.id}`\nOwner: <@{guild.owner_id}> (`{guild.owner_id}`)\n"
                    f"Members: {guild.member_count}\n"
                    f"Channels: {len(guild.text_channels)} text, {len(guild.voice_channels)} voice\n"
                    f"Roles: {len(guild.roles)}, boost level {guild.premium_tier}\n"
                    f"Created: {discord.utils.format_dt(guild.created_at, 'D')}\n"
                    f"Bot joined: {discord.utils.format_dt(joined, 'D') if joined else 'unknown'}")
            await send_list(interaction, f"Servers: {len(bot.guilds)}", entries)

        @discord.ui.button(label="Fetch users", style=discord.ButtonStyle.secondary)
        async def users(self, interaction: discord.Interaction, button: discord.ui.Button):
            await interaction.response.defer(ephemeral=True)
            rows = await db(
                "SELECT author, name, COUNT(*), MAX(CAST(id AS INTEGER)) "
                "FROM messages WHERE guild='dm' AND author<>? "
                "GROUP BY author ORDER BY 4 DESC", bot.user.id)
            entries = [
                f"**{discord.utils.escape_markdown(name)}** (`{author}`)\n"
                f"Saved messages: {count}, last: "
                f"{discord.utils.format_dt(discord.utils.snowflake_time(int(last)), 'R')}"
                for author, name, count, last in rows]
            await send_list(interaction, f"DM users: {len(rows)}", entries)

    @bot.tree.command(description="Superuser debug mode (DM only)")
    @app_commands.allowed_contexts(guilds=False, dms=True, private_channels=False)
    async def debug(interaction: discord.Interaction, mode: Literal["on", "off"]):
        if interaction.guild_id or str(interaction.user.id) not in superusers:
            await interaction.response.send_message(
                "Only superusers can use this, in the bot's DMs.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        if mode == "off":
            await db("DELETE FROM debug WHERE user=?", interaction.user.id)
            await interaction.followup.send("Debug mode off. AI chat is back on.", ephemeral=True)
            return
        await db("INSERT OR IGNORE INTO debug VALUES(?)", interaction.user.id)
        embed = discord.Embed(
            title="Debug panel", color=discord.Color.orange(),
            description="AI chat is off in your DM. Use `/debug off` to turn it back on.")
        await interaction.followup.send(embed=embed, view=DebugPanel(), ephemeral=True)

    @bot.tree.command(name="help", description="Show the list of commands")
    async def help_command(interaction: discord.Interaction):
        embed = discord.Embed(
            title="Commands", color=discord.Color.blurple(),
            description="@mention me in a server, or just send me a DM.")
        for name, description in [
            ("/help", "Show this list"),
            ("/ai memory clear", "Clear memory about you (this server or DM)"),
            ("/ai memory delete", "Delete this server's memory (superusers, server managers)"),
            ("/ai memory truereset", "Delete all memory, DMs included (superusers)"),
            ("/ai debug on | off", "DM model and message-link diagnostics (superusers only)")]:
            embed.add_field(name=name, value=description, inline=False)
        if not interaction.guild_id and str(interaction.user.id) in superusers:
            embed.add_field(name="/debug on | off", value="Debug panel, pauses AI in your DM", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)
