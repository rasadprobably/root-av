import os
import re
import time
from pathlib import Path

import discord
from discord.ext import commands
from dotenv import load_dotenv

from huggingface_hub import AsyncInferenceClient
from PIL import Image

# =========================
# Load env
# =========================
ENV_PATH = Path(__file__).with_name(".env")
load_dotenv(dotenv_path=ENV_PATH, override=True)

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
HF_TOKEN = os.getenv("HF_TOKEN", "").strip()
HF_IMAGE_MODEL = os.getenv(
    "HF_IMAGE_MODEL", "stabilityai/stable-diffusion-xl-base-1.0").strip()

print("Loaded .env from:", ENV_PATH)
print("HF_IMAGE_MODEL:", HF_IMAGE_MODEL)

if not DISCORD_TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN in .env")
if not HF_TOKEN:
    raise RuntimeError("Missing HF_TOKEN in .env")

# =========================
# Discord
# =========================
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

# =========================
# HF client
# =========================
hf = AsyncInferenceClient(api_key=HF_TOKEN)

# =========================
# Simple rate control
# =========================
USER_COOLDOWN_S = 8
_last_call = {}


async def generate_image(prompt: str) -> Image.Image:
    """
    Generate an image from text using HF Inference.
    InferenceClient can run text-to-image and returns a PIL image. :contentReference[oaicite:3]{index=3}
    """
    # Mild “quality knobs” that many backends accept; if a model/provider ignores them, that's fine.
    # Keep these conservative for free-tier reliability.
    return await hf.text_to_image(
        prompt=prompt,
        model=HF_IMAGE_MODEL,
        # common optional params:
        # negative_prompt="blurry, low quality, artifacts",
        # width=1024, height=1024,
        # num_inference_steps=25,
        # guidance_scale=6.5,
    )


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@bot.command(name="img")
async def img(ctx: commands.Context, *, prompt: str):
    prompt = prompt.strip()
    if not prompt:
        await ctx.reply("usage: `!img your prompt here`")
        return

    # cooldown
    now = time.time()
    uid = ctx.author.id
    if uid in _last_call and (now - _last_call[uid]) < USER_COOLDOWN_S:
        await ctx.reply(f"slow down — try again in {int(USER_COOLDOWN_S - (now - _last_call[uid]))}s.")
        return
    _last_call[uid] = now

    async with ctx.typing():
        try:
            image = await generate_image(prompt)

            out_dir = Path("outputs")
            out_dir.mkdir(exist_ok=True)
            out_path = out_dir / f"img_{int(time.time())}_{uid}.png"
            image.save(out_path)

            await ctx.reply(file=discord.File(str(out_path)), content=f"prompt: {prompt}")

        except Exception as e:
            print("HF image error:", repr(e))
            # common: 429 rate limit, gated model, provider busy
            await ctx.reply("hit an error generating that image (rate limit / model busy). try again in a bit.")


bot.run(DISCORD_TOKEN)
