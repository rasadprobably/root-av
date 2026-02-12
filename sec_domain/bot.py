import os
import time
import sqlite3
import asyncio
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from collections import defaultdict, deque

import discord
from discord.ext import commands
from dotenv import load_dotenv


# =========================
# ENV
# =========================
ENV_PATH = Path(__file__).with_name(".env")
load_dotenv(dotenv_path=ENV_PATH, override=True)

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
if not DISCORD_TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN in .env")

# =========================
# DATABASE (Windows-safe)
# =========================
DB_PATH = Path(__file__).with_name("root.db")

# Global lock to prevent concurrent DB writes inside the same process
DB_LOCK = asyncio.Lock()


def db_connect() -> sqlite3.Connection:
    # timeout + busy_timeout = prevents "database is locked" for most cases
    conn = sqlite3.connect(
        DB_PATH,
        timeout=10,
        isolation_level=None,      # autocommit
        check_same_thread=False
    )
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=10000;")  # 10s
    return conn


def init_db():
    conn = db_connect()
    try:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS guild_config (
            guild_id INTEGER PRIMARY KEY,
            log_channel_id INTEGER,
            quarantine_role_id INTEGER,
            verified_role_id INTEGER,
            verify_channel_id INTEGER,
            mode TEXT DEFAULT 'NORMAL',
            join_rate_window_sec INTEGER DEFAULT 20,
            join_rate_threshold INTEGER DEFAULT 6,
            min_account_age_days INTEGER DEFAULT 3
        )
        """)
        conn.execute("""
        CREATE TABLE IF NOT EXISTS incidents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            kind TEXT NOT NULL,
            severity INTEGER NOT NULL,
            summary TEXT NOT NULL
        )
        """)
    finally:
        conn.close()


init_db()


# =========================
# MODES / CONFIG
# =========================
class Mode(str, Enum):
    NORMAL = "NORMAL"
    ELEVATED = "ELEVATED"
    STRICT = "STRICT"
    LOCKDOWN = "LOCKDOWN"


@dataclass
class GuildConfig:
    guild_id: int
    log_channel_id: int | None
    quarantine_role_id: int | None
    verified_role_id: int | None
    verify_channel_id: int | None
    mode: Mode
    join_rate_window_sec: int
    join_rate_threshold: int
    min_account_age_days: int


def now_ts() -> int:
    return int(time.time())


async def get_config(guild_id: int) -> GuildConfig:
    async with DB_LOCK:
        conn = db_connect()
        try:
            # Atomic create-if-missing (no recursion)
            conn.execute(
                "INSERT OR IGNORE INTO guild_config (guild_id) VALUES (?)", (guild_id,))

            row = conn.execute("""
                SELECT guild_id, log_channel_id, quarantine_role_id, verified_role_id,
                       verify_channel_id, mode, join_rate_window_sec, join_rate_threshold,
                       min_account_age_days
                FROM guild_config WHERE guild_id=?
            """, (guild_id,)).fetchone()

            return GuildConfig(
                guild_id=row[0],
                log_channel_id=row[1],
                quarantine_role_id=row[2],
                verified_role_id=row[3],
                verify_channel_id=row[4],
                mode=Mode(row[5]),
                join_rate_window_sec=row[6],
                join_rate_threshold=row[7],
                min_account_age_days=row[8],
            )
        finally:
            conn.close()


async def set_config(guild_id: int, **kwargs):
    async with DB_LOCK:
        conn = db_connect()
        try:
            # ensure row exists
            conn.execute(
                "INSERT OR IGNORE INTO guild_config (guild_id) VALUES (?)", (guild_id,))
            cols = ", ".join([f"{k}=?" for k in kwargs.keys()])
            vals = list(kwargs.values()) + [guild_id]
            conn.execute(
                f"UPDATE guild_config SET {cols} WHERE guild_id=?", vals)
        finally:
            conn.close()


async def add_incident(guild_id: int, kind: str, severity: int, summary: str):
    async with DB_LOCK:
        conn = db_connect()
        try:
            conn.execute(
                "INSERT INTO incidents (guild_id, created_at, kind, severity, summary) VALUES (?,?,?,?,?)",
                (guild_id, now_ts(), kind, severity, summary),
            )
        finally:
            conn.close()


async def list_incidents(guild_id: int, limit: int = 5):
    async with DB_LOCK:
        conn = db_connect()
        try:
            rows = conn.execute(
                "SELECT created_at, kind, severity, summary FROM incidents WHERE guild_id=? ORDER BY id DESC LIMIT ?",
                (guild_id, limit),
            ).fetchall()
            return rows
        finally:
            conn.close()


# =========================
# DISCORD
# =========================
intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Join tracking per guild
join_times: dict[int, deque[int]] = defaultdict(lambda: deque(maxlen=300))


async def log(guild: discord.Guild, text: str):
    cfg = await get_config(guild.id)
    if cfg.log_channel_id:
        ch = guild.get_channel(cfg.log_channel_id)
        if isinstance(ch, discord.TextChannel):
            await ch.send(text)


def account_age_days(member: discord.Member) -> float:
    created = member.created_at.timestamp()
    return (time.time() - created) / 86400.0


async def apply_quarantine(member: discord.Member, reason: str):
    cfg = await get_config(member.guild.id)
    if not cfg.quarantine_role_id:
        return

    role = member.guild.get_role(cfg.quarantine_role_id)
    if not role:
        return

    try:
        await member.add_roles(role, reason=reason)
    except discord.Forbidden:
        await log(member.guild, "⚠️ Missing permission: Manage Roles (or role hierarchy issue).")
    except discord.HTTPException:
        pass


async def set_mode(guild: discord.Guild, mode: Mode, reason: str):
    cfg = await get_config(guild.id)
    if cfg.mode == mode:
        return

    await set_config(guild.id, mode=mode.value)
    await add_incident(guild.id, "MODE_CHANGE", 2 if mode != Mode.NORMAL else 1, f"{cfg.mode.value} → {mode.value} ({reason})")
    await log(guild, f"🛡️ mode: **{cfg.mode.value} → {mode.value}** ({reason})")


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@bot.event
async def on_guild_join(guild: discord.Guild):
    await get_config(guild.id)


@bot.event
async def on_member_join(member: discord.Member):
    guild = member.guild
    cfg = await get_config(guild.id)

    t = now_ts()
    join_times[guild.id].append(t)

    # Clean old joins outside the window
    window = cfg.join_rate_window_sec
    while join_times[guild.id] and (t - join_times[guild.id][0] > window):
        join_times[guild.id].popleft()

    rate = len(join_times[guild.id])
    age = account_age_days(member)
    too_new = age < cfg.min_account_age_days

    # Raid suspicion
    if rate >= cfg.join_rate_threshold and cfg.mode != Mode.LOCKDOWN:
        await set_mode(guild, Mode.STRICT, f"join spike: {rate}/{window}s")
        await add_incident(guild.id, "RAID_SUSPECTED", 4, f"{rate} joins in {window}s")
        await log(guild, f"🚨 suspected raid: **{rate} joins in {window}s**")

    # Quarantine gate
    cfg = await get_config(guild.id)  # refresh mode
    if cfg.mode in (Mode.STRICT, Mode.LOCKDOWN) or too_new:
        await apply_quarantine(member, reason="security gate")
        await log(guild, f"🧷 quarantined: `{member}` (acct: {age:.1f}d, mode: {cfg.mode.value})")


# =========================
# PERMISSIONS / ADMIN CHECK
# =========================
def admin_only():
    async def predicate(ctx: commands.Context):
        return ctx.author.guild_permissions.administrator
    return commands.check(predicate)


# =========================
# COMMANDS
# =========================
@bot.command(name="setlog")
@admin_only()
async def cmd_setlog(ctx: commands.Context, channel: discord.TextChannel):
    await set_config(ctx.guild.id, log_channel_id=channel.id)
    await ctx.reply(f"ok. logging to {channel.mention}")


@bot.command(name="setquarantine")
@admin_only()
async def cmd_setquarantine(ctx: commands.Context, role: discord.Role):
    await set_config(ctx.guild.id, quarantine_role_id=role.id)
    await ctx.reply(f"ok. quarantine role = **{role.name}**")


@bot.command(name="setminage")
@admin_only()
async def cmd_setminage(ctx: commands.Context, days: int):
    days = max(0, min(days, 3650))
    await set_config(ctx.guild.id, min_account_age_days=days)
    await ctx.reply(f"ok. min account age gate = **{days} days**")


@bot.command(name="setjoinrate")
@admin_only()
async def cmd_setjoinrate(ctx: commands.Context, window_sec: int, threshold: int):
    window_sec = max(5, min(window_sec, 300))
    threshold = max(2, min(threshold, 100))
    await set_config(ctx.guild.id, join_rate_window_sec=window_sec, join_rate_threshold=threshold)
    await ctx.reply(f"ok. join rate = **{threshold} joins / {window_sec}s**")


@bot.command(name="setmode")
@admin_only()
async def cmd_setmode(ctx: commands.Context, mode: str):
    mode = mode.upper()
    if mode not in Mode.__members__:
        await ctx.reply(f"mode must be one of: {', '.join(Mode.__members__.keys())}")
        return
    await set_mode(ctx.guild, Mode[mode], "manual admin command")
    await ctx.reply(f"ok. mode = **{mode}**")


@bot.command(name="status")
@admin_only()
async def cmd_status(ctx: commands.Context):
    cfg = await get_config(ctx.guild.id)
    await ctx.reply(
        f"mode: **{cfg.mode.value}** | join window: {cfg.join_rate_window_sec}s | "
        f"threshold: {cfg.join_rate_threshold} | min acct age: {cfg.min_account_age_days}d"
    )


@bot.command(name="security")
@admin_only()
async def cmd_security(ctx: commands.Context):
    cfg = await get_config(ctx.guild.id)

    # join rate in current window
    t = now_ts()
    window = cfg.join_rate_window_sec
    dq = join_times[ctx.guild.id]
    recent = [x for x in dq if t - x <= window]
    rate = len(recent)

    incidents = await list_incidents(ctx.guild.id, limit=5)
    if incidents:
        lines = []
        for created_at, kind, sev, summary in incidents:
            age_s = t - created_at
            lines.append(f"- `{kind}` (sev {sev}) — {summary} — {age_s}s ago")
        inc_txt = "\n".join(lines)
    else:
        inc_txt = "- (none)"

    await ctx.reply(
        f"🛡️ **root security**\n"
        f"- mode: **{cfg.mode.value}**\n"
        f"- join rate: **{rate}/{window}s** (threshold {cfg.join_rate_threshold})\n"
        f"- min account age gate: **{cfg.min_account_age_days} days**\n"
        f"- log channel: {f'<#{cfg.log_channel_id}>' if cfg.log_channel_id else '(not set)'}\n"
        f"- quarantine role: {f'<@&{cfg.quarantine_role_id}>' if cfg.quarantine_role_id else '(not set)'}\n"
        f"**recent incidents:**\n{inc_txt}"
    )


# =========================
# RUN
# =========================
bot.run(DISCORD_TOKEN)
