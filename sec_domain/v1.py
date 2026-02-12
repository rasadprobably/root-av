import os
import re
import time
import math
import sqlite3
import asyncio
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from collections import defaultdict, deque, Counter

import discord
from discord.ext import commands, tasks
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
DB_LOCK = asyncio.Lock()


def db_connect() -> sqlite3.Connection:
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
            min_account_age_days INTEGER DEFAULT 3,
            verify_timeout_sec INTEGER DEFAULT 180,
            spam_msg_rate_window_sec INTEGER DEFAULT 8,
            spam_msg_rate_threshold INTEGER DEFAULT 6,
            spam_dup_threshold INTEGER DEFAULT 3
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
        conn.execute("""
        CREATE TABLE IF NOT EXISTS audit_state (
            guild_id INTEGER PRIMARY KEY,
            last_checked_ts INTEGER NOT NULL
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
    verify_timeout_sec: int
    spam_msg_rate_window_sec: int
    spam_msg_rate_threshold: int
    spam_dup_threshold: int


def now_ts() -> int:
    return int(time.time())


async def get_config(guild_id: int) -> GuildConfig:
    async with DB_LOCK:
        conn = db_connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO guild_config (guild_id) VALUES (?)", (guild_id,))
            row = conn.execute("""
                SELECT guild_id, log_channel_id, quarantine_role_id, verified_role_id,
                       verify_channel_id, mode, join_rate_window_sec, join_rate_threshold,
                       min_account_age_days, verify_timeout_sec,
                       spam_msg_rate_window_sec, spam_msg_rate_threshold, spam_dup_threshold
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
                verify_timeout_sec=row[9],
                spam_msg_rate_window_sec=row[10],
                spam_msg_rate_threshold=row[11],
                spam_dup_threshold=row[12],
            )
        finally:
            conn.close()


async def set_config(guild_id: int, **kwargs):
    async with DB_LOCK:
        conn = db_connect()
        try:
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


async def get_audit_state(guild_id: int) -> int:
    async with DB_LOCK:
        conn = db_connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO audit_state (guild_id, last_checked_ts) VALUES (?, ?)", (guild_id, now_ts() - 60))
            row = conn.execute(
                "SELECT last_checked_ts FROM audit_state WHERE guild_id=?", (guild_id,)).fetchone()
            return int(row[0])
        finally:
            conn.close()


async def set_audit_state(guild_id: int, ts: int):
    async with DB_LOCK:
        conn = db_connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO audit_state (guild_id, last_checked_ts) VALUES (?, ?)", (guild_id, ts))
            conn.execute(
                "UPDATE audit_state SET last_checked_ts=? WHERE guild_id=?", (ts, guild_id))
        finally:
            conn.close()


# =========================
# DISCORD
# =========================
intents = discord.Intents.default()
intents.members = True
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

join_times: dict[int, deque[int]] = defaultdict(lambda: deque(maxlen=300))

# In-memory verification challenges: (guild_id, user_id) -> {answer, expires_ts}
pending_verifies: dict[tuple[int, int], dict] = {}

# Anti-spam trackers
user_msg_times: dict[tuple[int, int], deque[int]
                     ] = defaultdict(lambda: deque(maxlen=50))
user_last_msgs: dict[tuple[int, int], deque[str]
                     ] = defaultdict(lambda: deque(maxlen=10))


# =========================
# Helpers
# =========================
async def log(guild: discord.Guild, text: str):
    cfg = await get_config(guild.id)
    if cfg.log_channel_id:
        ch = guild.get_channel(cfg.log_channel_id)
        if isinstance(ch, discord.TextChannel):
            await ch.send(text)


def account_age_days(member: discord.Member) -> float:
    return (time.time() - member.created_at.timestamp()) / 86400.0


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
        await log(member.guild, "⚠️ Can't add quarantine role (permissions / role hierarchy).")


async def remove_quarantine(member: discord.Member, reason: str):
    cfg = await get_config(member.guild.id)
    if not cfg.quarantine_role_id:
        return
    role = member.guild.get_role(cfg.quarantine_role_id)
    if role and role in member.roles:
        try:
            await member.remove_roles(role, reason=reason)
        except discord.Forbidden:
            await log(member.guild, "⚠️ Can't remove quarantine role (permissions / role hierarchy).")


async def give_verified(member: discord.Member, reason: str):
    cfg = await get_config(member.guild.id)
    if not cfg.verified_role_id:
        return
    role = member.guild.get_role(cfg.verified_role_id)
    if not role:
        return
    try:
        await member.add_roles(role, reason=reason)
    except discord.Forbidden:
        await log(member.guild, "⚠️ Can't add verified role (permissions / role hierarchy).")


async def set_mode(guild: discord.Guild, mode: Mode, reason: str):
    cfg = await get_config(guild.id)
    if cfg.mode == mode:
        return
    await set_config(guild.id, mode=mode.value)
    await add_incident(guild.id, "MODE_CHANGE", 2 if mode != Mode.NORMAL else 1, f"{cfg.mode.value} → {mode.value} ({reason})")
    await log(guild, f"🛡️ mode: **{cfg.mode.value} → {mode.value}** ({reason})")


async def lockdown_guild(guild: discord.Guild, enabled: bool, reason: str):
    """
    Lock/unlock all text channels by denying @everyone Send Messages.
    Also set slowmode in STRICT/LOCKDOWN (optional).
    """
    everyone = guild.default_role
    changed = 0

    for ch in guild.text_channels:
        try:
            overwrites = ch.overwrites_for(everyone)
            overwrites.send_messages = False if enabled else None
            await ch.set_permissions(everyone, overwrite=overwrites, reason=reason)
            changed += 1
        except discord.Forbidden:
            continue
        except discord.HTTPException:
            continue

    await add_incident(guild.id, "LOCKDOWN", 5 if enabled else 2, f"{'enabled' if enabled else 'disabled'} ({reason})")
    await log(guild, f"🔒 lockdown {'enabled' if enabled else 'disabled'} — channels touched: {changed}")


def is_verified(member: discord.Member, cfg: GuildConfig) -> bool:
    if cfg.verified_role_id:
        vr = member.guild.get_role(cfg.verified_role_id)
        if vr and vr in member.roles:
            return True
    return False


def has_quarantine(member: discord.Member, cfg: GuildConfig) -> bool:
    if cfg.quarantine_role_id:
        qr = member.guild.get_role(cfg.quarantine_role_id)
        if qr and qr in member.roles:
            return True
    return False


INVITE_RE = re.compile(r"(discord\.gg/|discord\.com/invite/)", re.IGNORECASE)
URL_RE = re.compile(r"https?://", re.IGNORECASE)


async def punish_spam(member: discord.Member, kind: str, detail: str, severity: int = 3):
    # Default action: quarantine + (optional) timeout
    await apply_quarantine(member, reason=f"spam:{kind}")
    await add_incident(member.guild.id, f"SPAM_{kind}", severity, f"{member} — {detail}")
    await log(member.guild, f"🧨 spam `{kind}` → quarantined `{member}` ({detail})")

    # Timeout is optional (needs Moderate Members permission)
    try:
        until = discord.utils.utcnow() + discord.timedelta(minutes=5)
        await member.timeout(until, reason=f"spam:{kind}")
    except Exception:
        pass


# =========================
# Verification UI
# =========================
class VerifyView(discord.ui.View):
    def __init__(self, guild_id: int, timeout: int):
        super().__init__(timeout=timeout)
        self.guild_id = guild_id

    @discord.ui.button(label="Verify", style=discord.ButtonStyle.success)
    async def verify(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user or not interaction.guild:
            return

        member = interaction.guild.get_member(interaction.user.id)
        if not isinstance(member, discord.Member):
            return

        cfg = await get_config(interaction.guild.id)

        # Already verified?
        if is_verified(member, cfg) and not has_quarantine(member, cfg):
            await interaction.response.send_message("you're already good.", ephemeral=True)
            return

        # Create math challenge
        a = int(10 + (interaction.user.id % 20))
        b = int(3 + (interaction.guild.id % 9))
        answer = a * b + 7  # deterministic-ish, not guessable from 1 try

        expires = now_ts() + cfg.verify_timeout_sec
        pending_verifies[(interaction.guild.id, interaction.user.id)] = {
            "answer": answer,
            "expires": expires
        }

        await interaction.response.send_message(
            f"answer this within **{cfg.verify_timeout_sec}s**:\n\n**{a} × {b} + 7 = ?**\n\nReply here with:\n`!verify <answer>`",
            ephemeral=True
        )


# =========================
# Events
# =========================
@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")
    if not audit_watchdog.is_running():
        audit_watchdog.start()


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

    # Raid suspicion => STRICT (and optionally lockdown if it’s extreme)
    if rate >= cfg.join_rate_threshold and cfg.mode != Mode.LOCKDOWN:
        await set_mode(guild, Mode.STRICT, f"join spike: {rate}/{window}s")
        await add_incident(guild.id, "RAID_SUSPECTED", 4, f"{rate} joins in {window}s")
        await log(guild, f"🚨 suspected raid: **{rate} joins in {window}s**")

        # If it's a brutal spike, auto-lockdown
        if rate >= cfg.join_rate_threshold * 2:
            await set_mode(guild, Mode.LOCKDOWN, "severe join spike")
            await lockdown_guild(guild, True, "auto lockdown due to severe join spike")

    # Quarantine gate: STRICT/LOCKDOWN or too-new accounts
    cfg = await get_config(guild.id)
    if cfg.mode in (Mode.STRICT, Mode.LOCKDOWN) or too_new:
        await apply_quarantine(member, reason="security gate")
        await log(guild, f"🧷 quarantined: `{member}` (acct: {age:.1f}d, mode: {cfg.mode.value})")


@bot.event
async def on_message(message: discord.Message):
    # Always let commands run
    await bot.process_commands(message)

    if not message.guild or message.author.bot:
        return

    cfg = await get_config(message.guild.id)
    member = message.guild.get_member(message.author.id)
    if not isinstance(member, discord.Member):
        return

    # Anti-spam focuses on unverified or quarantined users
    untrusted = (not is_verified(member, cfg)) or has_quarantine(
        member, cfg) or cfg.mode in (Mode.STRICT, Mode.LOCKDOWN)

    if not untrusted:
        return

    key = (message.guild.id, message.author.id)

    # Message rate spam
    t = now_ts()
    user_msg_times[key].append(t)
    window = cfg.spam_msg_rate_window_sec
    while user_msg_times[key] and (t - user_msg_times[key][0] > window):
        user_msg_times[key].popleft()
    if len(user_msg_times[key]) >= cfg.spam_msg_rate_threshold:
        await punish_spam(member, "RATE", f"{len(user_msg_times[key])}/{window}s", severity=4)
        return

    # Duplicate spam
    content = (message.content or "").strip().lower()
    if content:
        user_last_msgs[key].append(content)
        counts = Counter(user_last_msgs[key])
        if counts[content] >= cfg.spam_dup_threshold:
            await punish_spam(member, "DUP", f"dup x{counts[content]}", severity=3)
            return

    # Link spam (block URLs for untrusted)
    if URL_RE.search(message.content or "") or INVITE_RE.search(message.content or ""):
        try:
            await message.delete()
        except Exception:
            pass
        await punish_spam(member, "LINK", "posted link while untrusted", severity=4)
        return

    # Mass mentions
    if message.mention_everyone or len(message.mentions) >= 6:
        try:
            await message.delete()
        except Exception:
            pass
        await punish_spam(member, "MENTION", f"mentions={len(message.mentions)} everyone={message.mention_everyone}", severity=4)
        return


# =========================
# Admin check
# =========================
def admin_only():
    async def predicate(ctx: commands.Context):
        return ctx.author.guild_permissions.administrator
    return commands.check(predicate)


# =========================
# Commands: Setup + Security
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


@bot.command(name="setverified")
@admin_only()
async def cmd_setverified(ctx: commands.Context, role: discord.Role):
    await set_config(ctx.guild.id, verified_role_id=role.id)
    await ctx.reply(f"ok. verified role = **{role.name}**")


@bot.command(name="setverifychannel")
@admin_only()
async def cmd_setverifychannel(ctx: commands.Context, channel: discord.TextChannel):
    await set_config(ctx.guild.id, verify_channel_id=channel.id)
    await ctx.reply(f"ok. verify channel = {channel.mention}")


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
    threshold = max(2, min(threshold, 200))
    await set_config(ctx.guild.id, join_rate_window_sec=window_sec, join_rate_threshold=threshold)
    await ctx.reply(f"ok. join rate = **{threshold} joins / {window_sec}s**")


@bot.command(name="setspam")
@admin_only()
async def cmd_setspam(ctx: commands.Context, window_sec: int, threshold: int, dup_threshold: int):
    window_sec = max(3, min(window_sec, 60))
    threshold = max(3, min(threshold, 50))
    dup_threshold = max(2, min(dup_threshold, 10))
    await set_config(ctx.guild.id,
                     spam_msg_rate_window_sec=window_sec,
                     spam_msg_rate_threshold=threshold,
                     spam_dup_threshold=dup_threshold)
    await ctx.reply(f"ok. spam = **{threshold}/{window_sec}s**, dup threshold **{dup_threshold}**")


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
    t = now_ts()
    window = cfg.join_rate_window_sec
    dq = join_times[ctx.guild.id]
    rate = sum(1 for x in dq if t - x <= window)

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
        f"- verified role: {f'<@&{cfg.verified_role_id}>' if cfg.verified_role_id else '(not set)'}\n"
        f"- verify channel: {f'<#{cfg.verify_channel_id}>' if cfg.verify_channel_id else '(not set)'}\n"
        f"**recent incidents:**\n{inc_txt}"
    )


# =========================
# Verification Commands
# =========================
@bot.command(name="setupverify")
@admin_only()
async def cmd_setupverify(ctx: commands.Context):
    """
    Posts a verify panel (button) in the configured verify channel.
    """
    cfg = await get_config(ctx.guild.id)
    if not cfg.verify_channel_id:
        await ctx.reply("set a verify channel first: `!setverifychannel #channel`")
        return

    channel = ctx.guild.get_channel(cfg.verify_channel_id)
    if not isinstance(channel, discord.TextChannel):
        await ctx.reply("verify channel not found.")
        return

    view = VerifyView(guild_id=ctx.guild.id, timeout=3600)
    await channel.send("click to verify:", view=view)
    await ctx.reply(f"ok. posted verify panel in {channel.mention}")


@bot.command(name="verify")
async def cmd_verify(ctx: commands.Context, answer: str):
    """
    Users respond with: !verify 123
    """
    if not ctx.guild:
        return

    try:
        ans = int(answer.strip())
    except ValueError:
        await ctx.reply("use a number.")
        return

    key = (ctx.guild.id, ctx.author.id)
    chal = pending_verifies.get(key)
    cfg = await get_config(ctx.guild.id)

    if not chal:
        await ctx.reply("no active challenge. click the verify button first.")
        return

    if now_ts() > chal["expires"]:
        pending_verifies.pop(key, None)
        await ctx.reply("challenge expired. click verify again.")
        return

    if ans != chal["answer"]:
        await ctx.reply("wrong. click verify and try again.")
        return

    # success
    pending_verifies.pop(key, None)
    member = ctx.guild.get_member(ctx.author.id)
    if not isinstance(member, discord.Member):
        return

    await remove_quarantine(member, "verified")
    await give_verified(member, "verified")
    await add_incident(ctx.guild.id, "VERIFIED", 1, f"{member} verified")
    await log(ctx.guild, f"✅ verified: `{member}`")
    await ctx.reply("done. you're verified now.")


# =========================
# Lockdown Commands
# =========================
@bot.command(name="lockdown")
@admin_only()
async def cmd_lockdown(ctx: commands.Context):
    await set_mode(ctx.guild, Mode.LOCKDOWN, "manual lockdown")
    await lockdown_guild(ctx.guild, True, "manual lockdown")
    await ctx.reply("lockdown enabled.")


@bot.command(name="unlock")
@admin_only()
async def cmd_unlock(ctx: commands.Context):
    await lockdown_guild(ctx.guild, False, "manual unlock")
    await set_mode(ctx.guild, Mode.NORMAL, "manual unlock")
    await ctx.reply("lockdown disabled.")


# =========================
# Anti-nuke Audit Watcher
# =========================
@tasks.loop(seconds=20)
async def audit_watchdog():
    for guild in bot.guilds:
        cfg = await get_config(guild.id)
        # Only bother when mode is elevated+ or bot is used as security product
        # (still works in NORMAL, but this avoids noise on many guilds)
        if not guild.me or not guild.me.guild_permissions.view_audit_log:
            continue

        last_ts = await get_audit_state(guild.id)
        now = now_ts()
        await set_audit_state(guild.id, now)

        # Look back a small window
        after_dt = discord.utils.utcnow() - discord.timedelta(seconds=60)

        # Count destructive actions in the last minute
        counters = Counter()
        offenders = Counter()

        try:
            async for entry in guild.audit_logs(limit=50, after=after_dt):
                action = str(entry.action)
                # Focus on high-risk actions
                if entry.action in (
                    discord.AuditLogAction.channel_delete,
                    discord.AuditLogAction.role_delete,
                    discord.AuditLogAction.webhook_create,
                    discord.AuditLogAction.webhook_delete,
                    discord.AuditLogAction.role_update,
                    discord.AuditLogAction.channel_update,
                ):
                    counters[action] += 1
                    if entry.user:
                        offenders[str(entry.user)] += 1
        except Exception:
            continue

        # Nuke heuristics (tune later)
        channel_del = counters.get(
            str(discord.AuditLogAction.channel_delete), 0)
        role_del = counters.get(str(discord.AuditLogAction.role_delete), 0)

        if channel_del >= 2 or role_del >= 3:
            await add_incident(guild.id, "NUKE_SUSPECTED", 5, f"channel_del={channel_del}, role_del={role_del} in ~60s")
            await log(guild, f"💥 **nuke suspected** — channel_del={channel_del}, role_del={role_del} (last ~60s)")

            # Escalate mode + lockdown immediately
            if cfg.mode != Mode.LOCKDOWN:
                await set_mode(guild, Mode.LOCKDOWN, "nuke suspected")
                await lockdown_guild(guild, True, "auto lockdown due to nuke suspected")


# =========================
# RUN
# =========================
bot.run(DISCORD_TOKEN)
