import asyncio
import io
import json
import os
from pathlib import Path

import discord
from discord import app_commands

# DATA_DIR peger på en mappe, der bevares mellem deploys (bruges i Docker/Coolify)
DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).parent))
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = DATA_DIR / "config.json"
# finder banner.png, også hvis den hedder fx "banner (1).png" efter download
BANNER_FILE = next(iter(sorted(Path(__file__).parent.glob("banner*"))), None)

# Design: ret farven og navnet her
NAVN = "OGGIS AUTO"
FARVE = discord.Color(0xF573D9)  # Oggi pink (blå: 0x8AE8FC, gul: 0xFDD741)

def load_config() -> dict:
    if CONFIG_FILE.exists():
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    return {}


def save_config(config: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(config, indent=2), encoding="utf-8")


config = load_config()
create_lock = asyncio.Lock()  # forhindrer dobbelte tickets ved hurtige klik


class OpenTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)  # virker også efter genstart


    @discord.ui.button(label="Opret en sag", emoji="📩",
                       style=discord.ButtonStyle.secondary, custom_id="ticket:open")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        settings = config.get(str(guild.id))
        staff = guild.get_role(settings["staff_role"]) if settings else None
        category = guild.get_channel(settings["category"]) if settings else None
        if settings and settings.get("closed"):
            await interaction.followup.send("Tickets er lukket lige nu.", ephemeral=True)
            return
        if staff is None or category is None:
            await interaction.followup.send(
                "Ticket-systemet mangler opsætning. Kontakt en admin.", ephemeral=True)
            return

        async with create_lock:
            topic = f"ticket:{interaction.user.id}"
            existing = discord.utils.get(guild.text_channels, topic=topic)
            if existing:
                await interaction.followup.send(
                    f"Du har allerede en åben ticket: {existing.mention}", ephemeral=True)
                return

            access = discord.PermissionOverwrite(
                view_channel=True, send_messages=True,
                read_message_history=True, attach_files=True)
            overwrites = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False),
                interaction.user: access,
                staff: access,
                guild.me: access,
            }
            try:
                channel = await guild.create_text_channel(
                    f"sag-{interaction.user.name}", category=category,
                    topic=topic, overwrites=overwrites)
            except discord.HTTPException as error:
                await interaction.followup.send(
                    f"Kunne ikke oprette ticket. Tjek bottens rettigheder. ({error.text})",
                    ephemeral=True)
                return

        settings["counter"] = settings.get("counter", 0) + 1
        settings.setdefault("tickets", {})[str(channel.id)] = settings["counter"]
        save_config(config)

        await channel.send(
            f"**Sag #{settings['counter']}**\n{interaction.user.mention} {staff.mention}\nBeskriv, hvad du har brug for, så hjælper vi dig.",
            view=CloseTicketView(),
            allowed_mentions=discord.AllowedMentions(users=True, roles=True))
        await interaction.followup.send(f"Din ticket er oprettet: {channel.mention}", ephemeral=True)


class ClosedView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(label="Lukket", emoji="🔒", disabled=True,
                                        custom_id="ticket:closed"))


class RatingButton(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"rate:(?P<guild>\d+):(?P<number>\d+):(?P<stars>[1-5])"):
    """Stjerneknap i privatbeskeden. Virker også efter genstart."""

    def __init__(self, guild_id: int, number: int, stars: int):
        self.guild_id, self.number, self.stars = guild_id, number, stars
        super().__init__(discord.ui.Button(
            label="★" * stars, style=discord.ButtonStyle.secondary,
            custom_id=f"rate:{guild_id}:{number}:{stars}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(int(match["guild"]), int(match["number"]), int(match["stars"]))

    async def callback(self, interaction: discord.Interaction):
        stars = "★" * self.stars + "☆" * (5 - self.stars)
        embed = discord.Embed(title=f"Sag #{self.number} er lukket",
                              description=f"**Tak for din bedømmelse!**\n{stars}", color=FARVE)
        await interaction.response.edit_message(embed=embed, view=None)

        settings = config.get(str(self.guild_id), {})
        # altid i log-kanalen, og også i bedømmelseskanalen hvis den er valgt
        channel_ids = {settings.get("log_channel"), settings.get("rating_channel")} - {None}
        result = discord.Embed(
            title=f"⭐ Bedømmelse: sag #{self.number}",
            description=f"{stars}  **{self.stars}/5**\nFra {interaction.user.mention} ({interaction.user})",
            color=discord.Color(0xFDD741))
        for channel_id in channel_ids:
            channel = interaction.client.get_channel(channel_id)
            if channel:
                await channel.send(embed=result)


async def send_rating(client: discord.Client, guild: discord.Guild, user_id: int,
                      number: int, closed_by: str, reason: str) -> None:
    embed = discord.Embed(
        title=f"Sag #{number} er lukket",
        description=(f"Sagen er lukket af {closed_by}: {reason}\n\n"
                     "**Hvordan var hjælpen?** Tryk på stjernerne."),
        color=FARVE)
    embed.set_footer(text=NAVN)
    view = discord.ui.View(timeout=None)
    for stars in range(1, 6):
        view.add_item(RatingButton(guild.id, number, stars))
    try:
        user = await client.fetch_user(user_id)
        await user.send(embed=embed, view=view)
    except discord.HTTPException:
        pass  # brugeren har lukket for privatbeskeder


closing: set[int] = set()  # forhindrer at en sag lukkes to gange


class CloseReason(discord.ui.Modal, title="Luk sag"):
    reason = discord.ui.TextInput(label="Årsag (valgfri)", required=False, max_length=200)

    async def on_submit(self, interaction: discord.Interaction):
        channel = interaction.channel
        if channel.id in closing:
            await interaction.response.send_message("Sagen er allerede ved at lukke.", ephemeral=True)
            return
        closing.add(channel.id)
        await interaction.response.send_message("Sagen lukkes om 5 sekunder…")

        settings = config.get(str(interaction.guild.id), {})
        owner_id = int(channel.topic.split(":")[1])
        number = settings.get("tickets", {}).get(str(channel.id), 0)
        reason = self.reason.value or (
            "Lukket af spilleren" if interaction.user.id == owner_id else "Sagen er afsluttet")

        log = interaction.guild.get_channel(settings.get("log_channel") or 0)
        if log:
            lines = []
            async for message in channel.history(limit=None, oldest_first=True):
                files = " ".join(a.url for a in message.attachments)
                lines.append(f"[{message.created_at:%Y-%m-%d %H:%M}] "
                             f"{message.author}: {message.clean_content} {files}")
            transcript = discord.File(
                io.BytesIO("\n".join(lines).encode("utf-8")), filename=f"{channel.name}.txt")
            try:
                await log.send(f"Sag #{number} lukket af {interaction.user}: {reason}",
                               file=transcript,
                               allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                closing.discard(channel.id)
                await channel.send("Kunne ikke gemme loggen, så sagen lukkes ikke.")
                return

        await send_rating(interaction.client, interaction.guild, owner_id, number,
                          interaction.user.display_name, reason)
        await asyncio.sleep(5)
        await channel.delete()
        settings.get("tickets", {}).pop(str(channel.id), None)
        save_config(config)
        closing.discard(channel.id)


class CloseTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Luk sag", emoji="🔒",
                       style=discord.ButtonStyle.danger, custom_id="ticket:close")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        settings = config.get(str(interaction.guild.id), {})
        is_owner = interaction.channel.topic == f"ticket:{interaction.user.id}"
        is_staff = any(r.id == settings.get("staff_role") for r in interaction.user.roles)
        if not (is_owner or is_staff or interaction.user.guild_permissions.administrator):
            await interaction.response.send_message("Du kan ikke lukke denne sag.", ephemeral=True)
            return
        await interaction.response.send_modal(CloseReason())


class ControlView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.guild_permissions.administrator:
            return True
        await interaction.response.send_message("Kun admins kan bruge knapperne.", ephemeral=True)
        return False

    @discord.ui.button(label="Tænd tickets", style=discord.ButtonStyle.success,
                       custom_id="ticket:on")
    async def turn_on(self, interaction: discord.Interaction, button: discord.ui.Button):
        await set_tickets(interaction, True)

    @discord.ui.button(label="Luk tickets", style=discord.ButtonStyle.danger,
                       custom_id="ticket:off")
    async def turn_off(self, interaction: discord.Interaction, button: discord.ui.Button):
        await set_tickets(interaction, False)


async def set_tickets(interaction: discord.Interaction, is_open: bool):
    await interaction.response.defer(ephemeral=True)
    settings = config.get(str(interaction.guild.id), {})
    channel = interaction.guild.get_channel(settings.get("panel_channel", 0))
    if channel is None:
        await interaction.followup.send("Kør /ticket-setup først.", ephemeral=True)
        return
    try:
        panel = await channel.fetch_message(settings["panel_message"])
        await panel.edit(view=OpenTicketView() if is_open else ClosedView())
    except discord.HTTPException:
        await interaction.followup.send("Kunne ikke opdatere panelet. Kør /ticket-setup igen.",
                                        ephemeral=True)
        return
    settings["closed"] = not is_open
    save_config(config)
    await interaction.followup.send("Tickets er nu " + ("åbne." if is_open else "lukket."),
                                    ephemeral=True)


class TicketBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True  # nødvendig for at gemme beskeder i loggen
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        self.add_view(OpenTicketView())
        self.add_view(CloseTicketView())
        self.add_view(ControlView())
        self.add_dynamic_items(RatingButton)
        await self.tree.sync()


bot = TicketBot()


@bot.tree.command(name="ticket-setup", description="Opsæt ticket-panelet i denne kanal")
@app_commands.describe(staff="Rollen der håndterer tickets",
                       kategori="Kategorien hvor tickets oprettes",
                       log="Kanal til gemte samtaler (valgfri)",
                       bedommelser="Kanal til bedømmelser (ellers log-kanalen)")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def ticket_setup(interaction: discord.Interaction, staff: discord.Role,
                       kategori: discord.CategoryChannel,
                       log: discord.TextChannel | None = None,
                       bedommelser: discord.TextChannel | None = None):
    await interaction.response.defer(ephemeral=True)
    embed = discord.Embed(
        title="🎫  Har du brug for hjælp?",
        description=(f"Velkommen til **{NAVN}** support.\n"
                     "Opret en sag, så får du din egen private kanal med vores team.\n\u200b"),
        color=FARVE)
    embed.add_field(name="🔹 1. Opret", value="Tryk på **Opret en sag** herunder.", inline=True)
    embed.add_field(name="🔸 2. Beskriv", value="Fortæl, hvad det handler om.", inline=True)
    embed.add_field(name="✅ 3. Få svar", value="Teamet vender tilbage i kanalen.", inline=True)
    embed.add_field(name="\u200b", inline=False,
                    value="> **Godt at vide**\n> Hav kun én sag åben ad gangen, "
                          "og send gerne billeder med, hvis det hjælper.")
    embed.set_footer(text=f"{NAVN} • Ticket System",
                     icon_url=interaction.guild.icon.url if interaction.guild.icon else None)
    extra = {}
    if BANNER_FILE:
        embed.set_image(url="attachment://banner.png")
        extra["file"] = discord.File(BANNER_FILE, filename="banner.png")
    panel = await interaction.channel.send(embed=embed, view=OpenTicketView(), **extra)
    old = config.get(str(interaction.guild.id), {})
    config[str(interaction.guild.id)] = {
        "rating_channel": bedommelser.id if bedommelser else None,
        "counter": old.get("counter", 0),
        "tickets": old.get("tickets", {}),
        "staff_role": staff.id,
        "category": kategori.id,
        "log_channel": log.id if log else None,
        "panel_channel": panel.channel.id,
        "panel_message": panel.id,
        "closed": False,
    }
    save_config(config)
    await interaction.followup.send("Panelet er oprettet." if BANNER_FILE else
                                    f"Panelet er oprettet UDEN banner. Læg banner.png i {Path(__file__).parent}",
                                    ephemeral=True)


@bot.tree.command(name="ticket-kontrol", description="Knapper til at tænde og lukke tickets")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def ticket_control(interaction: discord.Interaction):
    await interaction.channel.send("**Ticket-kontrol**", view=ControlView())
    await interaction.response.send_message("Kontrolknapperne er oprettet.", ephemeral=True)


token = os.getenv("DISCORD_TOKEN")
if not token:
    raise SystemExit("Sæt miljøvariablen DISCORD_TOKEN først.")
bot.run(token)
