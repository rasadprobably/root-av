import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import discord
from discord.ext import commands
from dotenv import load_dotenv


# =========================
# Load env
# =========================
ENV_PATH = Path(__file__).with_name(".env")
load_dotenv(dotenv_path=ENV_PATH, override=True)

TOKEN = (os.getenv("DISCORD_TOKEN") or "").strip()
PREFIX = (os.getenv("PREFIX") or "!").strip()

MODLOG_CHANNEL_ID = int(os.getenv("MODLOG_CHANNEL_ID") or "0")
WELCOME_CHANNEL_ID = int(os.getenv("WELCOME_CHANNEL_ID") or "0")
LEAVE_CHANNEL_ID = int(os.getenv("LEAVE_CHANNEL_ID") or "0")
AUTO_ROLE_ID = int(os.getenv("AUTO_ROLE_ID") or "0")

if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN in .env")

print("Loaded .env from:", ENV_PATH)
print("PREFIX:", PREFIX)
print("MODLOG_CHANNEL_ID:", MODLOG_CHANNEL_ID)
print("WELCOME_CHANNEL_ID:", WELCOME_CHANNEL_ID)
print("LEAVE_CHANNEL_ID:", LEAVE_CHANNEL_ID)
print("AUTO_ROLE_ID:", AUTO_ROLE_ID)


# =========================
# Intents
# =========================
intents = discord.Intents.default()
intents.message_content = True
intents.members = True  # REQUIRED for join/leave tracking

bot = commands.Bot(command_prefix=PREFIX, intents=intents)


# =========================
# DB (warnings + invite stats)
# =========================
DB_PATH = Path(__file__).with_name("modbot.db")


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            moderator_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS invite_stats (
            guild_id INTEGER NOT NULL,
            inviter_id INTEGER NOT NULL,
            joins INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, inviter_id)
        )
    """)
    conn.commit()
    return conn


# =========================
# Helpers
# =========================
def parse_duration(s: str) -> timedelta | None:
    m = re.fullmatch(r"(\d+)([smhd])", s.strip().lower())
    if not m:
        return None
    n = int(m.group(1))
    unit = m.group(2)
    return {
        "s": timedelta(seconds=n),
        "m": timedelta(minutes=n),
        "h": timedelta(hours=n),
        "d": timedelta(days=n),
    }.get(unit)


def fmt_user(u: discord.abc.User) -> str:
    return f"{u} (`{u.id}`)"


def get_text_channel(guild: discord.Guild, channel_id: int) -> discord.TextChannel | None:
    if channel_id == 0:
        return None
    ch = guild.get_channel(channel_id)
    return ch if isinstance(ch, discord.TextChannel) else None


async def modlog(guild: discord.Guild, title: str, fields: list[tuple[str, str]], color: int = 0x2F3136):
    ch = get_text_channel(guild, MODLOG_CHANNEL_ID)
    if not ch:
        return
    embed = discord.Embed(title=title, color=color,
                          timestamp=datetime.utcnow())
    for name, value in fields:
        embed.add_field(name=name, value=value, inline=False)
    await ch.send(embed=embed)


def inc_invite_joins(guild_id: int, inviter_id: int) -> int:
    conn = db()
    conn.execute(
        "INSERT INTO invite_stats (guild_id, inviter_id, joins) VALUES (?, ?, 1) "
        "ON CONFLICT(guild_id, inviter_id) DO UPDATE SET joins = joins + 1",
        (guild_id, inviter_id),
    )
    conn.commit()
    row = conn.execute(
        "SELECT joins FROM invite_stats WHERE guild_id=? AND inviter_id=?",
        (guild_id, inviter_id)
    ).fetchone()
    conn.close()
    return int(row[0]) if row else 1


# =========================
# Invite cache
# =========================
invite_cache: dict[int, dict[str, int]] = {}


async def refresh_invites_for_guild(guild: discord.Guild):
    try:
        invites = await guild.invites()
        invite_cache[guild.id] = {inv.code: (inv.uses or 0) for inv in invites}
    except discord.Forbidden:
        invite_cache[guild.id] = {}
    except discord.HTTPException:
        pass


async def detect_used_invite(guild: discord.Guild) -> tuple[str | None, discord.Invite | None]:
    try:
        current = await guild.invites()
    except (discord.Forbidden, discord.HTTPException):
        return None, None

    old = invite_cache.get(guild.id, {})
    used_invite_obj = None

    for inv in current:
        prev_uses = old.get(inv.code, 0)
        now_uses = inv.uses or 0
        if now_uses > prev_uses:
            used_invite_obj = inv
            break

    invite_cache[guild.id] = {inv.code: (inv.uses or 0) for inv in current}
    return (used_invite_obj.code if used_invite_obj else None), used_invite_obj


# =========================
# Events
# =========================
@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")
    for g in bot.guilds:
        await refresh_invites_for_guild(g)
    print("Invite cache initialized.")


@bot.event
async def on_invite_create(invite: discord.Invite):
    if invite.guild:
        await refresh_invites_for_guild(invite.guild)


@bot.event
async def on_invite_delete(invite: discord.Invite):
    if invite.guild:
        await refresh_invites_for_guild(invite.guild)


@bot.event
async def on_member_join(member: discord.Member):
    print(f"[JOIN] {member} joined {member.guild.name} ({member.guild.id})")

    guild = member.guild
    welcome_ch = get_text_channel(guild, WELCOME_CHANNEL_ID)

    # ---- Auto-role ----
    role_status = "Skipped (AUTO_ROLE_ID not set)"
    if AUTO_ROLE_ID != 0:
        role = guild.get_role(AUTO_ROLE_ID)
        if role is None:
            role_status = "Failed (role not found)"
            print("[ROLE] Role not found. Check AUTO_ROLE_ID.")
        else:
            try:
                await member.add_roles(role, reason="Auto-role on join")
                role_status = f"Assigned {role.name}"
            except discord.Forbidden:
                role_status = "Failed (missing Manage Roles OR role hierarchy)"
                print(
                    "[ROLE] Forbidden: bot lacks Manage Roles or role is above bot.")
            except discord.HTTPException as e:
                role_status = f"Failed (HTTP error)"
                print("[ROLE] HTTP error:", repr(e))

    # ---- Invite tracking ----
    used_code, used_inv = await detect_used_invite(guild)

    inviter_text = "Unknown"
    invite_code_text = "Unknown"
    total_invites_text = "Unknown"

    if used_inv and used_inv.inviter:
        inviter = used_inv.inviter
        invite_code_text = used_inv.code
        inviter_text = f"{inviter} ({inviter.mention})"
        joins = inc_invite_joins(guild.id, inviter.id)
        total_invites_text = str(joins)

        await modlog(guild, "Member Joined (Invite Tracked)", [
            ("Member", fmt_user(member)),
            ("Invited By", fmt_user(inviter)),
            ("Invite Code", used_inv.code),
            ("Total Invites (tracked)", str(joins)),
            ("Auto-role", role_status),
        ], color=0x57F287)
    else:
        await modlog(guild, "Member Joined", [
            ("Member", fmt_user(member)),
            ("Invite", "Could not determine (missing perms/vanity/offline/cache)"),
            ("Auto-role", role_status),
        ], color=0x57F287)

    # ---- Welcome message ----
    if welcome_ch:
        msg = (
            f"Welcome {member.mention} 👋\n"
            f"Invited by: **{inviter_text}**\n"
            f"Invite code: `{invite_code_text}` • Total invites (tracked): **{total_invites_text}**\n"
            f"Role: **{role_status}**"
        )
        await welcome_ch.send(msg)
    else:
        print("[JOIN] Welcome channel not found. Check WELCOME_CHANNEL_ID.")


@bot.event
async def on_member_remove(member: discord.Member):
    print(f"[LEAVE] {member} left {member.guild.name} ({member.guild.id})")

    guild = member.guild
    leave_ch = get_text_channel(guild, LEAVE_CHANNEL_ID) or get_text_channel(
        guild, WELCOME_CHANNEL_ID)

    if leave_ch:
        try:
            await leave_ch.send(f"{member.name} left the server.")
        except Exception as e:
            print("[LEAVE] Failed to send leave message:", repr(e))
    else:
        print(
            "[LEAVE] Leave channel not found. Check LEAVE_CHANNEL_ID / WELCOME_CHANNEL_ID.")

    await modlog(guild, "Member Left", [
        ("Member", fmt_user(member)),
    ], color=0xED4245)


# =========================
# Moderation Commands
# =========================
@bot.command()
@commands.has_permissions(kick_members=True)
async def kick(ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
    await member.kick(reason=f"{ctx.author}: {reason}")
    await ctx.reply(f"✅ Kicked {member.mention}.")
    await modlog(ctx.guild, "Kick", [
        ("User", fmt_user(member)),
        ("Moderator", fmt_user(ctx.author)),
        ("Reason", reason),
        ("Channel", ctx.channel.mention),
    ], color=0xF0B429)


@bot.command()
@commands.has_permissions(ban_members=True)
async def ban(ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
    await member.ban(reason=f"{ctx.author}: {reason}", delete_message_days=0)
    await ctx.reply(f"✅ Banned {member.mention}.")
    await modlog(ctx.guild, "Ban", [
        ("User", fmt_user(member)),
        ("Moderator", fmt_user(ctx.author)),
        ("Reason", reason),
        ("Channel", ctx.channel.mention),
    ], color=0xED4245)


@bot.command()
@commands.has_permissions(ban_members=True)
async def unban(ctx: commands.Context, *, user_tag: str):
    bans = [entry async for entry in ctx.guild.bans(limit=2000)]
    target = None
    for entry in bans:
        if str(entry.user).lower() == user_tag.lower():
            target = entry.user
            break
    if not target:
        await ctx.reply("❌ Couldn't find that user in bans. Use `name#1234` exactly.")
        return

    await ctx.guild.unban(target, reason=f"{ctx.author}: unban")
    await ctx.reply(f"✅ Unbanned {target}.")
    await modlog(ctx.guild, "Unban", [
        ("User", fmt_user(target)),
        ("Moderator", fmt_user(ctx.author)),
        ("Channel", ctx.channel.mention),
    ], color=0x57F287)


@bot.command(name="mute")
@commands.has_permissions(moderate_members=True)
async def mute(ctx: commands.Context, member: discord.Member, duration: str, *, reason: str = "No reason provided"):
    delta = parse_duration(duration)
    if not delta:
        await ctx.reply("❌ Invalid duration. Use like `10m`, `2h`, `1d`.")
        return

    until = datetime.utcnow() + delta
    await member.timeout(until, reason=f"{ctx.author}: {reason}")
    await ctx.reply(f"✅ Timed out {member.mention} for `{duration}`.")
    await modlog(ctx.guild, "Timeout (Mute)", [
        ("User", fmt_user(member)),
        ("Moderator", fmt_user(ctx.author)),
        ("Duration", duration),
        ("Reason", reason),
        ("Channel", ctx.channel.mention),
    ], color=0xFAA61A)


@bot.command(name="unmute")
@commands.has_permissions(moderate_members=True)
async def unmute(ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
    await member.timeout(None, reason=f"{ctx.author}: {reason}")
    await ctx.reply(f"✅ Removed timeout from {member.mention}.")
    await modlog(ctx.guild, "Timeout Removed (Unmute)", [
        ("User", fmt_user(member)),
        ("Moderator", fmt_user(ctx.author)),
        ("Reason", reason),
        ("Channel", ctx.channel.mention),
    ], color=0x57F287)


@bot.command()
@commands.has_permissions(manage_messages=True)
async def purge(ctx: commands.Context, amount: int):
    if amount < 1 or amount > 200:
        await ctx.reply("❌ Amount must be between 1 and 200.")
        return

    deleted = await ctx.channel.purge(limit=amount + 1)
    await ctx.send(f"🧹 Deleted {len(deleted)-1} messages.", delete_after=3)

    await modlog(ctx.guild, "Purge", [
        ("Moderator", fmt_user(ctx.author)),
        ("Channel", ctx.channel.mention),
        ("Amount", str(amount)),
    ], color=0x5865F2)


@bot.command()
@commands.has_permissions(moderate_members=True)
async def warn(ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
    conn = db()
    conn.execute(
        "INSERT INTO warnings (guild_id, user_id, moderator_id, reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (ctx.guild.id, member.id, ctx.author.id,
         reason, datetime.utcnow().isoformat())
    )
    conn.commit()
    conn.close()

    await ctx.reply(f"⚠️ Warned {member.mention}: {reason}")
    await modlog(ctx.guild, "Warn", [
        ("User", fmt_user(member)),
        ("Moderator", fmt_user(ctx.author)),
        ("Reason", reason),
        ("Channel", ctx.channel.mention),
    ], color=0xFEE75C)


@bot.command()
@commands.has_permissions(moderate_members=True)
async def warnings(ctx: commands.Context, member: discord.Member):
    conn = db()
    rows = conn.execute(
        "SELECT id, moderator_id, reason, created_at FROM warnings WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 10",
        (ctx.guild.id, member.id)
    ).fetchall()
    conn.close()

    if not rows:
        await ctx.reply(f"{member.mention} has no warnings.")
        return

    lines = []
    for wid, mod_id, reason, created_at in rows:
        lines.append(
            f"**#{wid}** • <@{mod_id}> • {created_at.split('T')[0]} • {reason}")

    embed = discord.Embed(
        title=f"Warnings for {member}",
        description="\n".join(lines),
        color=0xFEE75C
    )
    await ctx.reply(embed=embed)


@bot.command()
@commands.has_permissions(administrator=True)
async def clearwarnings(ctx: commands.Context, member: discord.Member):
    conn = db()
    conn.execute("DELETE FROM warnings WHERE guild_id=? AND user_id=?",
                 (ctx.guild.id, member.id))
    conn.commit()
    conn.close()

    await ctx.reply(f"✅ Cleared warnings for {member.mention}.")
    await modlog(ctx.guild, "Clear Warnings", [
        ("User", fmt_user(member)),
        ("Moderator", fmt_user(ctx.author)),
        ("Channel", ctx.channel.mention),
    ], color=0x57F287)


# =========================
# Admin setup commands
# =========================
@bot.command()
@commands.has_permissions(administrator=True)
async def setwelcome(ctx: commands.Context, channel: discord.TextChannel):
    global WELCOME_CHANNEL_ID
    WELCOME_CHANNEL_ID = channel.id
    await ctx.reply(f"Welcome channel set to {channel.mention}. Persist in .env:\n`WELCOME_CHANNEL_ID={channel.id}`")


@bot.command()
@commands.has_permissions(administrator=True)
async def setleave(ctx: commands.Context, channel: discord.TextChannel):
    global LEAVE_CHANNEL_ID
    LEAVE_CHANNEL_ID = channel.id
    await ctx.reply(f"Leave channel set to {channel.mention}. Persist in .env:\n`LEAVE_CHANNEL_ID={channel.id}`")


@bot.command()
@commands.has_permissions(administrator=True)
async def setmodlog(ctx: commands.Context, channel: discord.TextChannel):
    global MODLOG_CHANNEL_ID
    MODLOG_CHANNEL_ID = channel.id
    await ctx.reply(f"Modlog channel set to {channel.mention}. Persist in .env:\n`MODLOG_CHANNEL_ID={channel.id}`")


@bot.command()
@commands.has_permissions(administrator=True)
async def setautorole(ctx: commands.Context, role: discord.Role):
    global AUTO_ROLE_ID
    AUTO_ROLE_ID = role.id
    await ctx.reply(f"Auto-role set to **{role.name}**. Persist in .env:\n`AUTO_ROLE_ID={role.id}`")


@bot.command()
async def helpmod(ctx: commands.Context):
    await ctx.reply(
        "**Moderation commands**\n"
        f"`{PREFIX}kick @user reason`\n"
        f"`{PREFIX}ban @user reason`\n"
        f"`{PREFIX}unban name#1234`\n"
        f"`{PREFIX}mute @user 10m reason`\n"
        f"`{PREFIX}unmute @user reason`\n"
        f"`{PREFIX}purge 50`\n"
        f"`{PREFIX}warn @user reason`\n"
        f"`{PREFIX}warnings @user`\n"
        f"`{PREFIX}clearwarnings @user`\n"
        "\n**Admin setup**\n"
        f"`{PREFIX}setwelcome #channel`\n"
        f"`{PREFIX}setleave #channel`\n"
        f"`{PREFIX}setmodlog #channel`\n"
        f"`{PREFIX}setautorole @role`\n"
    )


bot.run(TOKEN)
