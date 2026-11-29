#!/usr/bin/env python3
"""
systemd — the /var/lounge maintenance & verification bot

What it does:
  * Posts a rules message in the rules channel with a "sudo accept-rules" button.
  * Clicking the button opens a private modal asking for the sudo password.
  * Correct password -> adds the `user` role, then a second modal asks them to
    choose a username. It's lowercased, rejected if it starts/ends with a dot,
    and applied as <username>@lounge. Wrong password -> retry.
  * A second "change name" button (also under the rules message) lets already
    logged-in members re-open that same username modal to rename themselves.
  * Purges everything written to the `null` channel after a delay.
  * Join-to-create voice: joining /dev/ptmx spawns /dev/pts/0 (next free number),
    moves you in, and deletes spawned ttys once they're empty.
  * Logs member joins and any nickname change to the changelog channel
    (CHANGELOG_CHANNEL_ID).

Setup:
  pip install "discord.py>=2.3"
  cp .env.example .env, fill it in, then: set -a; . ./.env; set +a; python systemd-bot.py

Bot needs (Discord Developer Portal -> your app -> Bot):
  * Privileged Intent: MESSAGE CONTENT INTENT (on, for null purge)
  * Privileged Intent: SERVER MEMBERS INTENT (on, for renames + role edits)
  * Permissions when inviting: Manage Roles, Manage Nicknames, Manage Messages,
    Manage Channels, Move Members, Send Messages, Read Message History
  * The bot's own role must sit ABOVE `user` (and above everyone it renames) in
    the role list, or it can't assign the role / change nicknames.
"""

import asyncio
import os
import discord
from discord.ext import commands

# ─── CONFIG ──────────────────────────────────────────────────────────────────
TOKEN            = os.environ.get("DISCORD_TOKEN", "")   # export DISCORD_TOKEN=...

RULES_PASSWORD   = os.environ.get("RULES_PASSWORD", "")   # hidden (spoilered) in the rules text
USER_ROLE_NAME   = "user"               # added on success; unlocks the server

RULES_CHANNEL    = "rules"              # where the button message lives
NULL_CHANNEL     = "null"               # messages here get purged
NULL_PURGE_AFTER = 30                   # seconds before a null message is deleted

MAX_ATTEMPTS     = 3                    # wrong tries before the fake lockout msg

LOUNGE_SUFFIX    = "@lounge"            # everyone gets renamed to <username>@lounge

CHANGELOG_CHANNEL_ID = int(os.environ.get("CHANGELOG_CHANNEL_ID", "0"))   # joins + nick changes get logged here

# ─── join-to-create voice ────────────────────────────────────────────────────
LOBBY_VC_ID      = int(os.environ.get("LOBBY_VC_ID", "0"))  # join THIS channel -> get spawned your own pts
TTY_PREFIX       = "/dev/pts/"          # spawned channels are named /dev/pts/0, /dev/pts/1...
TTY_EMPTY_DELAY  = 10                   # seconds a tty must stay empty before delete
TTY_BITRATE      = 128000               # 128kbps; capped to guild.bitrate_limit if lower
# ─────────────────────────────────────────────────────────────────────────────

intents = discord.Intents.default()
intents.members = True          # needed for role edits + renames
intents.message_content = True  # needed to purge null
intents.voice_states = True     # needed for join-to-create voice

bot = commands.Bot(command_prefix="!", intents=intents)

# track wrong attempts per user id (resets on bot restart, which is fine)
_attempts: dict[int, int] = {}

# ids of voice channels this bot spawned, so we only clean up our own
_spawned_vcs: set[int] = set()


# ─── changelog logging ────────────────────────────────────────────────────────
async def _log(guild: discord.Guild, text: str):
    channel = guild.get_channel(CHANGELOG_CHANNEL_ID)
    if channel is None:
        return
    try:
        await channel.send(text)
    except (discord.Forbidden, discord.HTTPException):
        pass


class SudoModal(discord.ui.Modal, title="[sudo] authentication required"):
    password = discord.ui.TextInput(
        label="[sudo] password for user:",
        placeholder="the password is hidden in /etc/rules",
        style=discord.TextStyle.short,
        required=True,
        max_length=100,
    )

    async def on_submit(self, interaction: discord.Interaction):
        member = interaction.user
        guild = interaction.guild

        user_role = discord.utils.get(guild.roles, name=USER_ROLE_NAME)

        if user_role is None:
            await interaction.response.send_message(
                "config error: `user` role not found. ping root.", ephemeral=True
            )
            return

        # already verified?
        if user_role in member.roles:
            await interaction.response.send_message(
                "you're already logged in.", ephemeral=True
            )
            return

        if str(self.password.value).strip() == RULES_PASSWORD:
            _attempts.pop(member.id, None)
            try:
                await member.add_roles(user_role, reason="passed rules gate")
            except discord.Forbidden:
                await interaction.response.send_message(
                    "i lack permission to assign roles. my role needs to sit "
                    "above `user`. ping root.", ephemeral=True
                )
                return
            await interaction.response.send_modal(UsernameModal())
        else:
            n = _attempts.get(member.id, 0) + 1
            _attempts[member.id] = n
            if n >= MAX_ATTEMPTS:
                _attempts[member.id] = 0
                await interaction.response.send_message(
                    "```\nsudo: 3 incorrect password attempts\n"
                    "su: Authentication failure\n```\n"
                    "read the rules properly and try again.",
                    ephemeral=True,
                )
            else:
                left = MAX_ATTEMPTS - n
                await interaction.response.send_message(
                    f"```\nSorry, try again.\n```"
                    f"(the password is in the rules) — {left} attempt(s) left.",
                    ephemeral=True,
                )


class UsernameModal(discord.ui.Modal, title="welcome to /var/lounge"):
    username = discord.ui.TextInput(
        label="choose your username:",
        placeholder="lowercase, no leading/trailing dots",
        style=discord.TextStyle.short,
        required=True,
        max_length=32 - len(LOUNGE_SUFFIX),
    )

    def __init__(self, error: str = None):
        super().__init__()
        if error:
            self.username.label = error

    async def on_submit(self, interaction: discord.Interaction):
        member = interaction.user
        name = str(self.username.value).strip().lower()

        if not _valid_lounge_username(name):
            await interaction.response.send_modal(
                UsernameModal(error="no leading/trailing dots — try again")
            )
            return

        nick = _lounge_nick(name)
        try:
            await member.edit(nick=nick, reason="chose their own /var/lounge username")
        except (discord.Forbidden, discord.HTTPException):
            pass  # can't rename the server owner via API, or missing Manage Nicknames

        await interaction.response.send_message(
            f"```\nusername set.\nnow known as {nick}\n```",
            ephemeral=True,
        )


class RulesView(discord.ui.View):
    """Persistent view so the button keeps working after bot restarts."""
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="sudo accept-rules",
        style=discord.ButtonStyle.success,
        custom_id="varlounge:accept_rules",   # stable id -> survives restarts
    )
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SudoModal())

    @discord.ui.button(
        label="change name",
        style=discord.ButtonStyle.secondary,
        custom_id="varlounge:change_name",   # stable id -> survives restarts
    )
    async def change_name(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        member = interaction.user
        user_role = discord.utils.get(guild.roles, name=USER_ROLE_NAME)

        if user_role is None or user_role not in member.roles:
            await interaction.response.send_message(
                "you're not logged in yet — run `sudo accept-rules` first.",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(UsernameModal())


@bot.event
async def on_ready():
    bot.add_view(RulesView())   # re-register persistent view
    print(f"systemd[1]: reached target Multi-User Lounge. logged in as {bot.user}")


@bot.event
async def on_member_join(member: discord.Member):
    await _log(member.guild, f"```\n+ {member} joined\n```")
    # new arrival -> give them the shell prompt straight away
    await _apply_lounge_nick(member)


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.nick != after.nick:
        old = before.nick or before.name
        new = after.nick or after.name
        await _log(after.guild, f"```\n~ {after} renamed: {old} -> {new}\n```")


@bot.event
async def on_message(message: discord.Message):
    # null purge applies to EVERYONE, including the bot's own messages
    if isinstance(message.channel, discord.TextChannel) and message.channel.name == NULL_CHANNEL:
        asyncio.create_task(_purge_later(message))

    # everything below is for human messages only
    if message.author.bot:
        return

    await bot.process_commands(message)


async def _purge_later(message: discord.Message):
    await asyncio.sleep(NULL_PURGE_AFTER)
    try:
        await message.delete()
    except (discord.NotFound, discord.Forbidden):
        pass


# ─── login prompt renaming ────────────────────────────────────────────────────
def _valid_lounge_username(name: str) -> bool:
    return bool(name) and not name.startswith(".") and not name.endswith(".")


def _sanitize_username(name: str) -> str:
    # used where there's no interactive retry (auto-join, bulk rename):
    # lowercase and strip leading/trailing dots instead of rejecting
    return name.strip().lower().strip(".")


def _lounge_nick(username: str) -> str:
    base = username[: 32 - len(LOUNGE_SUFFIX)]   # discord nick cap is 32 chars
    return f"{base}{LOUNGE_SUFFIX}"


async def _apply_lounge_nick(member: discord.Member):
    if member.bot:
        return
    nick = _lounge_nick(_sanitize_username(member.name))
    if member.nick == nick:
        return
    try:
        await member.edit(nick=nick, reason="auto-login: /var/lounge shell prompt")
    except (discord.Forbidden, discord.HTTPException):
        pass  # can't rename the server owner via API, or missing Manage Nicknames


# ─── join-to-create voice channels ───────────────────────────────────────────
_vc_lock = asyncio.Lock()   # serialize spawns so two joins don't grab same number


@bot.event
async def on_voice_state_update(member, before, after):
    # someone JOINED the lobby -> spawn them a new tty and move them into it
    if after.channel is not None and after.channel.id == LOBBY_VC_ID:
        await _spawn_tty(member, after.channel)

    # someone LEFT a spawned tty that's now empty -> delete it after a grace period
    if before.channel is not None and before.channel.id in _spawned_vcs:
        if len(before.channel.members) == 0:
            asyncio.create_task(_delete_if_still_empty(before.channel))


async def _delete_if_still_empty(channel):
    await asyncio.sleep(TTY_EMPTY_DELAY)
    if channel.id not in _spawned_vcs:
        return
    # re-fetch fresh state: someone may have (re)joined during the grace period
    fresh = bot.get_channel(channel.id)
    if fresh is None:
        _spawned_vcs.discard(channel.id)   # already gone
        return
    if len(fresh.members) == 0:
        try:
            await fresh.delete(reason="tty empty for grace period, cleaned up")
        except (discord.NotFound, discord.Forbidden):
            pass
        _spawned_vcs.discard(channel.id)


async def _spawn_tty(member, lobby):
    async with _vc_lock:
        category = lobby.category
        guild = lobby.guild
        channels = category.voice_channels if category else guild.voice_channels

        # 1) reuse an existing empty spawned tty if one is free
        for ch in channels:
            if ch.id in _spawned_vcs and len(ch.members) == 0:
                try:
                    await member.move_to(ch, reason="reused empty tty")
                    return
                except (discord.Forbidden, discord.HTTPException):
                    pass  # fall through to creating a fresh one

        # 2) otherwise, find the lowest free number and create a new tty
        used = set()
        for ch in channels:
            if ch.name.startswith(TTY_PREFIX):
                suffix = ch.name[len(TTY_PREFIX):]
                if suffix.isdigit():
                    used.add(int(suffix))

        n = 0  # lobby is /dev/ptmx, so spawns start at /dev/pts/0
        while n in used:
            n += 1
        new_name = f"{TTY_PREFIX}{n}"

        try:
            new_ch = await guild.create_voice_channel(
                new_name,
                category=category,
                bitrate=min(TTY_BITRATE, guild.bitrate_limit),
                reason=f"join-to-create for {member}",
            )
            _spawned_vcs.add(new_ch.id)
            await member.move_to(new_ch, reason="moved to spawned tty")
        except discord.Forbidden:
            pass  # bot lacks Manage Channels / Move Members
        except discord.HTTPException:
            pass


# ─── admin command to (re)post the rules message with the button ──────────────
@bot.command(name="postrules")
@commands.has_permissions(administrator=True)
async def postrules(ctx: commands.Context):
    """Run once in the rules channel (as an admin) to drop the button message."""
    rules_text = (
        "```\n"
        "# /etc/rules\n"
        "# read before executing. ignorance is not a valid flag.\n\n"
        "1.  NSFW → /dev/null\n"
        "    literally. porn goes in /dev/null only —\n"
        "    where all writes are discarded anyway.\n\n"
        "2.  follow the kernel\n"
        "    Discord ToS applies upstream. no piracy\n"
        "    links in public channels.\n\n"
        "3.  what happens in /var/lounge\n"
        "    stays in /var/lounge.\n\n"
        "4.  unsupported platform\n"
        "    Windows talk is a kernel taint.\n"
        "    take it to a proprietary channel\n"
        "    (there isn't one).\n"
        "    exception: wine/proton — compatibility\n"
        "    layers are load-bearing infrastructure\n\n"
        "$ sudo accept-rules\n"
        "[sudo] password for user: ********\n"
        "rules accepted. welcome to /var/lounge\n"
        "```\n"
        f"# auth: ||{RULES_PASSWORD}||\n"
        "Click **sudo accept-rules** below and authenticate to mount `/var/lounge`."
    )
    await ctx.send(rules_text, view=RulesView())
    try:
        await ctx.message.delete()
    except discord.Forbidden:
        pass


# ─── admin command to bulk-rename existing members to <username>@lounge ────────
@bot.command(name="setnames")
@commands.has_permissions(administrator=True)
async def setnames(ctx: commands.Context):
    """Rename everyone currently on the server to <username>@lounge."""
    renamed = skipped = 0
    for member in ctx.guild.members:
        if member.bot:
            continue
        nick = _lounge_nick(_sanitize_username(member.name))
        if member.nick == nick:
            continue
        try:
            await member.edit(nick=nick, reason="bulk auto-login")
            renamed += 1
        except (discord.Forbidden, discord.HTTPException):
            skipped += 1
    note = f", {skipped} skipped (owner/perms)" if skipped else ""
    await ctx.send(f"```\nsetnames: renamed {renamed} user(s){note}\n```")


# ─── admin command to post a message as the bot ────────────────────────────────
@bot.command(name="post")
@commands.has_permissions(administrator=True)
async def post(ctx: commands.Context, *, text: str):
    """Delete the invoking message and repost its text as the bot."""
    try:
        await ctx.message.delete()
    except discord.Forbidden:
        pass
    await ctx.send(text)


if __name__ == "__main__":
    missing = [k for k, v in {"DISCORD_TOKEN": TOKEN, "RULES_PASSWORD": RULES_PASSWORD,
               "CHANGELOG_CHANNEL_ID": CHANGELOG_CHANNEL_ID, "LOBBY_VC_ID": LOBBY_VC_ID}.items() if not v]
    if missing:
        raise SystemExit(f"missing env: {', '.join(missing)} (see .env.example)")
    bot.run(TOKEN)