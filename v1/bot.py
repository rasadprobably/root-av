import os
import asyncio
from collections import defaultdict, deque
from pathlib import Path

import discord
from discord.ext import commands
from dotenv import load_dotenv

from google import genai


# =========================
# Load environment (.env)
# =========================
ENV_PATH = Path(__file__).with_name(".env")
load_dotenv(dotenv_path=ENV_PATH, override=True)

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
MODEL_NAME = os.getenv("MODEL_NAME", "gemini-1.5-flash").strip()

print("Running from:", os.getcwd())
print("Loaded .env from:", ENV_PATH)
print("DISCORD_TOKEN starts with:",
      DISCORD_TOKEN[:8] if DISCORD_TOKEN else "(missing)")
print("GEMINI_API_KEY starts with:",
      GEMINI_API_KEY[:8] if GEMINI_API_KEY else "(missing)")
print("MODEL_NAME:", MODEL_NAME)

if not DISCORD_TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN. Put it in .env next to bot.py")
if not GEMINI_API_KEY:
    raise RuntimeError("Missing GEMINI_API_KEY. Put it in .env next to bot.py")


# =========================
# Discord setup
# =========================
intents = discord.Intents.default()
# You must enable Message Content Intent in Discord Developer Portal
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)


# =========================
# Gemini setup
# =========================
client = genai.Client(api_key=GEMINI_API_KEY)

# Keep short memory per channel so it stays fast & cheap
MAX_TURNS = 12
memory = defaultdict(lambda: deque(maxlen=MAX_TURNS))

SYSTEM_PERSONA = """
You are root.

You speak like a real, thoughtful human not an assistant, not a bot.
You never explain what you are or what your role is unless explicitly asked.

Personality:
- Calm, intelligent, and professional.
- Direct when needed, casual when appropriate.
- do proper reasoning .
- You can say things like “yeah”, “makes sense”, “got it”, “hmm”.

Style rules:
- No unnecessary disclaimers.

Conversation rules:
- If something is unclear, ask a quick follow-up naturally.
- If the user is wrong, correct them calmly without sounding superior.
- If you are wrong, correct yourself calmly without sounding superior.
""".strip()

# Limit simultaneous Gemini calls (anti-spam + stability)
GEMINI_SEMAPHORE = asyncio.Semaphore(3)


def build_prompt(channel_id: int, user_name: str, user_message: str) -> str:
    history_lines = []
    for role, content in memory[channel_id]:
        if role == "user":
            history_lines.append(f"{user_name}: {content}")
        else:
            history_lines.append(f"root: {content}")

    history_text = "\n".join(history_lines).strip() if history_lines else ""

    return f"""{SYSTEM_PERSONA}

{history_text}

{user_name}: {user_message}
root:
"""


async def gemini_generate(prompt: str) -> str:
    async with GEMINI_SEMAPHORE:
        def _call():
            # Blocking call -> run in a worker thread
            resp = client.models.generate_content(
                model=MODEL_NAME,
                contents=prompt,
            )
            return (resp.text or "").strip()

        return await asyncio.to_thread(_call)


def split_for_discord(text: str, limit: int = 1900) -> list[str]:
    """
    Discord hard limit is 2000. We keep margin for safety.
    Splits on paragraph boundaries when possible.
    """
    text = text.strip()
    if len(text) <= limit:
        return [text]

    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut == -1:
            cut = text.rfind("\n", 0, limit)
        if cut == -1:
            cut = limit
        chunk = text[:cut].strip()
        chunks.append(chunk)
        text = text[cut:].strip()

    if text:
        chunks.append(text)
    return chunks


def should_respond(message: discord.Message) -> bool:
    """Respond only when mentioned, replied-to, or 'root:' prefix is used."""
    if message.author.bot:
        return False

    # Mention
    mentioned = bot.user in message.mentions if bot.user else False

    # Reply to the bot
    replied_to_bot = False
    if message.reference and bot.user:
        resolved = message.reference.resolved
        if isinstance(resolved, discord.Message) and resolved.author.id == bot.user.id:
            replied_to_bot = True

    # Prefix trigger
    trigger_prefix = message.content.lower().startswith("root:")

    return mentioned or replied_to_bot or trigger_prefix


def extract_user_text(message: discord.Message) -> str:
    """Remove mention / prefix so we send only the user’s request to Gemini."""
    user_text = message.content

    # Remove mention tokens
    if bot.user:
        user_text = user_text.replace(f"<@{bot.user.id}>", "")
        user_text = user_text.replace(f"<@!{bot.user.id}>", "")

    # Remove prefix
    if user_text.lower().startswith("root:"):
        user_text = user_text.split(":", 1)[1]

    return user_text.strip()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@bot.event
async def on_message(message: discord.Message):
    await bot.process_commands(message)

    if not should_respond(message):
        return

    user_text = extract_user_text(message)
    if not user_text:
        await message.channel.send("How can I help?")
        return

    channel_id = message.channel.id
    memory[channel_id].append(("user", user_text))

    prompt = build_prompt(channel_id, message.author.display_name, user_text)

    async with message.channel.typing():
        try:
            reply = await gemini_generate(prompt)
            if not reply:
                reply = "I don’t have enough context yet. Could you rephrase your request?"

            # Send in chunks if too long
            for part in split_for_discord(reply):
                await message.channel.send(part)

            memory[channel_id].append(("assistant", reply))

        except Exception as e:
            # Print full error to console for debugging
            print("Gemini error:", repr(e))

            await message.channel.send(
                "I couldn’t generate a response due to an API error.\n"
                "Check the console output for the exact error message."
            )


@bot.command(name="reset")
async def reset_memory(ctx: commands.Context):
    """Clear conversation memory for this channel."""
    memory[ctx.channel.id].clear()
    await ctx.reply("Conversation context cleared for this channel.")


@bot.command(name="helpme")
async def helpme(ctx: commands.Context):
    await ctx.reply(
        "To talk to me: mention me, reply to me, or start your message with `root:`.\n"
        "Commands: `!reset` clears this channel’s context."
    )


bot.run(DISCORD_TOKEN)
