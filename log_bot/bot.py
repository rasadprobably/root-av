import os
from datetime import datetime
from pathlib import Path

import discord
from discord.ext import commands
from dotenv import load_dotenv


# =========================
# Load .env
# =========================
ENV_PATH = Path(__file__).with_name(".env")
load_dotenv(dotenv_path=ENV_PATH, override=True)

DISCORD_TOKEN = (os.getenv("DISCORD_TOKEN") or "").strip()
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID") or "0")

if not DISCORD_TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN in .env")
if LOG_CHANNEL_ID == 0:
    raise RuntimeError(
        "Missing/invalid LOG_CHANNEL_ID in .env (must be a channel ID number)")

print("Loaded .env from:", ENV_PATH)
print("LOG_CHANNEL_ID:", LOG_CHANNEL_ID)


# =========================
# Intents
# =========================
intents = discord.Intents.default()
# needed to capture message content (when cached)
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


def get_log_channel(guild: discord.Guild):
    ch = guild.get_channel(LOG_CHANNEL_ID)
    return ch if isinstance(ch, discord.TextChannel) else None


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@bot.event
async def on_message(message: discord.Message):
    # No message saving/logging. Keep only for commands.
    if message.author.bot:
        return
    await bot.process_commands(message)


@bot.event
async def on_message_delete(message: discord.Message):
    # Ignore bot deletes
    if message.author and message.author.bot:
        return

    if not message.guild:
        return

    log_ch = get_log_channel(message.guild)
    if not log_ch:
        return

    # If the message wasn't cached, content can be empty. That's normal.
    content = message.content if message.content else "(content not available — not cached)"
    author = message.author
    channel = message.channel

    embed = discord.Embed(
        title="🗑️ Message Deleted",
        timestamp=datetime.utcnow()
    )

    if author:
        embed.add_field(
            name="User", value=f"{author} ({author.id})", inline=False)
    else:
        embed.add_field(name="User", value="Unknown", inline=False)

    embed.add_field(
        name="Channel",
        value=f"#{getattr(channel, 'name', 'unknown')} ({channel.id})",
        inline=False
    )

    embed.add_field(name="Content", value=content[:1000], inline=False)

    if message.attachments:
        urls = "\n".join(a.url for a in message.attachments)
        embed.add_field(name="Attachments", value=urls[:1000], inline=False)

        # Optional: show the first attachment as the embed image if it looks like an image
        first = message.attachments[0]
        if first.content_type and first.content_type.startswith("image/"):
            embed.set_image(url=first.url)

    await log_ch.send(embed=embed)


@bot.command(name="ping")
async def ping(ctx: commands.Context):
    await ctx.reply("pong")


@bot.command(name="setlog")
@commands.has_permissions(administrator=True)
async def setlog(ctx: commands.Context, channel: discord.TextChannel):
    global LOG_CHANNEL_ID
    LOG_CHANNEL_ID = channel.id
    await ctx.reply(
        f"Log channel set to {channel.mention}.\n"
        f"Update your .env to persist:\n"
        f"`LOG_CHANNEL_ID={channel.id}`"
    )


bot.run(DISCORD_TOKEN)
