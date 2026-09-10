import os
import discord
from discord.ext import commands
from dotenv import load_dotenv
import asyncio
from audio import resolve_and_download
from audio import resolve_and_download, get_title



FFMPEG_BEFORE_OPTIONS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTIONS = "-vn"

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = discord.Object(id=1547552945116282912)

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

@bot.event
async def on_ready():
    print(f"Бот запущен как {bot.user}")
    synced = await bot.tree.sync(guild=GUILD_ID)
    print(f"Синхронизировано команд: {len(synced)}")

@bot.tree.command(name="ping", description="Проверка что бот жив", guild=GUILD_ID)
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("Pong! 🏓")

@bot.tree.command(name="join", description="Бот заходит в твой голосовой канал", guild=GUILD_ID)
async def join(interaction: discord.Interaction):
    if interaction.user.voice is None:
        await interaction.response.send_message("Сначала зайди сам в голосовой канал.", ephemeral=True)
        return

    channel = interaction.user.voice.channel

    if interaction.guild.voice_client is not None:
        await interaction.guild.voice_client.move_to(channel)
    else:
        await channel.connect()

    await interaction.response.send_message(f"Подключился к {channel.name}")

queues: dict[int, list[str]] = {}
last_channel: dict[int, discord.TextChannel] = {}


async def start_track(guild_id: int, url: str):
    guild = bot.get_guild(guild_id)
    voice_client = guild.voice_client
    channel = last_channel.get(guild_id)

    try:
        info, filepath = await asyncio.to_thread(resolve_and_download, url)
    except Exception as e:
        if channel:
            await channel.send(f"Не удалось получить трек: {e}")
        await play_next(guild_id)
        return

    title = info.get("title", "неизвестный трек")
    track_url = info.get("webpage_url", url)

    source = discord.FFmpegPCMAudio(
        filepath,
        executable=r"C:\Users\Ч\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0.1-full_build\bin\ffmpeg.exe",
    )

    def after_playing(error):
        if error:
            print(f"Ошибка воспроизведения: {error}")
        try:
            os.remove(filepath)
        except OSError:
            pass
        asyncio.run_coroutine_threadsafe(play_next(guild_id), bot.loop)

    voice_client.play(source, after=after_playing)

    if channel:
        await channel.send(f"Сейчас играет: [{title}](<{track_url}>)")


async def play_next(guild_id: int):
    queue = queues.get(guild_id)
    if not queue:
        return
    next_url, _ = queue.pop(0)
    await start_track(guild_id, next_url)


@bot.tree.command(name="play", description="Проиграть трек по ссылке (YouTube/SoundCloud)", guild=GUILD_ID)
async def play(interaction: discord.Interaction, url: str):
    if interaction.user.voice is None:
        await interaction.response.send_message("Сначала зайди сам в голосовой канал.", ephemeral=True)
        return

    await interaction.response.defer()

    guild_id = interaction.guild.id
    last_channel[guild_id] = interaction.channel

    channel = interaction.user.voice.channel
    if interaction.guild.voice_client is None:
        await channel.connect()
    elif interaction.guild.voice_client.channel != channel:
        await interaction.guild.voice_client.move_to(channel)

    voice_client = interaction.guild.voice_client

    if voice_client.is_playing() or voice_client.is_paused():
        try:
            title = await asyncio.to_thread(get_title, url)
        except Exception:
            title = url
        queues.setdefault(guild_id, []).append((url, title))
        await interaction.followup.send(f"Добавлено в очередь (позиция {len(queues[guild_id])}): {title}")
    else:
        await interaction.followup.send("Загружаю трек...")
        await start_track(guild_id, url)



@bot.tree.command(name="skip", description="Пропустить текущий трек", guild=GUILD_ID)
async def skip(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client
    if voice_client is None or not (voice_client.is_playing() or voice_client.is_paused()):
        await interaction.response.send_message("Сейчас ничего не играет.", ephemeral=True)
        return
    voice_client.stop()
    await interaction.response.send_message("Пропускаю...")


@bot.tree.command(name="queue", description="Показать очередь треков", guild=GUILD_ID)
async def show_queue(interaction: discord.Interaction):
    queue = queues.get(interaction.guild.id, [])
    if not queue:
        await interaction.response.send_message("Очередь пуста.", ephemeral=True)
        return
    lines = [f"{i + 1}. [{title}](<{u}>)" for i, (u, title) in enumerate(queue)]
    await interaction.response.send_message("Очередь:\n" + "\n".join(lines), ephemeral=True)

@bot.tree.command(name="pause", description="Поставить на паузу", guild=GUILD_ID)
async def pause(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client
    if voice_client is None or not voice_client.is_playing():
        await interaction.response.send_message("Сейчас ничего не играет.", ephemeral=True)
        return
    voice_client.pause()


@bot.tree.command(name="resume", description="Снять с паузы", guild=GUILD_ID)
async def resume(interaction: discord.Interaction):
    voice_client = interaction.guild.voice_client
    if voice_client is None or not voice_client.is_paused():
        await interaction.response.send_message("Сейчас не на паузе.", ephemeral=True)
        return
    voice_client.resume()


@bot.tree.command(name="stop", description="Остановить и очистить очередь", guild=GUILD_ID)
async def stop(interaction: discord.Interaction):
    queues[interaction.guild.id] = []
    voice_client = interaction.guild.voice_client
    if voice_client is not None:
        voice_client.stop()
    await interaction.response.send_message("Остановлено, очередь очищена.")


@bot.tree.command(name="leave", description="Бот выходит из голосового канала", guild=GUILD_ID)
async def leave(interaction: discord.Interaction):
    if interaction.guild.voice_client is None:
        await interaction.response.send_message("Я не в голосовом канале.", ephemeral=True)
        return

    await interaction.guild.voice_client.disconnect()
    await interaction.response.send_message("Отключился.")

bot.run(TOKEN)