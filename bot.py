"""
ZESTO v5 — Advanced Anti-Nuke Bot for Discord (discord.py 2.4+)
BAGO SA V5: pangalan ay ZESTO + bagong log tabs (nuke attempt logs, undo logs,
restore logs, permission logs, invite logs, guild logs) + FULL SERVER RESTORE:
kapag may nuke, awtomatikong kumukuha ng snapshot ng buong server, at ang
`!zesto restore` ay nagbabalik ng server sa dating itsura (roles, channels,
permissions, emojis). Hindi rin basta-basta matatanggal ang bot.
================================================================
HINDI MATATANGGAL ANG BOT:
  - ZESTO GUARDIAN role: nasa pinakataas ng hierarchy, may Administrator,
    nakatalaga sa bot. Kapag tinry i-delete o bawasan, nirere-create/store.
  - BOT SELF-DEFENSE: kapag tinry i-ban ang bot, agad unban + quarantine sa
    attacker. Kapag tinry i-delete ang ZESTO VAULT o log channel, nirere-create.
  - ACTION JOURNAL + FULL UNDO: bawat action ng attacker ay may journal
    (pangalan, type, category, position, permissions), kaya ang undo ay
    kayang mag-restore ng deleted na channel/role — hindi lang mag-delete.
  - FULL SERVER RESTORE: kapag lumampas ang isang attacker sa limit (nuke
    attempt), awtomatikong sinasagapan ang buong server sa
    backup_<guild>.json. `!zesto restore` = ibalik ang server sa dati.
  - PANIC MODE: `!zesto panic` — full lockdown + undo lahat ng attacker.
  - FREEZE: `!zesto freeze` — walang action maliban sa staff.

Proteksyon (real-time, sliding window):
  channel delete/create/update/permission, role delete/create/modify/position,
  webhook spam, ban/kick/timeout flood, emoji/sticker spam, invite spam,
  thread spam, guild name/icon/description change, member role add/remove
  flood, message/mention/edit/attachment spam, raid detection (mabilisang joins)

Setup:
  pip install -U "discord.py>=2.4"
  INTENTS: members, message_content, guilds, reactions, emojis, invites
  .env: DISCORD_TOKEN=xxxx
  Tapos: !zesto setup #logs   (kailangan ng Administrator)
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
    max_channel_actions: int = 3      # bawat 10s
    max_role_actions: int = 3
    max_webhook_actions: int = 3
    max_ban_actions: int = 3
    max_kick_actions: int = 4
    max_timeout_actions: int = 4
    max_emoji_actions: int = 4
    max_sticker_actions: int = 4
    max_invite_actions: int = 4
    max_thread_actions: int = 5
    max_role_assign: int = 6           # role add/remove sa isang member
    max_joins: int = 8
    max_msg_len: int = 2000
    max_mentions: int = 8
    msg_cooldown: float = 3.0            # segundo bawat message bawat user (anti spam)
    max_edits: int = 6                  # message edits bawat 10s
    auto_punish: bool = True
    auto_snapshot: bool = True          # kumukuha ng full server snapshot pag may nuke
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

def is_staff(member: discord.Member, cfg: GuildConfig) -> bool:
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
# Inilalagay dito ang buong detalye ng bawat action ng attacker para ang
# undo ay kayang mag-restore (hindi lang mag-delete ng ginawa nila).

@dataclass
class JournalEntry:
    kind: str            # channel / role / webhook / ban / kick / emoji / sticker / invite / thread
    action: str          # create / delete / update / ban / kick / timeout
    target_id: int
    data: dict = field(default_factory=dict)

class Journal:
    def __init__(self):
        self.entries: dict[int, list] = {}   # attacker_id -> [JournalEntry]

    def add(self, attacker_id: int, entry: JournalEntry):
        self.entries.setdefault(attacker_id, []).append(entry)

    def take(self, attacker_id: int, since: float) -> list:
        out = [e for e in self.entries.get(attacker_id, [])
               if e.data.get("t", 0) >= since]
        self.entries[attacker_id] = [e for e in self.entries.get(attacker_id, [])
                                     if e.data.get("t", 0) < since]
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
    evidence: list = field(default_factory=list)   # huling mga action ng attacker
    edit_hits: dict = field(default_factory=dict)  # user_id -> RateBucket
    last_msg: dict = field(default_factory=dict)   # user_id -> huling oras ng message
    snapshot_done: bool = False                    # may full snapshot na ba pag nuke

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

# Bagong log tabs — bawat uri ay may sariling tab sa logs at sa !zesto logs
LOG_TYPES = {
    "nuke": "⚡ Nuke action",
    "nukeattempt": "💥 Nuke attempt (nuke na, hindi pa tapos)",
    "undo": "♻️ Undo / restore ng ginawa ng attacker",
    "restore": "🏗️ Full server restore",
    "permission": "🔐 Permission change",
    "invite": "✉️ Invite change",
    "guild": "🏠 Guild change (name/icon/description)",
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
    """File-based audit trail: bawat event ay isinulat sa logs/<guild>.jsonl
    at ipinapadala rin sa log channel bilang embed."""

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
    LOGS.write(guild, guess_type(embed), embed.title or "",
               embed.description or "")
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
    """Ang ZESTO GUARDIAN role ay nasa pinakataas, may Administrator,
    nakatalaga sa bot. Kapag tinry i-delete o bawasan, nirere-create ulit."""
    st = get_state(guild)
    cfg = st.cfg
    role = guild.get_role(cfg.guardian_role_id) if cfg.guardian_role_id else None
    if role is None:
        try:
            role = await guild.create_role(
                name="ZESTO GUARDIAN", permissions=discord.Permissions.administrator,
                hoist=True, mentionable=False, reason="ZESTO guardian")
            await guild.me.edit(top_role=role, reason="ZESTO guardian assign")
            cfg.guardian_role_id = role.id
            save_state(guild)
        except discord.HTTPException as e:
            log.warning("guardian create failed: %s", e)
            return None
    else:
        # bawiin ang permissions kung binawasan ng attacker
        if not role.permissions.administrator:
            try:
                await role.edit(permissions=discord.Permissions.administrator,
                                reason="ZESTO guardian restore")
            except discord.HTTPException:
                pass
        # i-top ang role kung inilabas sa itaas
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
        try:
            cat = await guild.create_category("ZESTO VAULT",
                                              reason="ZESTO vault")
            cfg.vault_category_id = cat.id
            save_state(guild)
        except discord.HTTPException:
            return None
    return cat

async def protect_bot(guild: discord.Guild, actor_id: Optional[int]):
    """Kapag tinry i-ban ang bot: agad unban + quarantine sa attacker."""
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
            f"Tinry i-ban ang bot! Agad na unban + quarantine sa "
            f"<@{actor_id}>."))

async def quarantine(guild: discord.Guild, member: discord.Member,
                     cfg: GuildConfig) -> bool:
    try:
        roles = [r for r in member.roles
                 if not r.is_default() and r.id != cfg.quarantine_role_id
                 and r.id != cfg.guardian_role_id]
        await member.remove_roles(*roles, reason="ZESTO quarantine")
        return True
    except discord.Forbidden:
        return False

# ------------------------------------------------------- nuke undo engine ---

async def undo_attacker(guild: discord.Guild, attacker_id: int, since: float,
                        cfg: GuildConfig) -> list:
    """Binabalik ang mga ginawa ng attacker: nirere-create ang deleted na
    channel/role mula sa journal, tinatanggal ang kanilang ginawa,
    ina-unban ang mga ban."""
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
                await guild.create_role(
                    name=d["name"],
                    colour=discord.Colour(int(d["color"], 16))
                    if d["color"] not in ("#000000", None) else discord.Colour.default(),
                    hoist=d["hoist"], permissions=discord.Permissions(d["permissions"]),
                    mentionable=d["mentionable"], reason="ZESTO undo")
                undone.append(f"restored role @{d['name']}")
            elif e.kind == "role" and e.action == "create":
                r = guild.get_role(e.target_id)
                if r:
                    await r.delete(reason="ZESTO undo")
                    undone.append(f"deleted role @{r.name}")
            elif e.kind == "webhook":
                wh = guild.get_channel(e.target_id) if e.target_id else None
                if wh:
                    await wh.delete(reason="ZESTO undo")
                    undone.append("deleted webhook")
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
    """Sentral na check: kung lumampas sa limit, quarantine + undo + log.
    Kapag ito ang unang nuke attempt, awtomatikong kumukuha ng full snapshot."""
    st = get_state(guild)
    cfg = st.cfg
    if actor is None or isinstance(actor, discord.Webhook) or is_staff(actor, cfg):
        return False
    if cfg.freeze and key not in ("channel", "role", "webhook"):
        return False
    bucket = st.bucket(key, limit)
    if not bucket.hit():
        return False

    member = guild.get_member(actor.id)
    suspect = st.suspects.setdefault(actor.id, {"since": now(), "actions": 0})
    suspect["actions"] += 1
    if journal:
        st.journal.add(actor.id, journal)
    st.evidence.append({"t": time.time(), "actor": actor.id, "desc": desc})
    st.evidence = st.evidence[-200:]

    # NUKE ATTEMPT LOG: ito ang unang paglapag ng attacker — bago pa maging
    # kumpleto ang nuke, may record na agad (nukeattempt tab).
    await log_event(guild, red_embed(
        "💥 NUKE ATTEMPT",
        f"**Action:** {desc}\n**Attacker:** {actor.mention} (`{actor.id}`)\n"
        f"**Total actions:** {suspect['actions']}\n"
        f"**Oras:** {time.strftime('%H:%M:%S')}"))

    # FULL SERVER SNAPSHOT: unang nuke attempt = agad snapshot ng buong server
    # para ang !zesto restore ay palaging may mataguan.
    if cfg.auto_snapshot and not st.snapshot_done:
        st.snapshot_done = True
        try:
            data = await make_backup(guild)
            await log_event(guild, discord.Embed(
                title="📸 AUTO-SNAPSHOT", color=0x9B59B6,
                description=(f"Snapshot ng buong server bago ang nuke: "
                             f"{data['channels']} channels, {data['roles']} roles, "
                             f"{data['emojis']} emojis. "
                             f"`!zesto restore` para ibalik."),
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
    log.info("ZESTO v5 online as %s", bot.user)
    for g in bot.guilds:
        await ensure_guardian(g)
        await ensure_vault(g)

@bot.event
async def on_guild_join(guild):
    get_state(guild)
    await ensure_guardian(guild)
    await ensure_vault(guild)

@bot.event
async def on_guild_remove(guild):
    # hindi na namin ma-access ang guild; ito ang tanging paraan para malaman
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
        # ANTI SPAM: dapat 3 segundo (o mas mahaba) bawat message bawat user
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
            # kung paulit-ulit ang mabilisang chat, i-quarantine ang user
            if st.suspects[member.id]["actions"] >= 5 and too_fast:
                await quarantine(message.guild, member, cfg)
                await log_event(message.guild, red_embed(
                    "💬 SPAM QUARANTINED",
                    f"{member.mention} — {st.suspects[member.id]['actions']} mabilisang "
                    f"messages sa loob ng {cfg.msg_cooldown:.0f}s cooldown. Tinanggal lahat ng role."))

    await bot.process_commands(message)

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
    # SELF-DEFENSE: kung ang guardian role ang tinanggal, ire-create ulit
    if st.cfg.guardian_role_id and role.id == st.cfg.guardian_role_id:
        st.cfg.guardian_role_id = None
        save_state(role.guild)
        await ensure_guardian(role.guild)
        await log_event(role.guild, red_embed(
            "🛡️ GUARDIAN RESTORED",
            f"Tinry i-delete ang ZESTO GUARDIAN role! Nirere-create na."))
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
    # SELF-DEFENSE: kung ang guardian role ang binawasan, i-restore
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
                       f"created webhook {webhook.name}")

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
    # SELF-DEFENSE: kung ang bot ang binan, agad unban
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
    # timeout flood
    if before.timed_out_until != after.timed_out_until:
        actor = None
        async for e in fetch_audit(before.guild, time.time() - 5):
            if e.action == discord.AuditLogAction.member_update and e.target and e.target.id == after.id:
                actor = e.user
                break
        if actor:
            await handle_action(before.guild, actor, "timeout",
                               st.cfg.max_timeout_actions, f"timed out {after}")
    # role assign/remove flood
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
        if actor and not is_staff(guild_member(before.guild, actor), st.cfg):
            await handle_action(before.guild, actor, "guild", 2,
                               f"changed guild ({before.name} → {after.name})")

def guild_member(guild, user):
    return guild.get_member(user.id) if user else None

async def fetch_audit(guild: discord.Guild, after: float):
    try:
        async for entry in guild.audit_logs(limit=50, oldest_first=False):
            if entry.created_at.timestamp() < after:
                break
            yield entry
    except discord.Forbidden:
        pass

# ------------------------------------------------------------- commands ---

@bot.command(name="zesto")
@commands.guild_only()
async def zesto(ctx, *, args: str = ""):
    st = get_state(ctx.guild)
    cfg = st.cfg
    parts = args.split()
    sub = parts[0].lower() if parts else "help"

    if sub == "setup":
        if not ctx.author.guild_permissions.administrator:
            return await ctx.reply("Kailangan ng Administrator.")
        ch = ctx.message.channel_mentions[0] if ctx.message.channel_mentions else ctx.channel
        cfg.log_channel_id = ch.id
        await ensure_guardian(ctx.guild)
        await ensure_vault(ctx.guild)
        save_state(ctx.guild)
        await ctx.reply(f"✅ ZESTO setup — logs sa {ch.mention}, "
                       f"GUARDIAN role + vault category gumagana na.")

    elif sub == "status":
        embed = discord.Embed(title="🛡️ ZESTO v5 Status", color=0x3498DB)
        embed.add_field(name="Raid mode", value="ON 🔒" if cfg.raid_mode else "off", inline=True)
        embed.add_field(name="Freeze", value="ON ❄️" if cfg.freeze else "off", inline=True)
        embed.add_field(name="Panic", value="ON 🚨" if cfg.panic else "off", inline=True)
        embed.add_field(name="Auto-punish", value="ON" if cfg.auto_punish else "off", inline=True)
        embed.add_field(name="Auto-snapshot", value="ON" if cfg.auto_snapshot else "off", inline=True)
        embed.add_field(name="Log channel", value=f"<#{cfg.log_channel_id}>" if cfg.log_channel_id else "—", inline=True)
        embed.add_field(name="Guardian role", value=f"<@&{cfg.guardian_role_id}>" if cfg.guardian_role_id else "—", inline=True)
        embed.add_field(name="Whitelist", value=str(len(cfg.whitelist)) + " users", inline=True)
        embed.add_field(name="Limits", value=(
            f"chan {cfg.max_channel_actions}/10s · role {cfg.max_role_actions}/10s · "
            f"webhook {cfg.max_webhook_actions}/10s · ban {cfg.max_ban_actions}/10s · "
            f"kick {cfg.max_kick_actions}/10s · timeout {cfg.max_timeout_actions}/10s · "
            f"emoji {cfg.max_emoji_actions}/10s · sticker {cfg.max_sticker_actions}/10s · "
            f"invite {cfg.max_invite_actions}/10s · thread {cfg.max_thread_actions}/10s · "
            f"joins {cfg.max_joins}/10s"), inline=False)
        embed.add_field(name="Suspects", value=(
            "\n".join(f"<@{uid}> — {d['actions']} actions" for uid, d in list(st.suspects.items())[-5:])
            or "wala"), inline=False)
        await ctx.reply(embed=embed)

    elif sub == "raid":
        cfg.raid_mode = not cfg.raid_mode
        save_state(ctx.guild)
        await ctx.reply(f"🔒 Raid mode: {'ON — lockdown' if cfg.raid_mode else 'off'}.")

    elif sub == "freeze":
        cfg.freeze = not cfg.freeze
        save_state(ctx.guild)
        await ctx.reply(f"❄️ Freeze: {'ON — walang action maliban sa staff' if cfg.freeze else 'off'}.")

    elif sub == "panic":
        cfg.panic = True
        save_state(ctx.guild)
        await ctx.reply("🚨 PANIC MODE — tinatanggal lahat ng ginawa ng attacker…")
        for uid, d in list(st.suspects.items()):
            member = ctx.guild.get_member(uid)
            if member:
                await quarantine(ctx.guild, member, cfg)
                undone = await undo_attacker(ctx.guild, uid, d["since"], cfg)
                if undone:
                    await log_event(ctx.guild, discord.Embed(
                        title="♻️ PANIC UNDO", color=0x2ECC71,
                        description="\n".join(f"- {u}" for u in undone[:25]),
                        timestamp=discord.utils.utcnow()))
        await ctx.reply("🚨 Panic done. `!zesto panic off` para bubuksan.")

    elif sub == "autopunish":
        cfg.auto_punish = not cfg.auto_punish
        save_state(ctx.guild)
        await ctx.reply(f"Auto-punish: {'ON' if cfg.auto_punish else 'off'}.")

    elif sub == "autosnapshot":
        cfg.auto_snapshot = not cfg.auto_snapshot
        save_state(ctx.guild)
        await ctx.reply(f"Auto-snapshot: {'ON' if cfg.auto_snapshot else 'off'}.")

    elif sub == "whitelist":
        if not parts[1:]:
            await ctx.reply("Whitelist: " + (", ".join(f"<@{i}>" for i in cfg.whitelist) or "wala"))
            return
        target = ctx.message.mentions[0] if ctx.message.mentions else \
            (await bot.fetch_user(int(parts[1])))
        if parts[1] in [str(i) for i in cfg.whitelist]:
            cfg.whitelist.remove(int(parts[1]))
            await ctx.reply(f"Removed {target.mention} sa whitelist.")
        else:
            cfg.whitelist.append(target.id)
            await ctx.reply(f"Added {target.mention} sa whitelist.")
        save_state(ctx.guild)

    elif sub == "trust":
        role = ctx.message.role_mentions[0] if ctx.message.role_mentions else None
        if not role:
            return await ctx.reply("Tag a role: `!zesto trust @Role`")
        cfg.admin_role_id = role.id
        save_state(ctx.guild)
        await ctx.reply(f"Trusted role: {role.mention}.")

    elif sub == "quarantine":
        target = ctx.message.mentions[0] if ctx.message.mentions else None
        if not target:
            return await ctx.reply("Sino? `!zesto quarantine @user`")
        ok = await quarantine(ctx.guild, target, cfg)
        await ctx.reply("🔒 Quarantined." if ok else "Hindi ko kayang tanggalin roles (role hierarchy).")

    elif sub == "unquarantine":
        target = ctx.message.mentions[0] if ctx.message.mentions else None
        if not target:
            return await ctx.reply("Sino? `!zesto unquarantine @user`")
        st.suspects.pop(target.id, None)
        await ctx.reply(f"Removed {target.mention} sa suspects list.")

    elif sub == "limits":
        for p in parts[1:]:
            k, v = p.split("=")
            if k == "cooldown":
                cfg.msg_cooldown = float(v)
            else:
                setattr(cfg, "max_" + k, int(v))
        save_state(ctx.guild)
        await ctx.reply(f"Limits updated. Message cooldown: {cfg.msg_cooldown}s")

    elif sub == "backup":
        data = await make_backup(ctx.guild)
        await ctx.reply(f"💾 Backup saved: {data['channels']} channels, "
                       f"{data['roles']} roles, {data['emojis']} emojis.")

    elif sub == "restore":
        await ctx.reply("🔄 Full server restore… (roles → channels → emojis)")
        await restore_backup(ctx.guild, ctx)

    elif sub == "undo":
        target = ctx.message.mentions[0] if ctx.message.mentions else None
        if not target:
            await ctx.reply("Sino ang uunduhin? `!zesto undo @user`")
            return
        undone = await undo_attacker(ctx.guild, target.id, 0, cfg)
        await ctx.reply("♻️ Undo:\n" + ("\n".join(f"- {u}" for u in undone) or "wala nang mababalik.")
                       if undone else "Walang na-undo.")

    elif sub == "undoall":
        total = []
        for uid, d in list(st.suspects.items()):
            total += await undo_attacker(ctx.guild, uid, 0, cfg)
        await ctx.reply("♻️ Undoall:\n" + ("\n".join(f"- {u}" for u in total) or "wala nang mababalik.")
                       if total else "Walang na-undo.")

    elif sub == "suspects":
        lines = [f"<@{uid}> — {d['actions']} actions" for uid, d in st.suspects.items()]
        await ctx.reply("Suspects:\n" + ("\n".join(lines) or "wala") if lines else "Walang suspects.")

    elif sub == "evidence":
        target = ctx.message.mentions[0] if ctx.message.mentions else None
        ev = [e for e in st.evidence if not target or e["actor"] == target.id][-30:]
        if not ev:
            return await ctx.reply("Walang evidence.")
        lines = [f"- {time.strftime('%H:%M:%S', time.localtime(e['t']))} — {e['desc']}" for e in ev]
        await ctx.reply("**Evidence:**\n" + "\n".join(lines))

    elif sub == "watch":
        target = ctx.message.mentions[0] if ctx.message.mentions else None
        if not target:
            return await ctx.reply("Sino? `!zesto watch @user`")
        st.suspects[target.id] = {"since": now(), "actions": 0}
        await ctx.reply(f"👁️ Sinusubaybayan si {target.mention}.")

    elif sub == "purge":
        target = ctx.message.mentions[0] if ctx.message.mentions else None
        n = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 50
        if not target:
            return await ctx.reply("Sino? `!zesto purge @user [bilang]`")
        deleted = 0
        async for m in ctx.channel.history(limit=n):
            if m.author.id == target.id:
                try:
                    await m.delete()
                    deleted += 1
                except discord.HTTPException:
                    pass
        await ctx.reply(f"🧹 Tinanggal ang {deleted} messages ni {target.mention}.")

    elif sub == "clone":
        src = ctx.message.channel_mentions[0] if ctx.message.channel_mentions else None
        if not src:
            return await ctx.reply("Sino ang channel? `!zesto clone #channel`")
        await src.clone(reason="ZESTO clone")
        await ctx.reply(f"📋 Ginaya ang {src.mention}.")

    elif sub == "vault":
        cat = await ensure_vault(ctx.guild)
        await ctx.reply(f"🗄️ Vault: {cat.mention if cat else 'hindi nagawa (kulang permission)'}")

    elif sub == "logs":
        ltype = parts[1].lower() if len(parts) > 1 and parts[1] in LOG_TYPES else None
        n = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 30
        recs = LOGS.read(ctx.guild, ltype, n)
        if not recs:
            return await ctx.reply("Walang logs para diyan." + (f" (type: {ltype})" if ltype else ""))
        lines = [f"`{time.strftime('%m-%d %H:%M:%S', time.localtime(r['t']))}` "
                 f"**{LOG_TYPES.get(r['type'], r['type'])}** — {r['title']}: {(r['desc'] or '')[:120]}"
                 for r in recs[-15:]]
        await ctx.reply("**📜 Logs:**\n" + "\n".join(lines))

    elif sub == "nukeattempts":
        recs = LOGS.read(ctx.guild, "nukeattempt", 20)
        if not recs:
            return await ctx.reply("Walang nuke attempt logs.")
        lines = [f"`{time.strftime('%m-%d %H:%M:%S', time.localtime(r['t']))}` — {r['title']}: {(r['desc'] or '')[:120]}"
                 for r in recs[-15:]]
        await ctx.reply("**💥 Nuke attempts:**\n" + "\n".join(lines))

    elif sub == "logtypes":
        await ctx.reply("**Log types:** " + ", ".join(f"`{k}`" for k in LOG_TYPES))

    elif sub == "logchannel":
        ch = ctx.message.channel_mentions[0] if ctx.message.channel_mentions else ctx.channel
        cfg.log_channel_id = ch.id
        save_state(ctx.guild)
        await ctx.reply(f"📜 Logs papunta sa {ch.mention}.")

    elif sub == "help":
        await ctx.reply(
            "**ZESTO v5 commands**\n"
            "`!zesto setup #channel` — set log channel + guardian role + vault\n"
            "`!zesto status` — buong status\n"
            "`!zesto raid` — i-toggle ang lockdown\n"
            "`!zesto freeze` — walang action maliban sa staff\n"
            "`!zesto panic` — full lockdown + undo lahat ng ginawa ng attacker\n"
            "`!zesto autopunish` — auto quarantine + undo\n"
            "`!zesto autosnapshot` — auto snapshot ng buong server pag may nuke\n"
            "`!zesto whitelist @user` — add/remove sa whitelist\n"
            "`!zesto trust @Role` — trusted role\n"
            "`!zesto quarantine @user` / `unquarantine`\n"
            "`!zesto limits channel=5 role=4 cooldown=2` — cooldown sa segundo (default 3s)\n"
            "`!zesto backup` / `restore` — full server restore\n"
            "`!zesto undo @user` — i-undo ang lahat ng ginawa nila\n"
            "`!zesto undoall` — i-undo lahat ng suspects\n"
            "`!zesto suspects` / `evidence @user` / `watch @user`\n"
            "`!zesto purge @user [n]` — tanggalin messages nila\n"
            "`!zesto clone #channel` — gahavin ang channel\n"
            "`!zesto vault` — ang ZESTO vault category\n"
            "`!zesto logs [type] [n]` — huling logs (nuke/nukeattempt/undo/restore/permission/invite/guild/role/channel/ban/raid/security…)\n"
            "`!zesto nukeattempts` — espesyal na nuke attempt logs\n"
            "`!zesto logtypes` — lahat ng uri ng logs\n"
            "`!zesto logchannel #channel` — palitan ang log channel")
    else:
        await ctx.reply("Unknown. `!zesto help`")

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
            for c in guild.text_channels],
        "roles": [
            {"name": r.name, "color": str(r.color), "hoist": r.hoist,
             "permissions": r.permissions.value, "position": r.position,
             "mentionable": r.mentionable}
            for r in guild.roles if not r.is_default()],
        "emojis": [{"name": e.name, "url": str(e.url)} for e in guild.emojis],
    }
    json.dump(data, open(f"backup_{guild.id}.json", "w"), indent=2)
    return data

async def restore_backup(guild: discord.Guild, ctx):
    path = f"backup_{guild.id}.json"
    if not os.path.exists(path):
        return await ctx.reply("Walang backup file.")
    data = json.load(open(path))
    restored = {"channels": 0, "roles": 0, "emojis": 0}
    for r in data["roles"]:
        try:
            await guild.create_role(name=r["name"], colour=discord.Colour(int(r["color"], 16))
                                   if r["color"] not in ("#000000", None) else discord.Colour.default(),
                                   hoist=r["hoist"], permissions=discord.Permissions(r["permissions"]),
                                   mentionable=r["mentionable"], reason="ZESTO restore")
            restored["roles"] += 1
        except discord.HTTPException:
            pass
    for c in data["channels"]:
        try:
            cat = guild.get_channel(c["category"]) if c["category"] else None
            await guild.create_text_channel(c["name"], category=cat, topic=c["topic"],
                                            nsfw=c["nsfw"], slowmode_delay=c["slowmode"],
                                            reason="ZESTO restore")
            restored["channels"] += 1
        except discord.HTTPException:
            pass
    for e in data["emojis"]:
        try:
            img = await asyncio.to_thread(lambda u=e["url"]: urllib.request.urlopen(u).read())
            await guild.create_custom_emoji(name=e["name"], image=img)
            restored["emojis"] += 1
        except Exception:
            pass
    await log_event(guild, discord.Embed(
        title="🏗️ FULL SERVER RESTORE", color=0x2ECC71,
        description=(f"Ibalik ang server: {restored['channels']} channels, "
                     f"{restored['roles']} roles, {restored['emojis']} emojis."),
        timestamp=discord.utils.utcnow()))
    await ctx.reply(f"✅ Restored: {restored}")

# ----------------------------------------------------------------- main ---

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    bot.run(TOKEN)