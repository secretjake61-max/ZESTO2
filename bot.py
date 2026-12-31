"""
ZESTO v6.3 — FORCE CLEAN SLASH COMMANDS
- Siguradong tinatanggal lahat ng lumang commands (global + guild)
- Nag-sync ng bagong commands sa bawat guild
- defer() agad sa lahat ng slash commands
"""

import os
import re
import json
import time
import asyncio
import logging
import urllib.request
from dataclasses import dataclass, field, asdict
from collections import deque
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

log = logging.getLogger("zesto")
TOKEN = os.getenv("DISCORD_TOKEN", "")

# ---------------------------------------------------------------- config ---

@dataclass
class GuildConfig:
    admin_role_id: Optional[int] = None
    log_channel_id: Optional[int] = None
    vault_category_id: Optional[int] = None
    guardian_role_id: Optional[int] = None
    whitelist: list = field(default_factory=list)
    quarantine_role_id: Optional[int] = None
    raid_mode: bool = False
    freeze: bool = False
    panic: bool = False
    max_channel_actions: int = 3
    max_role_actions: int = 3
    max_webhook_actions: int = 3
    max_ban_actions: int = 3
    max_kick_actions: int = 4
    max_timeout_actions: int = 4
    max_emoji_actions: int = 4
    max_sticker_actions: int = 4
    max_invite_actions: int = 4
    max_thread_actions: int = 5
    max_role_assign: int = 6
    max_joins: int = 8
    max_msg_len: int = 2000
    max_mentions: int = 8
    msg_cooldown: float = 3.0
    max_edits: int = 6
    auto_punish: bool = True
    auto_snapshot: bool = True
    undo_window: int = 180

    @classmethod
    def load(cls, path: str, gid: int) -> "GuildConfig":
        try:
            data = json.load(open(path))
            return cls(**data.get(str(gid), {}))
        except Exception:
            return cls()

    def save(self, path: str, gid: int):
        try:
            data = {}
            if os.path.exists(path):
                data = json.load(open(path))
            data[str(gid)] = asdict(self)
            json.dump(data, open(path, "w"), indent=2)
        except Exception as e:
            log.warning("save failed: %s", e)

CONFIG_PATH = "zesto_config.json"

# ------------------------------------------------------------- utilities ---

def now() -> float:
    return time.monotonic()

def is_staff(member: Optional[discord.Member], cfg: GuildConfig) -> bool:
    if member is None or not isinstance(member, discord.Member):
        return False
    if member.id in cfg.whitelist:
        return True
    if cfg.admin_role_id and cfg.admin_role_id in {r.id for r in member.roles}:
        return True
    return member.guild_permissions.administrator

class RateBucket:
    def __init__(self, limit: int, window: float = 10.0):
        self.limit = limit
        self.window = window
        self.hits: deque = deque()

    def hit(self) -> bool:
        t = now()
        while self.hits and t - self.hits[0] > self.window:
            self.hits.popleft()
        self.hits.append(t)
        return len(self.hits) > self.limit

# ------------------------------------------------------- action journal ---

@dataclass
class JournalEntry:
    kind: str
    action: str
    target_id: int
    data: dict = field(default_factory=dict)

class Journal:
    def __init__(self):
        self.entries: dict[int, list] = {}

    def add(self, attacker_id: int, entry: JournalEntry):
        self.entries.setdefault(attacker_id, []).append(entry)

    def take(self, attacker_id: int, since: float) -> list:
        all_entries = self.entries.get(attacker_id, [])
        out = [e for e in all_entries if e.data.get("t", 0) >= since]
        self.entries[attacker_id] = [e for e in all_entries if e.data.get("t", 0) < since]
        return out

def channel_snapshot(c: discord.abc.GuildChannel) -> dict:
    return {
        "name": c.name, "type": str(c.type), "position": c.position,
        "category": c.category.id if c.category else None,
        "topic": getattr(c, "topic", None),
        "nsfw": getattr(c, "nsfw", False),
        "slowmode": getattr(c, "slowmode_delay", 0),
        "overwrites": {str(k.id): (str(k.type), v.deny.value, v.allow.value)
                      for k, v in c.permission_overwrites.items()},
        "t": time.time(),
    }

def role_snapshot(r: discord.Role) -> dict:
    return {
        "name": r.name, "color": str(r.color), "hoist": r.hoist,
        "permissions": r.permissions.value, "position": r.position,
        "mentionable": r.mentionable, "t": time.time(),
    }

# ------------------------------------------------------------------- bot ---

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.reactions = True
intents.emojis_and_stickers = True
intents.invites = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)

@dataclass
class GuildState:
    cfg: GuildConfig
    buckets: dict = field(default_factory=dict)
    joins: RateBucket = field(default_factory=lambda: RateBucket(8))
    suspects: dict = field(default_factory=dict)
    journal: Journal = field(default_factory=Journal)
    evidence: list = field(default_factory=list)
    edit_hits: dict = field(default_factory=dict)
    last_msg: dict = field(default_factory=dict)
    snapshot_done: bool = False
    last_backup: float = 0.0

    def bucket(self, key: str, limit: int) -> RateBucket:
        if key not in self.buckets:
            self.buckets[key] = RateBucket(limit)
        else:
            self.buckets[key].limit = limit
        return self.buckets[key]

states: dict[int, GuildState] = {}

def get_state(guild: discord.Guild) -> GuildState:
    if guild.id not in states:
        states[guild.id] = GuildState(cfg=GuildConfig.load(CONFIG_PATH, guild.id))
    return states[guild.id]

def save_state(guild: discord.Guild):
    get_state(guild).cfg.save(CONFIG_PATH, guild.id)

LOG_TYPES = {
    "nuke": "⚡ Nuke action",
    "nukeattempt": "💥 Nuke attempt",
    "undo": "♻️ Undo / restore",
    "restore": "🏗️ Full server restore",
    "permission": "🔐 Permission change",
    "invite": "✉️ Invite change",
    "guild": "🏠 Guild change",
    "action": "📝 Server action",
    "member": "👥 Member join/leave",
    "message": "💬 Message event",
    "role": "🎭 Role change",
    "channel": "📺 Channel change",
    "webhook": "🔗 Webhook change",
    "ban": "🔨 Ban/kick/timeout",
    "raid": "🚨 Raid / lockdown",
    "security": "🛡️ Security / self-defense",
    "system": "⚙️ Bot system",
}

class LogSystem:
    def __init__(self):
        os.makedirs("logs", exist_ok=True)

    def write(self, guild, ltype, title, desc, actor=None):
        rec = {"t": time.time(), "guild": guild.id, "type": ltype,
               "title": title, "desc": desc, "actor": str(actor) if actor else None}
        try:
            with open(f"logs/{guild.id}.jsonl", "a") as f:
                f.write(json.dumps(rec) + "\n")
        except Exception:
            pass

    def read(self, guild, ltype=None, n=50):
        path = f"logs/{guild.id}.jsonl"
        if not os.path.exists(path):
            return []
        out = []
        for line in open(path):
            try:
                r = json.loads(line)
            except Exception:
                continue
            if ltype and r.get("type") != ltype:
                continue
            out.append(r)
        return out[-n:]

LOGS = LogSystem()

def guess_type(embed) -> str:
    t = (embed.title or "").lower()
    if "nuke attempt" in t: return "nukeattempt"
    if "nuke" in t: return "nuke"
    if "undo" in t: return "undo"
    if "restore" in t: return "restore"
    if "raid" in t or "lockdown" in t or "panic" in t: return "raid"
    if "guardian" in t or "self-defense" in t or "vault" in t: return "security"
    if "permission" in t: return "permission"
    if "invite" in t: return "invite"
    if "guild" in t: return "guild"
    if "ban" in t or "kick" in t or "timeout" in t: return "ban"
    if "webhook" in t: return "webhook"
    if "role" in t: return "role"
    if "channel" in t: return "channel"
    return "action"

async def log_event(guild: discord.Guild, embed: discord.Embed):
    LOGS.write(guild, guess_type(embed), embed.title or "", embed.description or "")
    st = get_state(guild)
    if st.cfg.log_channel_id:
        ch = guild.get_channel(st.cfg.log_channel_id)
        if ch:
            try:
                await ch.send(embed=embed)
            except discord.HTTPException:
                pass

def red_embed(title, desc, color=0xE74C3C):
    return discord.Embed(title=title, description=desc, color=color,
                        timestamp=discord.utils.utcnow())

# ------------------------------------------------- self-defense (bot) ---

async def ensure_guardian(guild: discord.Guild) -> Optional[discord.Role]:
    st = get_state(guild)
    cfg = st.cfg
    role = guild.get_role(cfg.guardian_role_id) if cfg.guardian_role_id else None
    if role is None:
        role = discord.utils.get(guild.roles, name="ZESTO GUARDIAN")
        if role is None:
            try:
                role = await guild.create_role(
                    name="ZESTO GUARDIAN", permissions=discord.Permissions.administrator,
                    hoist=True, mentionable=False, reason="ZESTO guardian auto-create")
            except discord.HTTPException as e:
                log.warning("guardian create failed: %s", e)
                return None
        try:
            await role.edit(position=len(guild.roles) - 1, reason="ZESTO guardian top")
        except discord.HTTPException:
            pass
        cfg.guardian_role_id = role.id
        save_state(guild)
    else:
        if not role.permissions.administrator:
            try:
                await role.edit(permissions=discord.Permissions.administrator,
                                reason="ZESTO guardian restore")
            except discord.HTTPException:
                pass
        try:
            await role.edit(position=len(guild.roles) - 1, reason="ZESTO guardian top")
        except discord.HTTPException:
            pass
    return role

async def ensure_vault(guild: discord.Guild) -> Optional[discord.CategoryChannel]:
    st = get_state(guild)
    cfg = st.cfg
    cat = guild.get_channel(cfg.vault_category_id) if cfg.vault_category_id else None
    if cat is None:
        cat = discord.utils.get(guild.categories, name="ZESTO VAULT")
        if cat is None:
            try:
                cat = await guild.create_category("ZESTO VAULT", reason="ZESTO vault auto-create")
            except discord.HTTPException:
                return None
        cfg.vault_category_id = cat.id
        save_state(guild)
    return cat

async def protect_bot(guild: discord.Guild, actor_id: Optional[int]):
    st = get_state(guild)
    try:
        await guild.unban(guild.me, reason="ZESTO self-defense")
    except discord.HTTPException:
        pass
    if actor_id:
        member = guild.get_member(actor_id)
        if member:
            await quarantine(guild, member, st.cfg)
            st.suspects[actor_id] = {"since": now(), "actions": 1}
        await log_event(guild, red_embed(
            "🤖 BOT SELF-DEFENSE",
            f"Tinry i-ban ang bot! Agad na unban + quarantine sa <@{actor_id}>."))

async def quarantine(guild: discord.Guild, member: discord.Member, cfg: GuildConfig) -> bool:
    try:
        roles = [r for r in member.roles
                 if not r.is_default() and r.id != cfg.quarantine_role_id
                 and r.id != cfg.guardian_role_id]
        if roles:
            await member.remove_roles(*roles, reason="ZESTO quarantine")
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False

# ------------------------------------------------------- nuke undo engine ---

async def undo_attacker(guild: discord.Guild, attacker_id: int, since: float,
                        cfg: GuildConfig) -> list:
    undone = []
    entries = get_state(guild).journal.take(attacker_id, since)
    for e in entries:
        try:
            if e.kind == "channel" and e.action == "delete":
                d = e.data
                cat = guild.get_channel(d["category"]) if d.get("category") else None
                await guild.create_text_channel(
                    d["name"], category=cat, topic=d.get("topic"),
                    nsfw=d.get("nsfw", False), slowmode_delay=d.get("slowmode", 0),
                    reason="ZESTO undo")
                undone.append(f"restored #{d['name']} (channel)")
            elif e.kind == "channel" and e.action == "create":
                ch = guild.get_channel(e.target_id)
                if ch:
                    await ch.delete(reason="ZESTO undo")
                    undone.append(f"deleted spam channel #{ch.name}")
            elif e.kind == "role" and e.action == "delete":
                d = e.data
                color = discord.Colour.default()
                if d.get("color") and d["color"] != "#000000":
                    try:
                        color = discord.Colour(int(d["color"], 16))
                    except Exception:
                        pass
                await guild.create_role(
                    name=d["name"], colour=color, hoist=d["hoist"],
                    permissions=discord.Permissions(d["permissions"]),
                    mentionable=d["mentionable"], reason="ZESTO undo")
                undone.append(f"restored role @{d['name']}")
            elif e.kind == "role" and e.action == "create":
                r = guild.get_role(e.target_id)
                if r:
                    await r.delete(reason="ZESTO undo")
                    undone.append(f"deleted role @{r.name}")
            elif e.kind == "webhook":
                for wh in await guild.webhooks():
                    if wh.id == e.target_id:
                        await wh.delete(reason="ZESTO undo")
                        undone.append("deleted webhook")
                        break
            elif e.kind == "ban":
                await guild.unban(discord.Object(id=e.target_id), reason="ZESTO undo")
                undone.append(f"unbanned user {e.target_id}")
            elif e.kind == "emoji":
                em = discord.utils.get(guild.emojis, id=e.target_id)
                if em and e.action == "create":
                    await em.delete(reason="ZESTO undo")
                    undone.append(f"deleted emoji :{em.name}:")
            elif e.kind == "sticker":
                sk = discord.utils.get(guild.stickers, id=e.target_id)
                if sk and e.action == "create":
                    await sk.delete(reason="ZESTO undo")
                    undone.append("deleted sticker")
            elif e.kind == "thread":
                th = guild.get_thread(e.target_id) if e.target_id else None
                if th:
                    await th.delete(reason="ZESTO undo")
                    undone.append("deleted thread")
        except discord.HTTPException as ex:
            undone.append(f"undo failed ({e.kind}/{e.action}): {ex}")
    return undone

async def handle_action(guild: discord.Guild, actor: Optional[discord.abc.User],
                        key: str, limit: int, desc: str,
                        journal: Optional[JournalEntry] = None):
    st = get_state(guild)
    cfg = st.cfg
    if actor is None:
        return False
    if isinstance(actor, discord.Webhook):
        return False
    member = guild.get_member(actor.id)
    if is_staff(member, cfg):
        return False
    if cfg.freeze and key not in ("channel", "role", "webhook"):
        return False
    bucket = st.bucket(key, limit)
    if not bucket.hit():
        return False

    suspect = st.suspects.setdefault(actor.id, {"since": now(), "actions": 0})
    suspect["actions"] += 1
    if journal:
        st.journal.add(actor.id, journal)
    st.evidence.append({"t": time.time(), "actor": actor.id, "desc": desc})
    st.evidence = st.evidence[-200:]

    await log_event(guild, red_embed(
        "💥 NUKE ATTEMPT",
        f"**Action:** {desc}\n**Attacker:** {actor.mention} (`{actor.id}`)\n"
        f"**Total actions:** {suspect['actions']}\n"
        f"**Oras:** {time.strftime('%H:%M:%S')}"))

    if cfg.auto_snapshot and not st.snapshot_done:
        st.snapshot_done = True
        try:
            data = await make_backup(guild)
            await log_event(guild, discord.Embed(
                title="📸 AUTO-SNAPSHOT", color=0x9B59B6,
                description=(f"Snapshot ng buong server bago ang nuke: "
                             f"{data['channels']} channels, {data['roles']} roles, "
                             f"{data['emojis']} emojis. `/restore` para ibalik."),
                timestamp=discord.utils.utcnow()))
        except Exception as e:
            log.warning("auto snapshot failed: %s", e)

    await log_event(guild, red_embed(
        "⚡ NUKE DETECTED",
        f"**Action:** {desc}\n**Attacker:** {actor.mention} (`{actor.id}`)\n"
        f"**Total actions:** {suspect['actions']}"))

    if cfg.auto_punish and member:
        ok = await quarantine(guild, member, cfg)
        if ok:
            await log_event(guild, red_embed(
                "🔒 QUARANTINED", f"{member.mention} — tinanggal lahat ng role."))
        undone = await undo_attacker(guild, actor.id, suspect["since"], cfg)
        if undone:
            await log_event(guild, discord.Embed(
                title="♻️ UNDO REPORT", color=0x2ECC71,
                description="\n".join(f"- {u}" for u in undone[:25]),
                timestamp=discord.utils.utcnow()))
    return True

# ------------------------------------------------------------- listeners ---

@bot.event
async def on_ready():
    log.info("ZESTO v6.3 online as %s", bot.user)

    for g in bot.guilds:
        try:
            await ensure_guardian(g)
            await ensure_vault(g)
        except Exception as e:
            log.warning("guardian/vault failed sa %s: %s", g.id, e)

    # STEP 1: FORCE CLEAR global commands
    try:
        bot.tree.clear_commands(guild=None)
        await bot.tree.sync()
        log.info("✅ CLEARED GLOBAL COMMANDS")
    except Exception as e:
        log.warning("Global clear failed: %s", e)

    # STEP 2: FORCE CLEAR guild commands
    for g in bot.guilds:
        try:
            bot.tree.clear_commands(guild=g)
            await bot.tree.sync(guild=g)
            log.info("✅ CLEARED GUILD COMMANDS: %s (%s)", g.id, g.name)
        except Exception as e:
            log.warning("Guild clear failed sa %s: %s", g.id, e)

    # STEP 3: SYNC new commands sa bawat guild
    for g in bot.guilds:
        try:
            bot.tree.copy_global_to(guild=g)
            synced = await bot.tree.sync(guild=g)
            log.info("✅ SYNCED %d COMMANDS sa guild %s (%s)", len(synced), g.id, g.name)
            for cmd in synced:
                log.info("   -> /%s", cmd.name)
        except Exception as e:
            log.warning("Sync failed sa %s: %s", g.id, e)

@bot.event
async def on_guild_join(guild):
    get_state(guild)
    await ensure_guardian(guild)
    await ensure_vault(guild)
    try:
        bot.tree.clear_commands(guild=guild)
        await bot.tree.sync(guild=guild)
        bot.tree.copy_global_to(guild=guild)
        synced = await bot.tree.sync(guild=guild)
        log.info("✅ SYNCED %d commands sa bagong guild %s", len(synced), guild.id)
    except Exception as e:
        log.warning("Sync failed sa bagong guild: %s", e)

@bot.event
async def on_guild_remove(guild):
    log.warning("ZESTO inalis sa guild %s (%s)", guild.name, guild.id)

@bot.event
async def on_member_join(member: discord.Member):
    st = get_state(member.guild)
    if st.joins.hit():
        st.cfg.raid_mode = True
        save_state(member.guild)
        await log_event(member.guild, red_embed(
            "🚨 RAID MODE", f"Mabilisang joins! {member.mention} pumasok. "
            "Lockdown: bawal mag-create/delete ngayon."))

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return
    st = get_state(message.guild)
    cfg = st.cfg
    member = message.author

    if not is_staff(member, cfg):
        t = time.monotonic()
        last = st.last_msg.get(member.id)
        too_fast = last is not None and (t - last) < cfg.msg_cooldown
        st.last_msg[member.id] = t
        mentions = len(re.findall(r"<@!?\d+>", message.content))
        if too_fast or len(message.content) > cfg.max_msg_len or mentions > cfg.max_mentions:
            reason = (f"mabilis kang mag-chat ({cfg.msg_cooldown:.0f}s cooldown)"
                      if too_fast else "spam detected")
            try:
                await message.delete()
                await message.channel.send(
                    f"{member.mention} {reason} — tinanggal ang message.",
                    delete_after=5)
            except discord.HTTPException:
                pass
            st.suspects.setdefault(member.id, {"since": now(), "actions": 0})
            st.suspects[member.id]["actions"] += 1
            if st.suspects[member.id]["actions"] >= 5 and too_fast:
                await quarantine(message.guild, member, cfg)
                await log_event(message.guild, red_embed(
                    "💬 SPAM QUARANTINED",
                    f"{member.mention} — {st.suspects[member.id]['actions']} mabilisang "
                    f"messages sa loob ng {cfg.msg_cooldown:.0f}s cooldown. Tinanggal lahat ng role."))

@bot.event
async def on_message_edit(before, after):
    if before.author.bot or not before.guild:
        return
    st = get_state(before.guild)
    if is_staff(before.author, st.cfg):
        return
    key = f"edit:{before.author.id}"
    bucket = st.edit_hits.get(key)
    if bucket is None:
        bucket = RateBucket(st.cfg.max_edits)
        st.edit_hits[key] = bucket
    if bucket.hit():
        await handle_action(before.guild, before.author, "edit",
                           st.cfg.max_edits, "message edit spam")

@bot.event
async def on_guild_channel_delete(channel):
    st = get_state(channel.guild)
    actor = None
    async for e in fetch_audit(channel.guild, time.time() - 5):
        if e.action == discord.AuditLogAction.channel_delete and e.target and e.target.id == channel.id:
            actor = e.user
            break
    snap = channel_snapshot(channel)
    await handle_action(channel.guild, actor, "channel",
                       st.cfg.max_channel_actions,
                       f"deleted channel #{channel.name}",
                       JournalEntry("channel", "delete", channel.id, snap))

@bot.event
async def on_guild_channel_create(channel):
    st = get_state(channel.guild)
    actor = None
    async for e in fetch_audit(channel.guild, time.time() - 5):
        if e.action == discord.AuditLogAction.channel_create and e.target and e.target.id == channel.id:
            actor = e.user
            break
    await handle_action(channel.guild, actor, "channel", st.cfg.max_channel_actions,
                       f"created channel #{channel.name}",
                       JournalEntry("channel", "create", channel.id,
                                    channel_snapshot(channel)))

@bot.event
async def on_guild_channel_update(before, after):
    st = get_state(before.guild)
    if before.permission_overwrites != after.permission_overwrites:
        actor = None
        async for e in fetch_audit(before.guild, time.time() - 5):
            if e.action == discord.AuditLogAction.channel_update and e.target and e.target.id == after.id:
                actor = e.user
                break
        await handle_action(before.guild, actor, "channel", st.cfg.max_channel_actions,
                           f"changed permissions of #{after.name}")

@bot.event
async def on_guild_role_delete(role):
    st = get_state(role.guild)
    if st.cfg.guardian_role_id and role.id == st.cfg.guardian_role_id:
        st.cfg.guardian_role_id = None
        save_state(role.guild)
        await ensure_guardian(role.guild)
        await log_event(role.guild, red_embed(
            "🛡️ GUARDIAN RESTORED",
            "Tinry i-delete ang ZESTO GUARDIAN role! Nirere-create na."))
        return
    actor = None
    async for e in fetch_audit(role.guild, time.time() - 5):
        if e.action == discord.AuditLogAction.role_delete and e.target and e.target.id == role.id:
            actor = e.user
            break
    await handle_action(role.guild, actor, "role", st.cfg.max_role_actions,
                       f"deleted role @{role.name}",
                       JournalEntry("role", "delete", role.id, role_snapshot(role)))

@bot.event
async def on_guild_role_create(role):
    st = get_state(role.guild)
    actor = None
    async for e in fetch_audit(role.guild, time.time() - 5):
        if e.action == discord.AuditLogAction.role_create and e.target and e.target.id == role.id:
            actor = e.user
            break
    await handle_action(role.guild, actor, "role", st.cfg.max_role_actions,
                       f"created role @{role.name}",
                       JournalEntry("role", "create", role.id, role_snapshot(role)))

@bot.event
async def on_guild_role_update(before, after):
    st = get_state(before.guild)
    if st.cfg.guardian_role_id and after.id == st.cfg.guardian_role_id:
        await ensure_guardian(before.guild)
        return
    if before.permissions != after.permissions or before.name != after.name:
        actor = None
        async for e in fetch_audit(before.guild, time.time() - 5):
            if e.action == discord.AuditLogAction.role_update and e.target and e.target.id == after.id:
                actor = e.user
                break
        await handle_action(before.guild, actor, "role", st.cfg.max_role_actions,
                           f"modified role @{after.name}")

@bot.event
async def on_guild_role_position_change(role):
    st = get_state(role.guild)
    actor = None
    async for e in fetch_audit(role.guild, time.time() - 5):
        if e.action == discord.AuditLogAction.role_update and e.target and e.target.id == role.id:
            actor = e.user
            break
    await handle_action(role.guild, actor, "role", st.cfg.max_role_actions,
                       f"moved role @{role.name}")

@bot.event
async def on_guild_webhook_create(webhook):
    st = get_state(webhook.guild)
    actor = None
    async for e in fetch_audit(webhook.guild, time.time() - 5):
        if e.action == discord.AuditLogAction.webhook_create and e.target and e.target.id == webhook.id:
            actor = e.user
            break
    await handle_action(webhook.guild, actor, "webhook", st.cfg.max_webhook_actions,
                       f"created webhook {webhook.name}",
                       JournalEntry("webhook", "create", webhook.id, {}))

@bot.event
async def on_guild_webhook_delete(webhook):
    st = get_state(webhook.guild)
    actor = None
    async for e in fetch_audit(webhook.guild, time.time() - 5):
        if e.action == discord.AuditLogAction.webhook_delete and e.target and e.target.id == webhook.id:
            actor = e.user
            break
    await handle_action(webhook.guild, actor, "webhook", st.cfg.max_webhook_actions,
                       f"deleted webhook {webhook.name}")

@bot.event
async def on_member_ban(guild, user):
    st = get_state(guild)
    actor = None
    async for e in fetch_audit(guild, time.time() - 5):
        if e.action == discord.AuditLogAction.ban and e.target and e.target.id == user.id:
            actor = e.user
            break
    if user.id == guild.me.id:
        await protect_bot(guild, actor.id if actor else None)
        return
    await handle_action(guild, actor, "ban", st.cfg.max_ban_actions,
                       f"banned {user}",
                       JournalEntry("ban", "ban", user.id, {}))

@bot.event
async def on_member_remove(member):
    guild = member.guild
    st = get_state(guild)
    if member.bot:
        return
    actor = None
    async for e in fetch_audit(guild, time.time() - 5):
        if e.action == discord.AuditLogAction.kick and e.target and e.target.id == member.id:
            actor = e.user
            break
    if actor:
        await handle_action(guild, actor, "kick", st.cfg.max_kick_actions,
                           f"kicked {member}")

@bot.event
async def on_member_update(before, after):
    st = get_state(before.guild)
    if is_staff(before, st.cfg):
        return
    if before.timed_out_until != after.timed_out_until:
        actor = None
        async for e in fetch_audit(before.guild, time.time() - 5):
            if e.action == discord.AuditLogAction.member_update and e.target and e.target.id == after.id:
                actor = e.user
                break
        if actor:
            await handle_action(before.guild, actor, "timeout",
                               st.cfg.max_timeout_actions, f"timed out {after}")
    if set(before.roles) != set(after.roles):
        actor = None
        async for e in fetch_audit(before.guild, time.time() - 5):
            if e.action == discord.AuditLogAction.member_role_update and e.target and e.target.id == after.id:
                actor = e.user
                break
        if actor:
            await handle_action(before.guild, actor, "roleassign",
                               st.cfg.max_role_assign,
                               f"changed roles of {after}")

@bot.event
async def on_guild_emojis_update(guild, before, after):
    st = get_state(guild)
    removed = {e.id for e in before} - {e.id for e in after}
    added = {e.id for e in after} - {e.id for e in before}
    actor = None
    async for e in fetch_audit(guild, time.time() - 5):
        if e.action in (discord.AuditLogAction.emoji_create, discord.AuditLogAction.emoji_delete):
            actor = e.user
            break
    if removed or added:
        await handle_action(guild, actor, "emoji", st.cfg.max_emoji_actions,
                           f"emojis: +{len(added)} -{len(removed)}")

@bot.event
async def on_guild_stickers_update(guild, before, after):
    st = get_state(guild)
    removed = {s.id for s in before} - {s.id for s in after}
    added = {s.id for s in after} - {s.id for s in before}
    actor = None
    async for e in fetch_audit(guild, time.time() - 5):
        if e.action in (discord.AuditLogAction.sticker_create, discord.AuditLogAction.sticker_delete):
            actor = e.user
            break
    if removed or added:
        await handle_action(guild, actor, "sticker", st.cfg.max_sticker_actions,
                           f"stickers: +{len(added)} -{len(removed)}")

@bot.event
async def on_guild_invites_update(guild, before, after):
    st = get_state(guild)
    actor = None
    async for e in fetch_audit(guild, time.time() - 5):
        if e.action in (discord.AuditLogAction.invite_create, discord.AuditLogAction.invite_delete):
            actor = e.user
            break
    if actor:
        await handle_action(guild, actor, "invite", st.cfg.max_invite_actions,
                           "invite created/deleted")

@bot.event
async def on_thread_create(thread):
    st = get_state(thread.guild)
    actor = thread.owner_id
    member = thread.guild.get_member(actor) if actor else None
    if member and not is_staff(member, st.cfg):
        await handle_action(thread.guild, member, "thread", st.cfg.max_thread_actions,
                           f"created thread #{thread.name}",
                           JournalEntry("thread", "create", thread.id, {}))

@bot.event
async def on_thread_delete(thread):
    st = get_state(thread.guild)
    actor = None
    async for e in fetch_audit(thread.guild, time.time() - 5):
        if e.action == discord.AuditLogAction.thread_delete and e.target and e.target.id == thread.id:
            actor = e.user
            break
    if actor:
        await handle_action(thread.guild, actor, "thread", st.cfg.max_thread_actions,
                           f"deleted thread #{thread.name}")

@bot.event
async def on_guild_update(before, after):
    st = get_state(before.guild)
    if before.name != after.name or before.icon != after.icon or before.description != after.description:
        actor = None
        async for e in fetch_audit(before.guild, time.time() - 5):
            if e.action == discord.AuditLogAction.guild_update:
                actor = e.user
                break
        member = guild_member(before.guild, actor)
        if actor and not is_staff(member, st.cfg):
            await handle_action(before.guild, actor, "guild", 2,
                               f"changed guild ({before.name} → {after.name})")

def guild_member(guild, user):
    if user is None:
        return None
    return guild.get_member(user.id)

async def fetch_audit(guild: discord.Guild, after: float):
    try:
        async for entry in guild.audit_logs(limit=50, oldest_first=False):
            if entry.created_at.timestamp() < after:
                break
            yield entry
    except (discord.Forbidden, discord.HTTPException):
        pass

# ---------------------------------------------------------- SLASH COMMANDS ---

@bot.tree.command(name="setup", description="Setup ZESTO sa server")
@app_commands.describe(channel="Channel para sa logs (default: current)")
async def setup_cmd(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        if guild is None:
            return await interaction.followup.send("Server lang ito gumagana.", ephemeral=True)
        if not interaction.user.guild_permissions.administrator:
            return await interaction.followup.send("Kailangan ng Administrator.", ephemeral=True)
        cfg = get_state(guild).cfg
        ch = channel or interaction.channel
        cfg.log_channel_id = ch.id
        await ensure_guardian(guild)
        await ensure_vault(guild)
        save_state(guild)
        await interaction.followup.send(f"✅ Setup — logs sa {ch.mention}, GUARDIAN role + vault gumagana na.")
    except Exception as e:
        log.exception("setup failed")
        await interaction.followup.send(f"❌ Setup error: `{e}`")

@bot.tree.command(name="status", description="ZESTO status ng server")
async def status_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        st = get_state(guild)
        cfg = st.cfg
        embed = discord.Embed(title="🛡️ ZESTO v6.3 Status", color=0x3498DB)
        embed.add_field(name="Raid mode", value="ON 🔒" if cfg.raid_mode else "off", inline=True)
        embed.add_field(name="Freeze", value="ON ❄️" if cfg.freeze else "off", inline=True)
        embed.add_field(name="Panic", value="ON 🚨" if cfg.panic else "off", inline=True)
        embed.add_field(name="Auto-punish", value="ON" if cfg.auto_punish else "off", inline=True)
        embed.add_field(name="Auto-snapshot", value="ON" if cfg.auto_snapshot else "off", inline=True)
        embed.add_field(name="Log channel", value=f"<#{cfg.log_channel_id}>" if cfg.log_channel_id else "—", inline=True)
        embed.add_field(name="Guardian role", value=f"<@&{cfg.guardian_role_id}>" if cfg.guardian_role_id else "—", inline=True)
        embed.add_field(name="Whitelist", value=str(len(cfg.whitelist)) + " users", inline=True)
        embed.add_field(name="Suspects", value=(
            "\n".join(f"<@{uid}> — {d['actions']} actions" for uid, d in list(st.suspects.items())[-5:])
            or "wala"), inline=False)
        await interaction.followup.send(embed=embed)
    except Exception as e:
        log.exception("status failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="raid", description="Toggle raid mode")
async def raid_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        cfg = get_state(guild).cfg
        cfg.raid_mode = not cfg.raid_mode
        save_state(guild)
        await interaction.followup.send(f"🔒 Raid mode: {'ON — lockdown' if cfg.raid_mode else 'off'}.")
    except Exception as e:
        log.exception("raid failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="freeze", description="Toggle freeze")
async def freeze_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        cfg = get_state(guild).cfg
        cfg.freeze = not cfg.freeze
        save_state(guild)
        await interaction.followup.send(f"❄️ Freeze: {'ON' if cfg.freeze else 'off'}.")
    except Exception as e:
        log.exception("freeze failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="panic", description="Panic mode")
async def panic_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        st = get_state(guild)
        cfg = st.cfg
        cfg.panic = True
        save_state(guild)
        for uid, d in list(st.suspects.items()):
            member = guild.get_member(uid)
            if member:
                await quarantine(guild, member, cfg)
                undone = await undo_attacker(guild, uid, d["since"], cfg)
                if undone:
                    await log_event(guild, discord.Embed(
                        title="♻️ PANIC UNDO", color=0x2ECC71,
                        description="\n".join(f"- {u}" for u in undone[:25]),
                        timestamp=discord.utils.utcnow()))
        await interaction.followup.send("🚨 Panic done. `/panic_off` para bubuksan.")
    except Exception as e:
        log.exception("panic failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="panic_off", description="Off panic mode")
async def panic_off_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        cfg = get_state(guild).cfg
        cfg.panic = False
        save_state(guild)
        await interaction.followup.send("🚨 Panic mode OFF.")
    except Exception as e:
        log.exception("panic_off failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="autopunish", description="Toggle auto-punish")
async def autopunish_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        cfg = get_state(guild).cfg
        cfg.auto_punish = not cfg.auto_punish
        save_state(guild)
        await interaction.followup.send(f"Auto-punish: {'ON' if cfg.auto_punish else 'off'}.")
    except Exception as e:
        log.exception("autopunish failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="autosnapshot", description="Toggle auto-snapshot")
async def autosnapshot_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        cfg = get_state(guild).cfg
        cfg.auto_snapshot = not cfg.auto_snapshot
        save_state(guild)
        await interaction.followup.send(f"Auto-snapshot: {'ON' if cfg.auto_snapshot else 'off'}.")
    except Exception as e:
        log.exception("autosnapshot failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="backup", description="Backup server")
async def backup_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        data = await make_backup(guild)
        await interaction.followup.send(f"💾 Backup saved: {data['channels']} channels, {data['roles']} roles, {data['emojis']} emojis.")
    except Exception as e:
        log.exception("backup failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="restore", description="Restore server mula sa backup")
async def restore_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        await restore_backup(guild, interaction)
    except Exception as e:
        log.exception("restore failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="undoall", description="Undo lahat ng suspects")
async def undoall_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        st = get_state(guild)
        cfg = st.cfg
        total = []
        for uid, d in list(st.suspects.items()):
            total += await undo_attacker(guild, uid, 0, cfg)
        await interaction.followup.send("♻️ Undoall:\n" + ("\n".join(f"- {u}" for u in total[:25]) or "wala nang mababalik.") if total else "Walang na-undo.")
    except Exception as e:
        log.exception("undoall failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="suspects", description="Listahan ng suspects")
async def suspects_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        st = get_state(interaction.guild)
        lines = [f"<@{uid}> — {d['actions']} actions" for uid, d in st.suspects.items()]
        await interaction.followup.send("Suspects:\n" + ("\n".join(lines) or "wala") if lines else "Walang suspects.")
    except Exception as e:
        log.exception("suspects failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="vault", description="Ipakita ang ZESTO VAULT")
async def vault_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        cat = await ensure_vault(interaction.guild)
        await interaction.followup.send(f"🗄️ Vault: {cat.mention if cat else 'hindi nagawa'}")
    except Exception as e:
        log.exception("vault failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="logs", description="Ipakita ang huling logs")
@app_commands.describe(ltype="Type ng logs (optional)", n="Bilang ng logs")
async def logs_cmd(interaction: discord.Interaction,
                   ltype: Optional[str] = None, n: Optional[int] = 15):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        recs = LOGS.read(guild, ltype, n or 15)
        if not recs:
            return await interaction.followup.send("Walang logs.")
        lines = [f"`{time.strftime('%m-%d %H:%M:%S', time.localtime(r['t']))}` **{LOG_TYPES.get(r['type'], r['type'])}** — {r['title']}: {(r['desc'] or '')[:120]}" for r in recs[-15:]]
        await interaction.followup.send("**📜 Logs:**\n" + "\n".join(lines))
    except Exception as e:
        log.exception("logs failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="nukeattempts", description="Nuke attempt logs")
async def nukeattempts_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        recs = LOGS.read(guild, "nukeattempt", 20)
        if not recs:
            return await interaction.followup.send("Walang nuke attempt logs.")
        lines = [f"`{time.strftime('%m-%d %H:%M:%S', time.localtime(r['t']))}` — {r['title']}: {(r['desc'] or '')[:120]}" for r in recs[-15:]]
        await interaction.followup.send("**💥 Nuke attempts:**\n" + "\n".join(lines))
    except Exception as e:
        log.exception("nukeattempts failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="logtypes", description="Lahat ng uri ng logs")
async def logtypes_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        await interaction.followup.send("**Log types:** " + ", ".join(f"`{k}`" for k in LOG_TYPES))
    except Exception as e:
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="help", description="ZESTO help")
async def help_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        await interaction.followup.send(
            "**ZESTO v6.3 Commands**\n"
            "`/setup` `/status` `/raid` `/freeze` `/panic` `/panic_off`\n"
            "`/autopunish` `/autosnapshot` `/backup` `/restore`\n"
            "`/undoall` `/suspects` `/vault` `/logs` `/nukeattempts`\n"
            "`/logtypes` `/quarantine` `/unquarantine` `/whitelist`\n"
            "`/trust` `/undo` `/purge` `/clone` `/ping` `/check` `/help`"
        )
    except Exception as e:
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="quarantine", description="Quarantine a user")
@app_commands.describe(user="User to quarantine")
async def quarantine_cmd(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer()
    try:
        cfg = get_state(interaction.guild).cfg
        ok = await quarantine(interaction.guild, user, cfg)
        await interaction.followup.send("🔒 Quarantined." if ok else "Hindi kayang tanggalin roles.")
    except Exception as e:
        log.exception("quarantine failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="unquarantine", description="Unquarantine a user")
@app_commands.describe(user="User to unquarantine")
async def unquarantine_cmd(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer()
    try:
        st = get_state(interaction.guild)
        st.suspects.pop(user.id, None)
        await interaction.followup.send(f"Removed {user.mention} sa suspects list.")
    except Exception as e:
        log.exception("unquarantine failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="whitelist", description="Add/remove user sa whitelist")
@app_commands.describe(user="User to whitelist/unwhitelist")
async def whitelist_cmd(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        cfg = get_state(guild).cfg
        if user.id in cfg.whitelist:
            cfg.whitelist.remove(user.id)
            await interaction.followup.send(f"Removed {user.mention} sa whitelist.")
        else:
            cfg.whitelist.append(user.id)
            await interaction.followup.send(f"Added {user.mention} sa whitelist.")
        save_state(guild)
    except Exception as e:
        log.exception("whitelist failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="trust", description="Set trusted/admin role")
@app_commands.describe(role="Role na trusted")
async def trust_cmd(interaction: discord.Interaction, role: discord.Role):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        cfg = get_state(guild).cfg
        cfg.admin_role_id = role.id
        save_state(guild)
        await interaction.followup.send(f"Trusted role: {role.mention}.")
    except Exception as e:
        log.exception("trust failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="undo", description="Undo actions of a user")
@app_commands.describe(user="User to undo")
async def undo_cmd(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer()
    try:
        guild = interaction.guild
        cfg = get_state(guild).cfg
        undone = await undo_attacker(guild, user.id, 0, cfg)
        await interaction.followup.send("♻️ Undo:\n" + ("\n".join(f"- {u}" for u in undone[:25]) or "wala nang mababalik.") if undone else "Walang na-undo.")
    except Exception as e:
        log.exception("undo failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="purge", description="Purge messages ng user")
@app_commands.describe(user="User", n="Bilang ng messages")
async def purge_cmd(interaction: discord.Interaction,
                    user: discord.Member, n: Optional[int] = 50):
    await interaction.response.defer()
    try:
        channel = interaction.channel
        deleted = 0
        async for m in channel.history(limit=n or 50):
            if m.author.id == user.id:
                try:
                    await m.delete()
                    deleted += 1
                except discord.HTTPException:
                    pass
        await interaction.followup.send(f"🧹 Tinanggal ang {deleted} messages ni {user.mention}.")
    except Exception as e:
        log.exception("purge failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="clone", description="Clone a channel")
@app_commands.describe(channel="Channel to clone")
async def clone_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    await interaction.response.defer()
    try:
        await channel.clone(reason="ZESTO clone")
        await interaction.followup.send(f"📋 Ginaya ang {channel.mention}.")
    except Exception as e:
        log.exception("clone failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="ping", description="Latency ng bot")
async def ping_cmd(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        await interaction.followup.send(f"🏓 Pong! `{round(bot.latency * 1000)}ms`")
    except Exception as e:
        await interaction.followup.send(f"❌ Error: `{e}`")

@bot.tree.command(name="check", description="Check user info")
@app_commands.describe(user="User to check")
async def check_cmd(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer()
    try:
        st = get_state(interaction.guild)
        roles = [r.mention for r in user.roles if not r.is_default()]
        embed = discord.Embed(title=f"🔍 Check: {user}", color=0x3498DB)
        embed.add_field(name="ID", value=str(user.id), inline=True)
        embed.add_field(name="Staff?", value="Yes" if is_staff(user, st.cfg) else "No", inline=True)
        embed.add_field(name="Quarantined?", value="Yes" if user.id in st.suspects else "No", inline=True)
        embed.add_field(name="Roles", value=", ".join(roles) or "wala", inline=False)
        await interaction.followup.send(embed=embed)
    except Exception as e:
        log.exception("check failed")
        await interaction.followup.send(f"❌ Error: `{e}`")

# ---------------------------------------------------------- backup/restore ---

async def make_backup(guild: discord.Guild) -> dict:
    data = {
        "channels": [
            {"name": c.name, "type": str(c.type), "position": c.position,
             "category": c.category.id if c.category else None,
             "topic": getattr(c, "topic", None),
             "nsfw": getattr(c, "nsfw", False),
             "slowmode": getattr(c, "slowmode_delay", 0),
             "overwrites": {str(k.id): (str(k.type), v.deny.value, v.allow.value)
                           for k, v in c.permission_overwrites.items()}}
            for c in guild.channels if isinstance(c, (discord.TextChannel, discord.VoiceChannel))],
        "roles": [
            {"name": r.name, "color": str(r.color), "hoist": r.hoist,
             "permissions": r.permissions.value, "position": r.position,
             "mentionable": r.mentionable}
            for r in guild.roles if not r.is_default() and r.id != get_state(guild).cfg.guardian_role_id],
        "emojis": [{"name": e.name, "url": str(e.url)} for e in guild.emojis],
        "stickers": [{"name": s.name, "url": str(s.url)} for s in guild.stickers],
    }
    json.dump(data, open(f"backup_{guild.id}.json", "w"), indent=2)
    return {"channels": len(data["channels"]), "roles": len(data["roles"]), "emojis": len(data["emojis"])}

async def restore_backup(guild: discord.Guild, interaction: discord.Interaction):
    path = f"backup_{guild.id}.json"
    if not os.path.exists(path):
        return await interaction.followup.send("Walang backup file.")
    data = json.load(open(path))
    restored = {"channels": 0, "roles": 0, "emojis": 0, "skipped": 0}

    existing_roles = {r.name.lower() for r in guild.roles}
    for r in data.get("roles", []):
        if r["name"].lower() in existing_roles:
            restored["skipped"] += 1
            continue
        try:
            color = discord.Colour.default()
            if r.get("color") and r["color"] != "#000000":
                try:
                    color = discord.Colour(int(r["color"], 16))
                except Exception:
                    pass
            await guild.create_role(
                name=r["name"], colour=color, hoist=r["hoist"],
                permissions=discord.Permissions(r["permissions"]),
                mentionable=r["mentionable"], reason="ZESTO restore")
            restored["roles"] += 1
        except discord.HTTPException:
            pass

    existing_channels = {c.name.lower() for c in guild.channels}
    for c in data.get("channels", []):
        if c["name"].lower() in existing_channels:
            restored["skipped"] += 1
            continue
        try:
            cat = guild.get_channel(c["category"]) if c.get("category") else None
            if c.get("type") and "voice" in c["type"].lower():
                await guild.create_voice_channel(c["name"], category=cat, reason="ZESTO restore")
            else:
                await guild.create_text_channel(
                    c["name"], category=cat, topic=c.get("topic"),
                    nsfw=c.get("nsfw", False), slowmode_delay=c.get("slowmode", 0),
                    reason="ZESTO restore")
            restored["channels"] += 1
        except discord.HTTPException:
            pass

    existing_emojis = {e.name.lower() for e in guild.emojis}
    for e in data.get("emojis", []):
        if e["name"].lower() in existing_emojis:
            restored["skipped"] += 1
            continue
        try:
            img = await asyncio.to_thread(lambda u=e["url"]: urllib.request.urlopen(u).read())
            await guild.create_custom_emoji(name=e["name"], image=img)
            restored["emojis"] += 1
        except Exception:
            pass

    await log_event(guild, discord.Embed(
        title="🏗️ FULL SERVER RESTORE", color=0x2ECC71,
        description=(f"Ibalik ang server: {restored['channels']} channels, "
                     f"{restored['roles']} roles, {restored['emojis']} emojis, "
                     f"{restored['skipped']} skipped."),
        timestamp=discord.utils.utcnow()))
    await interaction.followup.send(f"✅ Restored: {restored}")

# ----------------------------------------------------------------- main ---

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if not TOKEN:
        log.error("DISCORD_TOKEN is not set!")
    else:
        bot.run(TOKEN)
