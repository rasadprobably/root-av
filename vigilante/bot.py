import os
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, UTC
from pathlib import Path
from urllib.parse import urlparse

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv


# =========================
# Load env
# =========================
ENV_PATH = Path(__file__).with_name(".env")
load_dotenv(dotenv_path=ENV_PATH, override=True)

TOKEN = (os.getenv("DISCORD_TOKEN") or "").strip()
PREFIX = (os.getenv("PREFIX") or "!").strip()

SEC_LOG_CHANNEL_ID = int(os.getenv("SEC_LOG_CHANNEL_ID") or "0")

# Anti-spam
SPAM_MSG_LIMIT = int(os.getenv("SPAM_MSG_LIMIT") or "6")
SPAM_WINDOW_SEC = int(os.getenv("SPAM_WINDOW_SEC") or "7")
TIMEOUT_MINUTES = int(os.getenv("TIMEOUT_MINUTES") or "10")

# Anti-raid
JOIN_SPIKE_COUNT = int(os.getenv("JOIN_SPIKE_COUNT") or "5")
JOIN_SPIKE_WINDOW_SEC = int(os.getenv("JOIN_SPIKE_WINDOW_SEC") or "12")
NEW_ACCOUNT_DAYS = int(os.getenv("NEW_ACCOUNT_DAYS") or "3")

# Links/invites
BLOCK_INVITES = (os.getenv("BLOCK_INVITES") or "1").strip() == "1"
BLOCK_LINKS = (os.getenv("BLOCK_LINKS") or "0").strip() == "1"
ALLOWED_DOMAINS = (os.getenv("ALLOWED_DOMAINS") or "").strip()
ALLOWED_DOMAINS_SET = {d.strip().lower()
                       for d in ALLOWED_DOMAINS.split(",") if d.strip()}

# Quarantine / verification
ENABLE_QUARANTINE = (os.getenv("ENABLE_QUARANTINE") or "1").strip() == "1"
QUARANTINE_ROLE_ID = int(os.getenv("QUARANTINE_ROLE_ID") or "0")
VERIFY_CHANNEL_ID = int(os.getenv("VERIFY_CHANNEL_ID") or "0")
VERIFY_PHRASE = (os.getenv("VERIFY_PHRASE") or "I AGREE").strip()

# Anti-nuke
ANTI_NUKE = (os.getenv("ANTI_NUKE") or "1").strip() == "1"
NUKE_WINDOW_SEC = int(os.getenv("NUKE_WINDOW_SEC") or "20")
NUKE_THRESHOLD = int(os.getenv("NUKE_THRESHOLD") or "3")
PANIC_LOCK_MINUTES = int(os.getenv("PANIC_LOCK_MINUTES") or "30")

# Trusted allowlists


def parse_id_list(s: str) -> set[int]:
    s = (s or "").strip()
    if not s or s == "0":
        return set()
    out = set()
    for part in s.split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out


TRUSTED_ROLE_IDS = parse_id_list(os.getenv("TRUSTED_ROLE_IDS") or "0")
TRUSTED_USER_IDS = parse_id_list(os.getenv("TRUSTED_USER_IDS") or "0")

# Optional: stricter defaults during panic
PANIC_SLOWMODE_SEC = int(os.getenv("PANIC_SLOWMODE_SEC") or "10")
# reduce spam limit by this during panic
PANIC_SPAM_LIMIT_BOOST = int(os.getenv("PANIC_SPAM_LIMIT_BOOST") or "2")

if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN in .env")

print("Loaded .env from:", ENV_PATH)
print("PREFIX:", PREFIX)
print("SEC_LOG_CHANNEL_ID:", SEC_LOG_CHANNEL_ID)
print("ENABLE_QUARANTINE:", ENABLE_QUARANTINE,
      "QUARANTINE_ROLE_ID:", QUARANTINE_ROLE_ID)
print("ANTI_NUKE:", ANTI_NUKE, "NUKE_THRESHOLD:",
      NUKE_THRESHOLD, "NUKE_WINDOW_SEC:", NUKE_WINDOW_SEC)
print("BLOCK_INVITES:", BLOCK_INVITES, "BLOCK_LINKS:", BLOCK_LINKS)
print("ALLOWED_DOMAINS:", ", ".join(sorted(ALLOWED_DOMAINS_SET)) or "(none)")


# =========================
# Discord
# =========================
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True

bot = commands.Bot(command_prefix=PREFIX, intents=intents)


# =========================
# State (memory)
# =========================
# (guild_id,user_id) -> timestamps
user_msg_times = defaultdict(lambda: deque(maxlen=80))
# guild_id -> join timestamps
recent_joins = defaultdict(lambda: deque(maxlen=250))
lockdown_state = defaultdict(lambda: False)               # guild_id -> bool
# guild_id -> epoch ts
panic_until = defaultdict(lambda: 0.0)

# anti-nuke event stream: (ts, action_type, actor_id)
nuke_events = defaultdict(lambda: deque(maxlen=400))

# Dedup last seen audit log IDs so we don't re-count the same entry
last_audit_seen = defaultdict(lambda: {
    "channel_delete": None,
    "role_delete": None,
    "webhook_create": None,
    "ban": None,
})

INVITE_RE = re.compile(r"(discord\.gg/|discord\.com/invite/)", re.IGNORECASE)
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


# =========================
# Helpers
# =========================
def now_ts() -> float:
    return time.time()


def utc_now() -> datetime:
    return datetime.now(UTC)


def is_panic(guild_id: int) -> bool:
    return now_ts() < panic_until[guild_id]


def get_log_channel(guild: discord.Guild) -> discord.TextChannel | None:
    if SEC_LOG_CHANNEL_ID == 0:
        return None
    ch = guild.get_channel(SEC_LOG_CHANNEL_ID)
    return ch if isinstance(ch, discord.TextChannel) else None


async def sec_log(guild: discord.Guild, title: str, fields: list[tuple[str, str]], color: int = 0xED4245):
    ch = get_log_channel(guild)
    if not ch:
        return
    embed = discord.Embed(title=title, color=color, timestamp=utc_now())
    for k, v in fields:
        embed.add_field(name=k, value=v, inline=False)
    await ch.send(embed=embed)


def is_trusted(member: discord.Member) -> bool:
    if member.id in TRUSTED_USER_IDS:
        return True
    return any(r.id in TRUSTED_ROLE_IDS for r in member.roles)


def extract_domains(text: str) -> set[str]:
    domains = set()
    for m in URL_RE.findall(text or ""):
        try:
            host = urlparse(m).netloc.lower()
            if host.startswith("www."):
                host = host[4:]
            if host:
                domains.add(host)
        except Exception:
            pass
    return domains


async def timeout_member(member: discord.Member, minutes: int, reason: str) -> bool:
    until = utc_now() + timedelta(minutes=minutes)
    try:
        await member.timeout(until, reason=reason)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def set_lockdown(guild: discord.Guild, enabled: bool, reason: str):
    if lockdown_state[guild.id] == enabled:
        return
    lockdown_state[guild.id] = enabled
    everyone = guild.default_role

    changed, failed = 0, 0
    for ch in guild.text_channels:
        try:
            overwrites = ch.overwrites_for(everyone)
            overwrites.send_messages = False if enabled else None
            await ch.set_permissions(everyone, overwrite=overwrites, reason=reason)
            changed += 1
        except (discord.Forbidden, discord.HTTPException):
            failed += 1

    await sec_log(guild, "🔒 LOCKDOWN" if enabled else "🔓 Lockdown Lifted", [
        ("Enabled", str(enabled)),
        ("Reason", reason),
        ("Channels updated", f"{changed} (failed: {failed})"),
    ], color=0xFEE75C if enabled else 0x57F287)


async def set_slowmode_all(guild: discord.Guild, delay: int, reason: str):
    changed, failed = 0, 0
    for ch in guild.text_channels:
        try:
            await ch.edit(slowmode_delay=delay, reason=reason)
            changed += 1
        except (discord.Forbidden, discord.HTTPException):
            failed += 1
    await sec_log(guild, "🐢 Slowmode Updated", [
        ("Delay", f"{delay}s"),
        ("Reason", reason),
        ("Channels updated", f"{changed} (failed: {failed})"),
    ], color=0x5865F2)


async def apply_quarantine(member: discord.Member, reason: str) -> tuple[bool, str]:
    if not ENABLE_QUARANTINE or QUARANTINE_ROLE_ID == 0:
        return False, "Quarantine disabled / role not set"
    role = member.guild.get_role(QUARANTINE_ROLE_ID)
    if not role:
        return False, "Quarantine role not found"
    try:
        await member.add_roles(role, reason=reason)
        return True, f"Applied {role.name}"
    except discord.Forbidden:
        return False, "Missing Manage Roles / hierarchy"
    except discord.HTTPException:
        return False, "HTTP error"


async def remove_quarantine(member: discord.Member, reason: str) -> tuple[bool, str]:
    if QUARANTINE_ROLE_ID == 0:
        return False, "Quarantine role not set"
    role = member.guild.get_role(QUARANTINE_ROLE_ID)
    if not role:
        return False, "Quarantine role not found"
    if role not in member.roles:
        return True, "Not quarantined"
    try:
        await member.remove_roles(role, reason=reason)
        return True, "Removed quarantine"
    except discord.Forbidden:
        return False, "Missing Manage Roles / hierarchy"
    except discord.HTTPException:
        return False, "HTTP error"


def record_nuke_event(guild_id: int, action_type: str, actor_id: int | None):
    nuke_events[guild_id].append((now_ts(), action_type, actor_id or 0))


def nuke_count_recent(guild_id: int, window_sec: int) -> int:
    cutoff = now_ts() - window_sec
    return sum(1 for (ts, _act, _aid) in nuke_events[guild_id] if ts >= cutoff)


async def trigger_panic(guild: discord.Guild, reason: str):
    # Panic = lockdown + slowmode + stricter enforcement + quarantine new joins
    panic_until[guild.id] = now_ts() + (PANIC_LOCK_MINUTES * 60)
    await set_lockdown(guild, True, f"PANIC: {reason}")
    await set_slowmode_all(guild, PANIC_SLOWMODE_SEC, f"PANIC: {reason}")
    await sec_log(guild, "🚨 PANIC MODE ENABLED", [
        ("Duration", f"{PANIC_LOCK_MINUTES} minutes"),
        ("Reason", reason),
        ("What it does", "Lockdown + slowmode + stricter spam/link rules + quarantine joins"),
    ], color=0xED4245)


# =========================
# Anti-nuke watcher (audit log)
# =========================
@tasks.loop(seconds=4)
async def audit_watch():
    if not ANTI_NUKE:
        return

    for guild in bot.guilds:
        if is_panic(guild.id):
            continue

        try:
            # CHANNEL DELETE
            async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.channel_delete):
                last_id = last_audit_seen[guild.id]["channel_delete"]
                if last_id == entry.id:
                    break
                last_audit_seen[guild.id]["channel_delete"] = entry.id

                actor = entry.user
                if actor and actor.id in TRUSTED_USER_IDS:
                    break
                record_nuke_event(guild.id, "channel_delete",
                                  actor.id if actor else 0)
                break

            # ROLE DELETE
            async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.role_delete):
                last_id = last_audit_seen[guild.id]["role_delete"]
                if last_id == entry.id:
                    break
                last_audit_seen[guild.id]["role_delete"] = entry.id

                actor = entry.user
                if actor and actor.id in TRUSTED_USER_IDS:
                    break
                record_nuke_event(guild.id, "role_delete",
                                  actor.id if actor else 0)
                break

            # WEBHOOK CREATE
            async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.webhook_create):
                last_id = last_audit_seen[guild.id]["webhook_create"]
                if last_id == entry.id:
                    break
                last_audit_seen[guild.id]["webhook_create"] = entry.id

                actor = entry.user
                if actor and actor.id in TRUSTED_USER_IDS:
                    break
                record_nuke_event(guild.id, "webhook_create",
                                  actor.id if actor else 0)
                break

            # BANS
            async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.ban):
                last_id = last_audit_seen[guild.id]["ban"]
                if last_id == entry.id:
                    break
                last_audit_seen[guild.id]["ban"] = entry.id

                actor = entry.user
                if actor and actor.id in TRUSTED_USER_IDS:
                    break
                record_nuke_event(guild.id, "ban", actor.id if actor else 0)
                break

            count = nuke_count_recent(guild.id, NUKE_WINDOW_SEC)
            if count >= NUKE_THRESHOLD:
                await trigger_panic(guild, f"Audit-log nuke pattern: {count} events/{NUKE_WINDOW_SEC}s")

        except discord.Forbidden:
            # Missing View Audit Log
            pass
        except discord.HTTPException:
            pass


# =========================
# Events
# =========================
@bot.event
async def on_ready():
    print(f"Vigilante online as {bot.user} (ID: {bot.user.id})")

    # Presence
    try:
        await bot.change_presence(
            activity=discord.Activity(
                type=discord.ActivityType.watching, name="for raids"),
            status=discord.Status.online,
        )
    except Exception:
        pass

    if not audit_watch.is_running():
        audit_watch.start()


@bot.event
async def on_member_join(member: discord.Member):
    guild = member.guild
    ts = now_ts()
    recent_joins[guild.id].append(ts)

    # Join spike detection → lockdown + slowmode
    window_start = ts - JOIN_SPIKE_WINDOW_SEC
    joins_in_window = [t for t in recent_joins[guild.id] if t >= window_start]
    if len(joins_in_window) >= JOIN_SPIKE_COUNT and not lockdown_state[guild.id]:
        await set_lockdown(guild, True, f"Join spike: {len(joins_in_window)} joins/{JOIN_SPIKE_WINDOW_SEC}s")
        await set_slowmode_all(guild, 5, "Join spike mitigation")

    # New account mitigation (optional)
    try:
        # member.created_at is timezone-aware already
        age_days = (utc_now() - member.created_at.astimezone(UTC)).days
    except Exception:
        age_days = 9999

    if NEW_ACCOUNT_DAYS > 0 and age_days < NEW_ACCOUNT_DAYS and not is_trusted(member):
        ok = await timeout_member(member, TIMEOUT_MINUTES, f"New account (<{NEW_ACCOUNT_DAYS}d) auto-timeout")
        await sec_log(guild, "🛡️ New Account Mitigation", [
            ("Member", f"{member} ({member.id})"),
            ("Account age (days)", str(age_days)),
            ("Action", "Timeout" if ok else "Failed (perms/hierarchy)"),
        ], color=0xFAA61A)

    # Quarantine joins (always during panic; otherwise if enabled)
    if (ENABLE_QUARANTINE or is_panic(guild.id)) and not is_trusted(member):
        ok, msg = await apply_quarantine(member, "Auto quarantine on join")
        if ok:
            await sec_log(guild, "🧱 Quarantine Applied", [
                ("Member", f"{member} ({member.id})"),
                ("Reason", "New join quarantine"),
            ], color=0x5865F2)

        # Prompt verification (optional)
        if VERIFY_CHANNEL_ID:
            ch = guild.get_channel(VERIFY_CHANNEL_ID)
            if isinstance(ch, discord.TextChannel):
                try:
                    await ch.send(f"{member.mention} welcome — type **{VERIFY_PHRASE}** here to get verified.")
                except Exception:
                    pass


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return

    await bot.process_commands(message)

    if not message.guild:
        return

    guild = message.guild
    author = message.author
    if not isinstance(author, discord.Member):
        return

    # Verify flow: user types VERIFY_PHRASE in verify channel
    if ENABLE_QUARANTINE and VERIFY_CHANNEL_ID and message.channel.id == VERIFY_CHANNEL_ID:
        if message.content.strip().lower() == VERIFY_PHRASE.strip().lower():
            ok, msg = await remove_quarantine(author, "User verified")
            if ok:
                await message.reply("✅ Verified. You're in.")
                await sec_log(guild, "✅ User Verified", [("User", f"{author} ({author.id})")], color=0x57F287)
            else:
                await message.reply(f"Couldn’t verify (permission issue): {msg}")
            return

    # Trusted bypass
    if is_trusted(author):
        return

    content = message.content or ""
    panic = is_panic(guild.id)

    # During panic: tighter spam limit
    spam_limit = max(3, SPAM_MSG_LIMIT -
                     PANIC_SPAM_LIMIT_BOOST) if panic else SPAM_MSG_LIMIT

    # Mass mention protection
    mention_count = len(message.mentions)
    has_everyone = "@everyone" in content or "@here" in content
    if has_everyone or mention_count >= 6:
        try:
            await message.delete()
        except Exception:
            pass
        ok = await timeout_member(author, TIMEOUT_MINUTES, "Mass mention / everyone ping")
        await sec_log(guild, "🚫 Mass Mention Blocked", [
            ("User", f"{author} ({author.id})"),
            ("Channel", f"{message.channel} ({message.channel.id})"),
            ("Mentions", str(mention_count)),
            ("Everyone/Here", str(has_everyone)),
            ("Action", "Deleted + Timeout" if ok else "Deleted (timeout failed)"),
        ])
        return

    # Invite blocking
    if (BLOCK_INVITES or panic) and INVITE_RE.search(content):
        try:
            await message.delete()
        except Exception:
            pass
        ok = await timeout_member(author, TIMEOUT_MINUTES, "Invite link blocked")
        await sec_log(guild, "🚫 Invite Link Blocked", [
            ("User", f"{author} ({author.id})"),
            ("Channel", f"{message.channel} ({message.channel.id})"),
            ("Action", "Deleted + Timeout" if ok else "Deleted (timeout failed)"),
        ])
        return

    # Link blocking (optional, but forced during panic)
    if (BLOCK_LINKS or panic) and URL_RE.search(content):
        domains = extract_domains(content)
        allowed = all((d in ALLOWED_DOMAINS_SET)
                      for d in domains) if domains else True
        if panic or not allowed:
            try:
                await message.delete()
            except Exception:
                pass
            ok = await timeout_member(author, TIMEOUT_MINUTES, f"Blocked domains: {', '.join(sorted(domains))}")
            await sec_log(guild, "🚫 Link Blocked", [
                ("User", f"{author} ({author.id})"),
                ("Channel", f"{message.channel} ({message.channel.id})"),
                ("Domains", ", ".join(sorted(domains))[:900] or "unknown"),
                ("Action", "Deleted + Timeout" if ok else "Deleted (timeout failed)"),
                ("Panic", str(panic)),
            ])
            return

    # Spam burst detection
    key = (guild.id, author.id)
    ts = now_ts()
    user_msg_times[key].append(ts)

    window_start = ts - SPAM_WINDOW_SEC
    burst = [t for t in user_msg_times[key] if t >= window_start]
    if len(burst) >= spam_limit:
        deleted = 0
        try:
            async for m in message.channel.history(limit=50):
                if m.author.id == author.id and (now_ts() - m.created_at.timestamp()) <= SPAM_WINDOW_SEC + 5:
                    try:
                        await m.delete()
                        deleted += 1
                    except Exception:
                        pass
        except Exception:
            pass

        ok = await timeout_member(author, TIMEOUT_MINUTES, f"Spam: {len(burst)} msgs/{SPAM_WINDOW_SEC}s")
        await sec_log(guild, "🧹 Spam Mitigation", [
            ("User", f"{author} ({author.id})"),
            ("Channel", f"{message.channel} ({message.channel.id})"),
            ("Burst", f"{len(burst)} msgs/{SPAM_WINDOW_SEC}s"),
            ("Deleted", str(deleted)),
            ("Action", "Timeout" if ok else "Failed to timeout (perms/hierarchy)"),
            ("Panic", str(panic)),
        ], color=0xFAA61A)


# =========================
# Commands (grouped under !vig ...)
# =========================
@bot.group(name="vig", invoke_without_command=True)
@commands.has_permissions(administrator=True)
async def vig(ctx: commands.Context):
    await ctx.reply(
        "**Vigilante — security commands**\n"
        f"- `{PREFIX}vig status`\n"
        f"- `{PREFIX}vig lockdown` / `{PREFIX}vig unlock`\n"
        f"- `{PREFIX}vig panic` / `{PREFIX}vig unpanic`\n"
        f"- `{PREFIX}vig verify @user`\n"
        f"- `{PREFIX}vig config`\n"
    )


@vig.command(name="status")
@commands.has_permissions(administrator=True)
async def vig_status(ctx: commands.Context):
    await ctx.reply(
        "**Vigilante status**\n"
        f"- Lockdown: `{lockdown_state[ctx.guild.id]}`\n"
        f"- Panic: `{is_panic(ctx.guild.id)}`\n"
        f"- Spam: `{SPAM_MSG_LIMIT} msgs / {SPAM_WINDOW_SEC}s` → timeout `{TIMEOUT_MINUTES}m`\n"
        f"- Join spike: `{JOIN_SPIKE_COUNT} joins / {JOIN_SPIKE_WINDOW_SEC}s`\n"
        f"- New account: `<{NEW_ACCOUNT_DAYS} days`\n"
        f"- Quarantine: `{ENABLE_QUARANTINE}` role_id `{QUARANTINE_ROLE_ID}`\n"
        f"- Verify channel: `{VERIFY_CHANNEL_ID}` phrase: `{VERIFY_PHRASE}`\n"
        f"- Anti-nuke: `{ANTI_NUKE}` threshold `{NUKE_THRESHOLD}/{NUKE_WINDOW_SEC}s`\n"
        f"- Block invites: `{BLOCK_INVITES}` | Block links: `{BLOCK_LINKS}` (panic forces link block)\n"
    )


@vig.command(name="lockdown")
@commands.has_permissions(administrator=True)
async def vig_lockdown(ctx: commands.Context):
    await set_lockdown(ctx.guild, True, f"Manual lockdown by {ctx.author}")
    await ctx.reply("🔒 Lockdown enabled.")


@vig.command(name="unlock")
@commands.has_permissions(administrator=True)
async def vig_unlock(ctx: commands.Context):
    await set_lockdown(ctx.guild, False, f"Manual unlock by {ctx.author}")
    await ctx.reply("🔓 Lockdown lifted.")


@vig.command(name="panic")
@commands.has_permissions(administrator=True)
async def vig_panic(ctx: commands.Context):
    await trigger_panic(ctx.guild, f"Manual panic by {ctx.author}")
    await ctx.reply("🚨 Panic mode enabled.")


@vig.command(name="unpanic")
@commands.has_permissions(administrator=True)
async def vig_unpanic(ctx: commands.Context):
    panic_until[ctx.guild.id] = 0.0
    await set_slowmode_all(ctx.guild, 0, f"Unpanic by {ctx.author}")
    await ctx.reply("✅ Panic mode disabled (slowmode reset).")


@vig.command(name="verify")
@commands.has_permissions(administrator=True)
async def vig_verify(ctx: commands.Context, member: discord.Member):
    ok, msg = await remove_quarantine(member, f"Manual verify by {ctx.author}")
    await ctx.reply("✅ Verified." if ok else f"❌ Failed: {msg}")


@vig.command(name="config")
@commands.has_permissions(administrator=True)
async def vig_config(ctx: commands.Context):
    allowed = ", ".join(sorted(ALLOWED_DOMAINS_SET)) or "(none)"
    await ctx.reply(
        "**Vigilante config**\n"
        f"- SEC_LOG_CHANNEL_ID: `{SEC_LOG_CHANNEL_ID}`\n"
        f"- BLOCK_INVITES: `{BLOCK_INVITES}`\n"
        f"- BLOCK_LINKS: `{BLOCK_LINKS}`\n"
        f"- ALLOWED_DOMAINS: `{allowed}`\n"
        f"- ENABLE_QUARANTINE: `{ENABLE_QUARANTINE}`\n"
        f"- QUARANTINE_ROLE_ID: `{QUARANTINE_ROLE_ID}`\n"
        f"- VERIFY_CHANNEL_ID: `{VERIFY_CHANNEL_ID}`\n"
        f"- VERIFY_PHRASE: `{VERIFY_PHRASE}`\n"
        f"- TRUSTED_ROLE_IDS: `{sorted(TRUSTED_ROLE_IDS)}`\n"
        f"- TRUSTED_USER_IDS: `{sorted(TRUSTED_USER_IDS)}`\n"
    )


bot.run(TOKEN)
