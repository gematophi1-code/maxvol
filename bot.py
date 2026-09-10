import os
import discord
from discord.ext import commands
from dotenv import load_dotenv
import asyncio
from audio import resolve_and_download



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

@bot.tree.command(name="play", description="Проиграть трек по ссылке (YouTube/SoundCloud)", guild=GUILD_ID)
async def play(interaction: discord.Interaction, url: str):
    if interaction.user.voice is None:
        await interaction.response.send_message("Сначала зайди сам в голосовой канал.", ephemeral=True)
        return

    await interaction.response.defer()

    channel = interaction.user.voice.channel
    if interaction.guild.voice_client is None:
        await channel.connect()
    elif interaction.guild.voice_client.channel != channel:
        await interaction.guild.voice_client.move_to(channel)

    voice_client = interaction.guild.voice_client

    if voice_client.is_playing():
        await interaction.followup.send("Уже что-то играет — очередь появится на следующем шаге.")
        return

    try:
        info, filepath = await asyncio.to_thread(resolve_and_download, url)
    except Exception as e:
        await interaction.followup.send(f"Не удалось получить трек: {e}")
        return

    title = info.get("title", "неизвестный трек")

    source = discord.FFmpegPCMAudio(
        filepath,
        executable=r"C:\Users\Ч\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0.1-full_build\bin\ffmpeg.exe",
    )
    title = info.get("title", "неизвестный трек")
    track_url = info.get("webpage_url", url)
    
    def after_playing(error):
        if error:
            print(f"Ошибка воспроизведения: {error}")
        try:
            os.remove(filepath)
        except OSError:
            pass

    voice_client.play(source, after=after_playing)
    await interaction.followup.send(f"Сейчас играет: [{title}](<{track_url}>)")


@bot.tree.command(name="leave", description="Бот выходит из голосового канала", guild=GUILD_ID)
async def leave(interaction: discord.Interaction):
    if interaction.guild.voice_client is None:
        await interaction.response.send_message("Я не в голосовом канале.", ephemeral=True)
        return

    await interaction.guild.voice_client.disconnect()
    await interaction.response.send_message("Отключился.")

bot.run(TOKEN)