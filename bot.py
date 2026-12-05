import asyncio
import logging
import os
import time
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

from main import (
    Offer,
    all_subscriptions,
    already_notified,
    collect,
    get_subscription,
    has_any_offers,
    init_db,
    is_future_or_unknown,
    load_config,
    record_offer,
    remove_subscription,
    set_subscription,
)

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("freegames-bot")

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise SystemExit("BOT_TOKEN is not set (see .env.example)")

STORE_COLOURS = {
    "Epic Games Store": discord.Color.from_rgb(0, 120, 242),
    "Steam": discord.Color.from_rgb(23, 26, 33),
    "GOG": discord.Color.from_rgb(134, 0, 179),
    "Humble Bundle": discord.Color.from_rgb(204, 0, 0),
}

STORE_LOGOS = {
    "Epic Games Store": "https://upload.wikimedia.org/wikipedia/commons/3/31/Epic_Games_logo.svg",
    "Steam": "https://upload.wikimedia.org/wikipedia/commons/8/83/Steam_icon_logo.svg",
    "GOG": "https://upload.wikimedia.org/wikipedia/commons/2/2e/GOG.com_logo.svg",
}

# No privileged intents needed: slash commands + posting embeds only.
intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)

config = load_config()

# Short cache so /freegames can't be used to hammer the upstream sites.
_CACHE_SECONDS = 300
_cache: dict = {"at": None, "offers": []}
_collect_lock = asyncio.Lock()


async def current_offers() -> list[Offer]:
    async with _collect_lock:  # concurrent callers share one upstream fetch
        fresh = _cache["at"] is not None and time.monotonic() - _cache["at"] < _CACHE_SECONDS
        if fresh:
            return _cache["offers"]
        offers, statuses = await asyncio.to_thread(collect, config)
        log.info("Collection finished: %s", statuses)
        live = [o for o in offers if is_future_or_unknown(o.end_date)]
        _cache.update(at=time.monotonic(), offers=live)
        return live


def build_embed(offer: Offer) -> discord.Embed:
    embed = discord.Embed(
        title=f"🎮 {offer.title}",
        url=offer.url,
        color=STORE_COLOURS.get(offer.store, discord.Color.green()),
        description="*Free to keep! Claim it before the offer expires.*",
    )
    embed.add_field(name="Store", value=offer.store, inline=True)
    if offer.store in STORE_LOGOS:
        embed.set_thumbnail(url=STORE_LOGOS[offer.store])
    if offer.end_date:
        try:
            ts = int(datetime.fromisoformat(offer.end_date).timestamp())
            # Discord renders this in each viewer's own timezone.
            embed.add_field(name="⏳ Offer ends", value=f"<t:{ts}:f> (<t:{ts}:R>)", inline=True)
        except ValueError:
            embed.add_field(name="⏳ Offer ends", value=offer.end_date, inline=True)
    embed.set_footer(text=f"Source: {offer.source}")
    return embed


async def send_to_subscription(sub, offer: Offer) -> None:
    channel = client.get_channel(sub.channel_id)
    if channel is None:
        try:
            channel = await client.fetch_channel(sub.channel_id)
        except discord.NotFound:
            log.info("Channel %s gone; removing subscription for guild %s", sub.channel_id, sub.guild_id)
            remove_subscription(sub.guild_id)
            return
        except discord.HTTPException as exc:
            log.warning("Could not fetch channel %s: %s", sub.channel_id, exc)
            return

    content = f"<@&{sub.role_id}>" if sub.role_id else None
    mentions = discord.AllowedMentions(roles=True, everyone=False, users=False)
    try:
        await channel.send(content=content, embed=build_embed(offer), allowed_mentions=mentions)
    except discord.Forbidden:
        log.warning("Missing permission to post in channel %s (guild %s)", sub.channel_id, sub.guild_id)
    except discord.HTTPException as exc:
        log.warning("Failed to post in channel %s: %s", sub.channel_id, exc)


@tasks.loop(minutes=max(15, int(config.get("check_every_minutes", 60))))
async def check_free_games():
    try:
        first_run = not has_any_offers()
        offers = await current_offers()
        log.info("Total live offers: %d", len(offers))

        for offer in offers:
            if already_notified(offer):
                continue

            subs = all_subscriptions()
            silent = first_run and not config.get("notify_on_first_run", True)
            if subs and not silent:
                log.info("NEW OFFER [%s] %s -> %d server(s)", offer.store, offer.title, len(subs))
                for sub in subs:
                    await send_to_subscription(sub, offer)
                    await asyncio.sleep(0.5)
            # Record even with zero subscribers so a brand-new server isn't flooded with old deals.
            record_offer(offer)
    except Exception:
        log.exception("Error during collection loop")


@check_free_games.before_loop
async def _before_loop():
    await client.wait_until_ready()


# ---------------------------------------------------------------- slash commands

@tree.command(name="setup", description="Choose the channel where free game deals will be posted")
@app_commands.describe(
    channel="Channel for deal announcements",
    ping_role="Optional role to ping for every new deal",
)
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def setup_cmd(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    ping_role: discord.Role | None = None,
):
    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message("You need the **Manage Server** permission.", ephemeral=True)
        return

    perms = channel.permissions_for(interaction.guild.me)
    missing = [
        name for name, ok in (
            ("View Channel", perms.view_channel),
            ("Send Messages", perms.send_messages),
            ("Embed Links", perms.embed_links),
        ) if not ok
    ]
    if missing:
        await interaction.response.send_message(
            f"I'm missing these permissions in {channel.mention}: {', '.join(missing)}.", ephemeral=True
        )
        return

    # Fetching deals can take a few seconds; defer so the interaction doesn't time out.
    await interaction.response.defer(ephemeral=True)

    previous = get_subscription(interaction.guild_id)
    # Show what's live right now for a new setup or a moved channel,
    # but not when an admin only re-runs /setup to change the ping role.
    show_current = previous is None or previous.channel_id != channel.id

    set_subscription(interaction.guild_id, channel.id, ping_role.id if ping_role else None)
    extra = f" and ping {ping_role.mention}" if ping_role else ""
    note = ""

    if show_current:
        offers = await current_offers()
        if offers:
            try:
                await channel.send("🎁 **Free to keep right now:**")
                for i in range(0, len(offers), 10):  # Discord allows 10 embeds per message
                    await channel.send(embeds=[build_embed(o) for o in offers[i:i + 10]])
                note = f"\nI've posted the {len(offers)} deal(s) that are live right now."
            except discord.HTTPException as exc:
                log.warning("Could not post current deals in channel %s: %s", channel.id, exc)
                note = "\nI couldn't post the current deals; check my permissions in that channel."
        else:
            note = "\nNo free-to-keep games are live right now; I'll post here when one appears."

    await interaction.followup.send(
        f"✅ New free game deals will be posted in {channel.mention}{extra}.{note}\n"
        "Use `/freegames` any time to see what's free.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@tree.command(name="stop", description="Stop posting free game deals in this server")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def stop_cmd(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message("You need the **Manage Server** permission.", ephemeral=True)
        return
    removed = remove_subscription(interaction.guild_id)
    await interaction.response.send_message(
        "🛑 Deal announcements turned off." if removed else "Deal announcements weren't set up here.",
        ephemeral=True,
    )


@tree.command(name="freegames", description="Show the free-to-keep games that are live right now")
async def freegames_cmd(interaction: discord.Interaction):
    await interaction.response.defer(thinking=True)
    offers = await current_offers()
    if not offers:
        await interaction.followup.send("No free-to-keep games found right now. Check back soon!")
        return
    # Discord allows 10 embeds per message.
    await interaction.followup.send(embeds=[build_embed(o) for o in offers[:10]])
    if len(offers) > 10:
        await interaction.followup.send(f"…and {len(offers) - 10} more.")


@tree.command(name="status", description="Show where deals are posted in this server")
@app_commands.guild_only()
async def status_cmd(interaction: discord.Interaction):
    sub = get_subscription(interaction.guild_id)
    if not sub:
        await interaction.response.send_message("Not set up yet. A server admin can run `/setup`.", ephemeral=True)
        return
    role = f" (pinging <@&{sub.role_id}>)" if sub.role_id else ""
    await interaction.response.send_message(
        f"Posting deals in <#{sub.channel_id}>{role}.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


# ---------------------------------------------------------------- lifecycle

WELCOME = (
    "👋 Thanks for adding me! I post **free-to-keep games** (Epic, Steam, GOG, Humble) as they appear.\n"
    "A server admin (needs *Manage Server*) can run `/setup` to choose the channel. "
    "Anyone can use `/freegames` to see what's free right now."
)


@client.event
async def on_guild_join(guild: discord.Guild):
    log.info("Joined guild %s (%s); now in %d server(s)", guild.name, guild.id, len(client.guilds))
    channel = guild.system_channel
    if channel and channel.permissions_for(guild.me).send_messages:
        try:
            await channel.send(WELCOME)
        except discord.HTTPException:
            pass


@tree.error
async def on_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    log.exception("Command error in /%s", getattr(interaction.command, "name", "?"), exc_info=error)
    msg = "Something went wrong. Please try again in a moment."
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


@client.event
async def on_guild_remove(guild: discord.Guild):
    if remove_subscription(guild.id):
        log.info("Removed from guild %s; subscription deleted", guild.id)


@client.event
async def on_ready():
    log.info("Logged in as %s in %d server(s)", client.user, len(client.guilds))
    await client.change_presence(
        status=discord.Status.online,
        activity=discord.Activity(type=discord.ActivityType.watching, name="for free games 🎮 /setup"),
    )


async def setup_hook():
    init_db()
    await tree.sync()  # global commands
    check_free_games.start()


client.setup_hook = setup_hook

if __name__ == "__main__":
    client.run(TOKEN, log_handler=None)