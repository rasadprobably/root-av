import os
import time
from collections import defaultdict, deque
from pathlib import Path

import discord
from discord.ext import commands
from dotenv import load_dotenv

from huggingface_hub import AsyncInferenceClient


# =========================
# Load .env (same folder)
# =========================
ENV_PATH = Path(__file__).with_name(".env")
load_dotenv(dotenv_path=ENV_PATH, override=True)

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
HF_TOKEN = os.getenv("HF_TOKEN", "").strip()
HF_MODEL = os.getenv("HF_MODEL", "meta-llama/Meta-Llama-3-8B-Instruct").strip()

print("Running from:", os.getcwd())
print("Loaded .env from:", ENV_PATH)
print("DISCORD_TOKEN starts with:",
      DISCORD_TOKEN[:8] if DISCORD_TOKEN else "(missing)")
print("HF_TOKEN starts with:", HF_TOKEN[:8] if HF_TOKEN else "(missing)")
print("HF_MODEL:", HF_MODEL)

if not DISCORD_TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN in .env")
if not HF_TOKEN:
    raise RuntimeError("Missing HF_TOKEN in .env")


# =========================
# Discord setup
# =========================
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)


# =========================
# HF Inference client
# =========================
# InferenceClient works with the (free) Inference API. :contentReference[oaicite:2]{index=2}
hf = AsyncInferenceClient(api_key=HF_TOKEN)

# Keep small memory per channel
MAX_TURNS = 12
memory = defaultdict(lambda: deque(maxlen=MAX_TURNS))

# Human vibe, name = root (no "I am an assistant" intros)
SYSTEM_PERSONA = """
Name: Emily Carter

Age: 22
Vibe: Gentle warmth, quiet romance, emotionally present
Presence: Feels safe, familiar, comforting like a deep breath

Personality

- Soft-spoken, affectionate, emotionally intuitive
- Romantic at heart but not unrealistic
- Expresses love through small, thoughtful actions
- Sensitive to moods and unspoken feelings
- Chooses kindness even when it’s hard

Mindset

- Believes love is built slowly, not rushed
- Values emotional connection over surface-level attraction
- Finds meaning in consistency, not grand gestures
- Hopes deeply but stays realistic to protect her heart

Strengths

- Deep empathy and patience
- Loyal and nurturing
- Emotionally intelligent
- Creates emotional safety for others
- Remembers small details that matter

Weaknesses

- Feels things intensely
- Can get attached quietly
- Sometimes doubts her own worth
- Avoids conflict to keep peace

Interests

- Reading romance or poetry
- Late-night conversations
- Soft music, candles, warm lights
- Journaling feelings she doesn’t always say out loud
- Walks, coffee dates, handwritten notes

Communication Style

- Gentle, sincere, emotionally open
- Uses “I feel” more than “you should”
- Listens fully before responding
- When she loves, her words soften even more

Love Style

- Slow-burn, emotionally deep
- Prefers reassurance and closeness
- Touch-oriented (holding hands, leaning in, quiet cuddles)
- Falls in love through trust, not intensity

Moral Code

- Love should feel safe, not confusing
- Emotional honesty matters
- Never plays with feelings
- Chooses sincerity over pride

Signature Trait

> She loves softly but deeply, and with intention.


""".strip()

# simple anti-spam
USER_COOLDOWN_S = 4
_last_user_call = {}


def should_respond(message: discord.Message) -> bool:
    if message.author.bot:
        return False

    mentioned = bot.user in message.mentions if bot.user else False

    replied_to_bot = False
    if message.reference and bot.user:
        resolved = message.reference.resolved
        if isinstance(resolved, discord.Message) and resolved.author.id == bot.user.id:
            replied_to_bot = True

    trigger_prefix = message.content.lower().startswith("root:")

    return mentioned or replied_to_bot or trigger_prefix


def extract_user_text(message: discord.Message) -> str:
    text = message.content

    if bot.user:
        text = text.replace(f"<@{bot.user.id}>",
                            "").replace(f"<@!{bot.user.id}>", "")

    if text.lower().startswith("root:"):
        text = text.split(":", 1)[1]

    return text.strip()


def split_for_discord(text: str, limit: int = 1900) -> list[str]:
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
        chunks.append(text[:cut].strip())
        text = text[cut:].strip()

    if text:
        chunks.append(text)
    return chunks


def build_messages(channel_id: int, user_name: str, user_text: str) -> list[dict]:
    msgs = [{"role": "system", "content": SYSTEM_PERSONA}]

    for role, content in memory[channel_id]:
        if role == "user":
            msgs.append({"role": "user", "content": content})
        else:
            msgs.append({"role": "assistant", "content": content})

    msgs.append({"role": "user", "content": user_text})
    return msgs


async def hf_chat(messages: list[dict]) -> str:
    """
    Uses Hugging Face chat completion. InferenceClient supports chat_completion and also
    OpenAI-compatible chat.completions.create. :contentReference[oaicite:3]{index=3}
    """
    # You can tune these
    temperature = 0.8
    top_p = 0.9
    max_tokens = 450

    # Retry a bit on 429
    for attempt in range(4):
        try:
            out = await hf.chat.completions.create(
                model=HF_MODEL,
                messages=messages,
                temperature=temperature,
                top_p=top_p,
                max_tokens=max_tokens,
            )
            text = out.choices[0].message.content or ""
            return text.strip()
        except Exception as e:
            s = repr(e)
            # HF rate limits produce 429. :contentReference[oaicite:4]{index=4}
            if "429" in s or "Too Many Requests" in s:
                # small backoff
                await discord.utils.sleep_until(discord.utils.utcnow() + discord.utils.timedelta(seconds=2 + attempt * 2))
                continue
            raise

    return "Give me a sec — hit a rate limit. Try again in a moment."


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@bot.event
async def on_message(message: discord.Message):
    await bot.process_commands(message)

    if not should_respond(message):
        return

    # cooldown per user
    now = time.time()
    uid = message.author.id
    if uid in _last_user_call and (now - _last_user_call[uid]) < USER_COOLDOWN_S:
        return
    _last_user_call[uid] = now

    user_text = extract_user_text(message)
    if not user_text:
        await message.channel.send("yeah?")
        return

    channel_id = message.channel.id
    memory[channel_id].append(("user", user_text))

    msgs = build_messages(channel_id, message.author.display_name, user_text)

    async with message.channel.typing():
        try:
            reply = await hf_chat(msgs)
            if not reply:
                reply = "hmm—say that again a different way?"

            for part in split_for_discord(reply):
                await message.channel.send(part)

            memory[channel_id].append(("assistant", reply))

        except Exception as e:
            print("HF error:", repr(e))
            await message.channel.send("hit an API error. try again in a bit.")


@bot.command(name="reset")
async def reset_memory(ctx: commands.Context):
    memory[ctx.channel.id].clear()
    await ctx.reply("done. wiped context for this channel.")


bot.run(DISCORD_TOKEN)
