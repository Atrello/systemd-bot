#!/usr/bin/env python3
"""
systemd: the /var/lounge maintenance & verification bot (Fluxer edition)

Fluxer has no buttons, modals or ephemeral replies yet, so the login flow is
text commands instead:

  sudo accept-rules <password>   in #rules (or #bash_history)
      Correct password -> adds the `user` role. The command message is deleted
      straight away so the password doesn't sit in chat. 3 wrong tries -> fake
      sudo lockout message. Replies in #rules auto-delete after REPLY_TTL.

  login <username>               in #rules or #bash_history
      Sets your nickname to <username>@lounge. Lowercased, no leading/trailing
      dots. Run it again any time to rename yourself.

Everything else carries over from the Discord version:
  * New members are auto-renamed to <their account name>@lounge.
  * Joins and nickname changes are logged to #journal.
  * Everything written to #null is deleted after NULL_PURGE_AFTER seconds.
  * Join-to-create voice: joining /dev/ptmx spawns /dev/pts/0, /dev/pts/1...
    (lowest free number), moves you in, and deletes it once it's been empty
    for PTS_EMPTY_DELAY seconds. Leftover /dev/pts/* channels are adopted and
    cleaned up after a restart.

Admin commands (server owner, or anyone with the `root` / `sudoers` role):
  !postrules   post the rules message in the current channel
  !setnames    rename every member to <account name>@lounge
  !post <text> repost <text> as the bot

Run:
  python -m venv .venv && . .venv/bin/activate
  pip install -r requirements.txt
  cp .env.example .env               # fill in token + password
  set -a; . ./.env; set +a; python systemd-bot.py   # or: docker compose up -d

All config lives in .env: copy .env.example and fill it in. Every value is
required except FLUXER_API_URL (only for a self-hosted instance). The rules
message is read from RULES_FILE (copy rules.example.txt); {password} and
{server} in it are filled in from the env.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import fluxer
from fluxer import Intents

# ─── CONFIG (all from the environment / .env, see .env.example) ──────────────
# Channel settings take either a channel ID or a channel name.
_missing: list[str] = []


def env(name: str, optional: bool = False) -> str:
    value = os.environ.get(name, "").strip()
    if not value and not optional:
        _missing.append(name)
    return value


def env_int(name: str) -> int:
    value = env(name)
    try:
        return int(value)
    except ValueError:
        if value:
            _missing.append(f"{name} (not a number)")
        return 0


def env_set(name: str) -> set[str]:
    return {part.strip() for part in env(name).split(",") if part.strip()}


TOKEN            = env("FLUXER_TOKEN")
API_URL          = env("FLUXER_API_URL", optional=True) or None   # None = fluxer.app
SERVER_NAME      = env("SERVER_NAME")            # used in bot messages

RULES_PASSWORD   = env("RULES_PASSWORD")
RULES_FILE       = env("RULES_FILE")             # posted by !postrules; {password} is filled in
USER_ROLE_NAME   = env("USER_ROLE")              # added on success; unlocks the server
ADMIN_ROLE_NAMES = env_set("ADMIN_ROLES")        # may run admin commands (plus server owner)

RULES_CHANNEL    = env("RULES_CHANNEL")          # login commands work here...
BOT_CHANNEL      = env("BOT_CHANNEL")            # ...and here
NULL_CHANNEL     = env("NULL_CHANNEL")           # messages here get purged
JOURNAL_CHANNEL  = env("JOURNAL_CHANNEL")        # joins + nick changes get logged here

NULL_PURGE_AFTER = env_int("NULL_PURGE_AFTER")   # seconds before a null message is deleted
REPLY_TTL        = env_int("REPLY_TTL")          # seconds before bot replies in rules vanish
MAX_ATTEMPTS     = env_int("MAX_ATTEMPTS")       # wrong tries before the fake lockout msg

LOUNGE_SUFFIX    = env("NICK_SUFFIX")            # everyone is <username><suffix>
NICK_MAX         = env_int("NICK_MAX")           # nickname length cap

LOBBY_VC_NAME    = env("LOBBY_VC")               # join THIS channel -> get your own pts
PTS_PREFIX       = env("PTS_PREFIX")             # spawned channels: <prefix>0, <prefix>1...
PTS_EMPTY_DELAY  = env_int("PTS_EMPTY_DELAY")    # seconds a pts must stay empty before delete
PTS_BITRATE      = env_int("PTS_BITRATE")        # dropped automatically if the server refuses it
PTS_COOLDOWN     = env_int("PTS_COOLDOWN")       # seconds between spawns per user (anti-spam)
PTS_MAX          = env_int("PTS_MAX")            # most spawned channels allowed at once

ADMIN_PREFIX     = env("ADMIN_PREFIX")
# ─────────────────────────────────────────────────────────────────────────────

TEXT_CHANNEL  = 0
VOICE_CHANNEL = 2

log = logging.getLogger("systemd")

# wrong password attempts per user id (resets on restart, which is fine)
_attempts: dict[int, int] = {}
# role name -> id, per guild
_roles: dict[int, dict[str, int]] = {}
# last known nickname per (guild, user), so renames can be logged as old -> new
_nicks: dict[tuple[int, int], str | None] = {}
# which voice channel each (guild, user) is in
# Fluxer tracks voice per CONNECTION (a user can have more than one), so key on
# (guild, user, connection_id) -> channel, and remember each state's version
_voice: dict[tuple[int, int, str], int] = {}
_voice_ver: dict[tuple[int, int, str], int] = {}
# ids of /dev/pts/* channels we own
_spawned: set[int] = set()
_vc_lock = asyncio.Lock()
# last spawn time per (guild, user), for the cooldown
_last_spawn: dict[tuple[int, int], float] = {}
_sweeper: asyncio.Task | None = None


class SystemdBot(fluxer.Client):
    """Client that also hands us the raw GUILD_CREATE payload, so we can
    pick up voice states, nicknames and leftover pts channels on startup."""

    async def _dispatch(self, event_name: str, data: Any) -> None:
        await super()._dispatch(event_name, data)
        if event_name == "VOICE_STATE_UPDATE":
            # raw payload: fluxer.py's VoiceState model drops connection_id/version
            try:
                await _on_voice_state(data)
            except Exception:
                log.exception("voice state handling failed")
        elif event_name == "GUILD_CREATE":
            try:
                await _on_guild_ready(data)
            except Exception:
                log.exception("guild startup sync failed")


intents = Intents.default() | Intents.GUILD_MEMBERS | Intents.MESSAGE_CONTENT
bot = SystemdBot(intents=intents, api_url=API_URL)


def http() -> fluxer.HTTPClient:
    assert bot._http is not None
    return bot._http


# ─── small helpers ───────────────────────────────────────────────────────────
async def get_channel(channel_id: int) -> fluxer.Channel | None:
    ch = bot._channels.get(channel_id)
    if ch is None:
        try:
            data = await http().get_channel(channel_id)
        except fluxer.HTTPException:
            return None
        ch = fluxer.Channel.from_data(data, http())
        bot._channels[ch.id] = ch
    return ch


def guild_channels(guild_id: int) -> list[fluxer.Channel]:
    return [c for c in bot._channels.values() if c.guild_id == guild_id]


def is_channel(ch: fluxer.Channel, ref: str) -> bool:
    """Channel settings accept either a channel ID (all digits) or a name."""
    return ch.id == int(ref) if ref.isdigit() else ch.name == ref


def find_channel(guild_id: int, ref: str, ctype: int | None = None) -> fluxer.Channel | None:
    for c in guild_channels(guild_id):
        if is_channel(c, ref) and (ctype is None or c.type == ctype):
            return c
    return None


async def role_id(guild_id: int, name: str) -> int | None:
    roles = _roles.get(guild_id)
    if roles is None or name not in roles:
        data = await http().get_guild_roles(guild_id)
        roles = {r["name"]: int(r["id"]) for r in data}
        _roles[guild_id] = roles
    return roles.get(name)


async def member_role_ids(guild_id: int, user_id: int) -> set[int]:
    data = await http().get_guild_member(guild_id, user_id)
    return {int(r) for r in data.get("roles", [])}


async def is_admin(guild_id: int, user_id: int) -> bool:
    guild = bot.get_guild(guild_id)
    if guild is not None and guild.owner_id == user_id:
        return True
    held = await member_role_ids(guild_id, user_id)
    for name in ADMIN_ROLE_NAMES:
        rid = await role_id(guild_id, name)
        if rid is not None and rid in held:
            return True
    return False


async def delete_quiet(channel_id: int, message_id: int) -> None:
    try:
        await http().delete_message(channel_id, message_id)
    except fluxer.HTTPException:
        pass


async def delete_later(channel_id: int, message_id: int, delay: float) -> None:
    await asyncio.sleep(delay)
    await delete_quiet(channel_id, message_id)


async def say(channel_id: int, text: str, ttl: float | None = None) -> None:
    try:
        data = await http().send_message(channel_id, content=text)
    except fluxer.HTTPException:
        log.exception("couldn't send to channel %s", channel_id)
        return
    if ttl:
        asyncio.create_task(delete_later(channel_id, int(data["id"]), ttl))


async def journal(guild_id: int, text: str) -> None:
    ch = find_channel(guild_id, JOURNAL_CHANNEL, TEXT_CHANNEL)
    if ch is not None:
        await say(ch.id, text)


async def iter_members(guild_id: int):
    after = None
    while True:
        batch = await http().get_guild_members(guild_id, limit=100, after=after)
        if not batch:
            return
        for m in batch:
            yield m
        if len(batch) < 100:
            return
        after = batch[-1]["user"]["id"]


# ─── usernames ───────────────────────────────────────────────────────────────
def valid_username(name: str) -> bool:
    return bool(name) and not name.startswith(".") and not name.endswith(".")


def sanitize_username(name: str) -> str:
    # where there's no chance to retry: lowercase and strip dots instead of rejecting
    return name.strip().lower().strip(".") or "user"


def lounge_nick(username: str) -> str:
    return f"{username[: NICK_MAX - len(LOUNGE_SUFFIX)]}{LOUNGE_SUFFIX}"


async def set_nick(guild_id: int, user_id: int, nick: str, reason: str) -> bool:
    try:
        await http().modify_guild_member(guild_id, user_id, nick=nick, reason=reason)
        return True
    except fluxer.HTTPException:
        return False   # server owner, or bot role too low / missing Manage Nicknames


# ─── startup sync ────────────────────────────────────────────────────────────
async def _on_guild_ready(data: dict[str, Any]) -> None:
    guild_id = int(data["id"])

    for vs in data.get("voice_states", []):
        if vs.get("channel_id"):
            _voice[(guild_id, int(vs["user_id"]), vs.get("connection_id") or "")] = int(vs["channel_id"])

    # adopt leftover pts channels from before a restart; clear out the empty ones
    for ch in guild_channels(guild_id):
        if ch.type == VOICE_CHANNEL and (ch.name or "").startswith(PTS_PREFIX):
            _spawned.add(ch.id)
            if occupants(guild_id, ch.id) == 0:
                asyncio.create_task(delete_if_still_empty(guild_id, ch.id))

    try:
        async for m in iter_members(guild_id):
            _nicks[(guild_id, int(m["user"]["id"]))] = m.get("nick")
    except fluxer.HTTPException:
        log.warning("couldn't list members of %s; rename logging starts cold", guild_id)


@bot.event
async def on_ready():
    global _sweeper
    if _sweeper is None:
        _sweeper = asyncio.create_task(sweep_pts())
    print(f"systemd[1]: reached target Multi-User Lounge. logged in as {bot.user}")


# ─── member join / rename logging ────────────────────────────────────────────
@bot.event
async def on_member_join(data: dict[str, Any]):
    guild_id = int(data["guild_id"])
    user = data.get("user", {})
    user_id = int(user["id"])
    _nicks[(guild_id, user_id)] = data.get("nick")

    await journal(guild_id, f"```\n+ {user.get('username')} joined\n```")
    if user.get("bot"):
        return
    # new arrival -> give them the shell prompt straight away
    await set_nick(guild_id, user_id, lounge_nick(sanitize_username(user["username"])),
                   f"auto-login: {SERVER_NAME} shell prompt")


@bot.event
async def on_guild_member_update(data: dict[str, Any]):
    guild_id = int(data["guild_id"])
    user = data.get("user", {})
    key = (guild_id, int(user["id"]))
    new = data.get("nick")
    if key in _nicks and _nicks[key] != new:
        name = user.get("username")
        old = _nicks[key] or name
        await journal(guild_id, f"```\n~ {name} renamed: {old} -> {new or name}\n```")
    _nicks[key] = new


@bot.event
async def on_member_remove(data: dict[str, Any]):
    guild_id = int(data["guild_id"])
    user = data.get("user", {})
    _nicks.pop((guild_id, int(user["id"])), None)
    await journal(guild_id, f"```\n- {user.get('username')} left\n```")


# ─── messages: null purge + login commands + admin commands ──────────────────
@bot.event
async def on_message(msg: fluxer.Message):
    ch = await get_channel(msg.channel_id)
    if ch is None or ch.guild_id is None:
        return
    guild_id = ch.guild_id

    # null purge applies to EVERYONE, including the bot's own messages
    if is_channel(ch, NULL_CHANNEL):
        asyncio.create_task(delete_later(msg.channel_id, msg.id, NULL_PURGE_AFTER))

    if msg.author.bot:
        return

    content = msg.content.strip()
    lower = content.lower()

    in_rules = is_channel(ch, RULES_CHANNEL)
    if in_rules or is_channel(ch, BOT_CHANNEL):
        ttl = REPLY_TTL if in_rules else None
        if lower.startswith("sudo accept-rules"):
            await cmd_sudo(msg, guild_id, content[len("sudo accept-rules"):].strip(), ttl)
            return
        if lower == "login" or lower.startswith("login "):
            if in_rules:
                await delete_quiet(msg.channel_id, msg.id)
            await cmd_login(msg, guild_id, content[len("login"):].strip(), ttl)
            return
        if in_rules and not content.startswith(ADMIN_PREFIX):
            # keep #rules clean: anything that isn't a command goes
            await delete_quiet(msg.channel_id, msg.id)
            return

    if content.startswith(ADMIN_PREFIX):
        await admin_command(msg, guild_id, content[len(ADMIN_PREFIX):])


async def cmd_sudo(msg: fluxer.Message, guild_id: int, password: str, ttl: float | None):
    # never leave a password sitting in chat
    await delete_quiet(msg.channel_id, msg.id)
    who = msg.author.mention
    user_id = msg.author.id

    if not password:
        await say(msg.channel_id, f"{who} usage: `sudo accept-rules <password>`", ttl)
        return

    user_role = await role_id(guild_id, USER_ROLE_NAME)
    if user_role is None:
        await say(msg.channel_id, "config error: `user` role not found. ping root.", ttl)
        return

    if user_role in await member_role_ids(guild_id, user_id):
        await say(msg.channel_id, f"{who} you're already logged in.", ttl)
        return

    if password == RULES_PASSWORD:
        _attempts.pop(user_id, None)
        try:
            await http().add_guild_member_role(guild_id, user_id, user_role,
                                               reason="passed rules gate")
        except fluxer.HTTPException:
            await say(msg.channel_id, "i lack permission to assign roles. my role needs "
                                      "to sit above `user`. ping root.", ttl)
            return
        await say(
            msg.channel_id,
            f"{who}\n```\nrules accepted. welcome to {SERVER_NAME}\n```\n"
            "pick a username: `login <username>`",
            ttl,
        )
        return

    n = _attempts.get(user_id, 0) + 1
    _attempts[user_id] = n
    if n >= MAX_ATTEMPTS:
        _attempts[user_id] = 0
        await say(
            msg.channel_id,
            f"{who}\n```\nsudo: {MAX_ATTEMPTS} incorrect password attempts\n"
            "su: Authentication failure\n```\nread the rules properly and try again.",
            ttl,
        )
    else:
        await say(
            msg.channel_id,
            f"{who}\n```\nSorry, try again.\n```\n"
            f"(the password is in the rules). {MAX_ATTEMPTS - n} attempt(s) left.",
            ttl,
        )


async def cmd_login(msg: fluxer.Message, guild_id: int, raw: str, ttl: float | None):
    who = msg.author.mention
    user_role = await role_id(guild_id, USER_ROLE_NAME)
    if user_role is None or user_role not in await member_role_ids(guild_id, msg.author.id):
        await say(msg.channel_id,
                  f"{who} you're not logged in yet. run `sudo accept-rules <password>` first.",
                  ttl)
        return

    name = raw.strip().lower()
    if not name:
        await say(msg.channel_id, f"{who} usage: `login <username>`", ttl)
        return
    if not valid_username(name):
        await say(msg.channel_id, f"{who} no leading/trailing dots. try again.", ttl)
        return
    if len(name) > NICK_MAX - len(LOUNGE_SUFFIX):
        await say(msg.channel_id,
                  f"{who} too long. max {NICK_MAX - len(LOUNGE_SUFFIX)} characters.", ttl)
        return

    nick = lounge_nick(name)
    if await set_nick(guild_id, msg.author.id, nick, f"chose their own {SERVER_NAME} username"):
        await say(msg.channel_id, f"{who}\n```\nusername set.\nnow known as {nick}\n```", ttl)
    else:
        await say(msg.channel_id,
                  f"{who} couldn't change your nickname (server owner, or my role is too low).",
                  ttl)


# ─── admin commands ──────────────────────────────────────────────────────────
def rules_text() -> str:
    with open(RULES_FILE, encoding="utf-8") as f:
        return f.read().replace("{password}", RULES_PASSWORD).replace("{server}", SERVER_NAME)


async def admin_command(msg: fluxer.Message, guild_id: int, body: str):
    cmd, _, arg = body.partition(" ")
    cmd = cmd.lower()
    if cmd not in ("postrules", "setnames", "post"):
        return
    if not await is_admin(guild_id, msg.author.id):
        await say(msg.channel_id,
                  f"{msg.author.mention} is not in the sudoers file. "
                  "This incident will be reported.", 15)
        return

    if cmd == "postrules":
        await delete_quiet(msg.channel_id, msg.id)
        try:
            text = rules_text()
        except OSError as e:
            await say(msg.channel_id, f"```\ncat: {RULES_FILE}: {e.strerror}\n```", 15)
            return
        await say(msg.channel_id, text)

    elif cmd == "post":
        await delete_quiet(msg.channel_id, msg.id)
        if arg.strip():
            await say(msg.channel_id, arg)

    elif cmd == "setnames":
        renamed = skipped = 0
        async for m in iter_members(guild_id):
            user = m["user"]
            if user.get("bot"):
                continue
            nick = lounge_nick(sanitize_username(user["username"]))
            if m.get("nick") == nick:
                continue
            if await set_nick(guild_id, int(user["id"]), nick, "bulk auto-login"):
                renamed += 1
            else:
                skipped += 1
        note = f", {skipped} skipped (owner/perms)" if skipped else ""
        await say(msg.channel_id, f"```\nsetnames: renamed {renamed} user(s){note}\n```")


# ─── join-to-create voice ────────────────────────────────────────────────────
def occupants(guild_id: int, channel_id: int) -> int:
    """Number of voice connections currently in a channel."""
    return sum(1 for (g, _, _), c in _voice.items() if g == guild_id and c == channel_id)


async def _on_voice_state(data: dict[str, Any]) -> None:
    if not data.get("guild_id") or not data.get("user_id"):
        return   # DM/group call, not ours
    guild_id, user_id = int(data["guild_id"]), int(data["user_id"])
    if bot.user and user_id == bot.user.id:
        return
    conn = data.get("connection_id") or ""
    key = (guild_id, user_id, conn)

    # versions only go up; ignore anything older than what we've seen
    version = data.get("version")
    if isinstance(version, int):
        if version < _voice_ver.get(key, -1):
            return
        _voice_ver[key] = version

    before = _voice.get(key)
    after = int(data["channel_id"]) if data.get("channel_id") else None
    if after is None:
        _voice.pop(key, None)
        _voice_ver.pop(key, None)
    else:
        _voice[key] = after
    if before == after:
        return   # mute/deafen/stream toggle, not a move

    lobby = find_channel(guild_id, LOBBY_VC_NAME, VOICE_CHANNEL)
    if after is not None and lobby is not None and after == lobby.id:
        # background task: don't hold up the gateway while we create/move
        asyncio.create_task(spawn_pts(guild_id, user_id, conn, lobby))

    if before is not None and before in _spawned and occupants(guild_id, before) == 0:
        asyncio.create_task(delete_if_still_empty(guild_id, before))


async def move_member(guild_id: int, user_id: int, conn: str, channel_id: int,
                      reason: str) -> str | None:
    """Move ONE voice connection into a channel. Returns None on success, else the error.
    Moving without connection_id would drag every connection the user has (e.g. the
    one still closing in their old channel) along too, which breaks their client.
    Retries USER_NOT_IN_VOICE briefly: the join event can beat Fluxer's own state."""
    extra = {"connection_id": conn} if conn else {}
    err = "unknown error"
    for attempt in range(3):
        try:
            await http().modify_guild_member(guild_id, user_id, channel_id=channel_id,
                                             reason=reason, **extra)
            return None
        except fluxer.HTTPException as e:
            err = str(e)
            if e.code != "USER_NOT_IN_VOICE" or attempt == 2:
                break
            await asyncio.sleep(1)
    log.warning("couldn't move %s to %s: %s", user_id, channel_id, err)
    return err


async def remove_pts(channel_id: int) -> None:
    try:
        await http().delete_channel(channel_id)
    except fluxer.NotFound:
        pass
    except fluxer.HTTPException:
        log.exception("couldn't delete %s", channel_id)
        return
    _spawned.discard(channel_id)
    bot._channels.pop(channel_id, None)


async def spawn_pts(guild_id: int, user_id: int, conn: str, lobby: fluxer.Channel):
    # anti-spam: one spawn per user per PTS_COOLDOWN seconds
    now = asyncio.get_running_loop().time()
    if now - _last_spawn.get((guild_id, user_id), -PTS_COOLDOWN) < PTS_COOLDOWN:
        return
    _last_spawn[(guild_id, user_id)] = now

    async with _vc_lock:
        if _voice.get((guild_id, user_id, conn)) != lobby.id:
            return   # they already left the lobby while we were waiting
        siblings = [c for c in guild_channels(guild_id)
                    if c.type == VOICE_CHANNEL and c.parent_id == lobby.parent_id]

        # 1) reuse an empty spawned pts if there is one
        for c in siblings:
            if c.id in _spawned and occupants(guild_id, c.id) == 0:
                err = await move_member(guild_id, user_id, conn, c.id, "reused empty pts")
                if err:
                    await journal(guild_id, f"```\n! pts: couldn't move <@{user_id}>: {err}\n```")
                return   # never fall through to creating another channel

        # 2) hard cap so a broken move can never flood the server
        if sum(1 for c in siblings if c.id in _spawned) >= PTS_MAX:
            await journal(guild_id, f"```\n! pts: limit of {PTS_MAX} reached\n```")
            return

        # 3) otherwise take the lowest free number
        used = set()
        for c in siblings:
            suffix = (c.name or "")[len(PTS_PREFIX):]
            if (c.name or "").startswith(PTS_PREFIX) and suffix.isdigit():
                used.add(int(suffix))
        n = 0
        while n in used:
            n += 1

        kwargs: dict[str, Any] = {"name": f"{PTS_PREFIX}{n}", "type": VOICE_CHANNEL}
        if lobby.parent_id is not None:
            kwargs["parent_id"] = str(lobby.parent_id)   # string: snowflakes overflow JSON ints
        try:
            data = await http().create_guild_channel(guild_id, bitrate=PTS_BITRATE, **kwargs)
        except fluxer.BadRequest:
            try:
                data = await http().create_guild_channel(guild_id, **kwargs)
            except fluxer.HTTPException as e:
                await journal(guild_id, f"```\n! pts: couldn't create channel: {e}\n```")
                return
        except fluxer.HTTPException as e:
            await journal(guild_id, f"```\n! pts: couldn't create channel: {e}\n```")
            return

        ch = fluxer.Channel.from_data(data, http())
        bot._channels[ch.id] = ch
        _spawned.add(ch.id)

        err = await move_member(guild_id, user_id, conn, ch.id, "moved to spawned pts")
        if err:
            # don't leave an empty channel behind
            await remove_pts(ch.id)
            await journal(guild_id, f"```\n! pts: couldn't move <@{user_id}>: {err}\n```")


async def sweep_pts():
    """Backstop: every minute, remove spawned channels that are empty."""
    while True:
        await asyncio.sleep(60)
        for cid in list(_spawned):
            ch = bot._channels.get(cid)
            if ch is None or ch.guild_id is None:
                _spawned.discard(cid)
                continue
            if occupants(ch.guild_id, cid) == 0:
                await remove_pts(cid)


async def delete_if_still_empty(guild_id: int, channel_id: int):
    await asyncio.sleep(PTS_EMPTY_DELAY)
    if channel_id in _spawned and occupants(guild_id, channel_id) == 0:
        await remove_pts(channel_id)


@bot.event
async def on_channel_delete(channel):
    cid = channel.id if isinstance(channel, fluxer.Channel) else int(channel["id"])
    _spawned.discard(cid)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    if _missing:
        raise SystemExit(f"missing env: {', '.join(_missing)} (see .env.example)")
    bot.run(TOKEN)
