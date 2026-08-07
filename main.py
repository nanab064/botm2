import discord
from discord.ext import commands
import yt_dlp
import asyncio
import re
import requests
import time
import random
import math
import logging
import queue
import threading
import os
from flask import Flask
from threading import Thread

# --- SEKCJA KEEP-ALIVE ---
app = Flask('')
@app.route('/')
def home():
    return "Bot działa!"

def run():
    app.run(host='0.0.0.0', port=8080)

def keep_alive():
    t = Thread(target=run)
    t.start()

class BufferedAudioSource(discord.AudioSource):
    """Buforuje audio w pamięci RAM (3 sekundy do przodu), eliminując zacięcia HLS/m3u8"""
    def __init__(self, source, buffer_size=150): # 150 ramek = ~3 sekundy zapasu
        self.source = source
        self.queue = queue.Queue(maxsize=buffer_size)
        self.stopped = False
        self.thread = threading.Thread(target=self._worker, daemon=True)
        self.thread.start()

    def _worker(self):
        """Wątek w tle pobiera pakiety z FFmpeg i napycha bufor RAM"""
        while not self.stopped:
            try:
                data = self.source.read()
                if not data:
                    self.queue.put(b'')
                    break
                self.queue.put(data)
            except Exception:
                break

    def read(self):
        """Discord pobiera dane dopiero po lekkim napełnieniu bufora na starcie"""
        # Czekamy, aż w RAM-ie znajdzie się przynajmniej 15 ramek (~0.3s zapasu)
        if self.queue.qsize() < 15 and not self.stopped:
            # Zwracamy ciszę na starcie zamiast gubić pakiety/przyspieszać
            return b'\x00' * 3840

        try:
            data = self.queue.get(timeout=0.1)
            if not data:
                return b''
            return data
        except queue.Empty:
            return b'\x00' * 3840

    def is_opus(self):
        return self.source.is_opus()

    def cleanup(self):
        self.stopped = True
        if hasattr(self.source, 'cleanup'):
            self.source.cleanup()

# Włączenie szczegółowych logów odtwarzacza Discorda w konsoli
logging.getLogger('discord.player').setLevel(logging.DEBUG)

class DebugAudioSource(discord.AudioSource):
    """Przechwytuje i mierzy opóźnienia bufora FFmpeg w czasie rzeczywistym"""
    def __init__(self, source):
        self.source = source

    def read(self):
        t0 = time.perf_counter()
        data = self.source.read()
        elapsed_ms = (time.perf_counter() - t0) * 1000

        # Discord oczekuje paczki 20ms. Jeśli odczyt trwa dłużej niż 25ms, bufor się opróżnia.
        if elapsed_ms > 25:
            print(f"⚠️ [BUFOR STALL] Odczyt ramki zajął {elapsed_ms:.1f} ms! (FFmpeg utknął na pobieraniu danych z sieci)")

        if not data:
            print("❌ [STRUMIEŃ PRZERWANY] FFmpeg zwrócił pusty pakiet.")

        return data

    def is_opus(self):
        return self.source.is_opus()

    def cleanup(self):
        self.source.cleanup()

# --- KONFIGURACJA BOTA I ZMIENNE GLOBALNE ---
PREFIX = "m!"
INTENTS = discord.Intents.default()
INTENTS.message_content = True
INTENTS.voice_states = True
INTENTS.guilds = True

# Zabezpieczenie przed pobieraniem na dysk, strumieniowanie bezpośrednie
YTDL_OPTIONS = {
    'format': 'bestaudio[protocol!=m3u8]/bestaudio/best',  # Wymusza czysty strumień HTTP bez HLS m3u8
    'extractaudio': True,
    'audioformat': 'mp3',
    'restrictfilenames': True,
    'noplaylist': False,
    'nocheckcertificate': True,
    'ignoreerrors': True,
    'logtostderr': False,
    'quiet': True,
    'no_warnings': True,
    'default_search': 'scsearch',
    'source_address': '0.0.0.0',
}

FFMPEG_BEFORE_OPTIONS = (
    '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 '
    '-headers "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64)\r\n"'
)
FFMPEG_OPTIONS = '-vn'

FILTERS = {
    'bassboost': 'equalizer=f=80:width_type=o:width=1.5:g=7,volume=1.15',
    'nightcore': 'aresample=48000,asetrate=48000*1.25',
    'vaporwave': 'aresample=48000,asetrate=48000*0.8',
    '8d': 'apulsator=hz=0.09',
    'clear': ''
}

ytdl = yt_dlp.YoutubeDL(YTDL_OPTIONS)

# --- NARZĘDZIA (HELPERY) ---
def format_time(seconds):
    if seconds is None:
        return "Live"
    seconds = int(seconds)
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"

def get_spotify_metadata(url):
    """Pobiera tytul i autora ze Spotify uzywajac otwartego oEmbed API"""
    try:
        res = requests.get(f"https://open.spotify.com/oembed?url={url}", timeout=5).json()
        return f"{res.get('title')} {res.get('author_name')}"
    except Exception:
        return None

def create_progress_bar(current, total, length=15):
    if total is None or total == 0:
        return "🔘" + "▬" * (length - 1)
    percent = current / total
    pos = int(length * percent)
    pos = max(0, min(length - 1, pos))
    bar = ["▬"] * length
    bar[pos] = "🔘"
    return "".join(bar)

# --- KLASY DANYCH I LOGIKI ---

class Song:
    def __init__(self, data, requester):
        self.title = data.get('title', 'Nieznany tytuł')
        self.url = data.get('webpage_url', data.get('url', ''))
        self.stream_url = data.get('url')
        self.duration = data.get('duration')
        self.requester = requester
        self.uploader = data.get('uploader', 'Nieznany artysta')
        self.thumbnail = data.get('thumbnail')

    async def ensure_stream_url(self, bot):
        """Pobiera świeży link do strumienia tuż przed odtworzeniem (zapobiega wygaśnięciu linku)"""
        try:
            data = await bot.loop.run_in_executor(
                None, 
                lambda: ytdl.extract_info(self.url, download=False)
            )
            stream_url = data.get('url')
            if not stream_url and 'formats' in data:
                formats = [f for f in data['formats'] if f.get('acodec') != 'none']
                if formats:
                    stream_url = formats[-1].get('url')
            if stream_url:
                self.stream_url = stream_url
        except Exception as e:
            print(f"Błąd odświeżania linku: {e}")

class VoiceState:
    """Zarządza stanem odtwarzacza dla konkretnego serwera."""
    def __init__(self, bot, ctx):
        self.bot = bot
        self._ctx = ctx
        self.guild = ctx.guild
        self.voice_client = None
        self.search_source = 'sc'
        
        self.queue = []
        self.current = None
        self.next_event = asyncio.Event()
        self.audio_player = bot.loop.create_task(self.player_loop())
        
        # Flagi i stany
        self.loop_mode = 'off' # off, track, queue
        self.volume = 1.0
        self.filter_name = 'clear'
        self.mode_247 = False
        self.autoplay = False
        self.dj_role_id = None
        
        # Zmienne do paska postępu
        self.start_time = 0
        self.pause_start = 0
        self.seek_offset = 0
        self.is_playing_flag = False
        
        self.now_playing_message = None

    def get_current_time(self):
        if not self.current:
            return 0
        if self.voice_client and self.voice_client.is_paused():
            return self.pause_start - self.start_time + self.seek_offset
        return time.time() - self.start_time + self.seek_offset

    def recreate_source(self, seek=0):
        """Tworzy strumień z sztywną synchronizacją próbek (eliminując przyspieszanie HLS)"""
        # Filtry wymuszające stałe tempo 48kHz i synchronizację próbek
        audio_filters = ["aresample=async=1"]
        
        if self.filter_name and self.filter_name != 'clear':
            audio_filters.append(FILTERS[self.filter_name])
            
        audio_filters.append("volume=1.4")

        opts = [
            '-vn',
            f'-af "{",".join(audio_filters)}"',
            '-err_detect ignore_err'
        ]
        
        if seek > 0:
            opts.insert(1, f'-ss {seek}')

        ffmpeg_source = discord.FFmpegPCMAudio(
            self.current.stream_url,
            before_options=FFMPEG_BEFORE_OPTIONS,
            options=" ".join(opts),
            stderr=None 
        )
        
        volume_source = discord.PCMVolumeTransformer(ffmpeg_source, volume=self.volume)
        buffered_source = BufferedAudioSource(volume_source)
        
        return buffered_source
            
        if '-vn' not in opts:
            opts.append('-vn')
            
        # NAPRAWA 3: Wymuś ignorowanie drobnych błędów zrzutu internetowego
        opts.append('-err_detect ignore_err')

        source = discord.FFmpegPCMAudio(
            self.current.stream_url,
            before_options=FFMPEG_BEFORE_OPTIONS,
            options=" ".join(opts)
        )
        volume_transformer = discord.PCMVolumeTransformer(source, volume=self.volume)
        return volume_transformer

        source = discord.FFmpegPCMAudio(
            self.current.stream_url,
            before_options=FFMPEG_BEFORE_OPTIONS,
            options=" ".join(opts)
        )
        volume_transformer = discord.PCMVolumeTransformer(source, volume=self.volume)
        return volume_transformer

    def play_next(self, error=None):
        if error:
            print(f"Błąd odtwarzacza: {error}")
        # Odblokowuje pętlę tylko wtedy, gdy bot nie został zatrzymany
        self.next_event.set()

    async def player_loop(self):
        """Główna pętla odtwarzająca utwory z kolejki"""
        await self.bot.wait_until_ready()
        
        while not self.bot.is_closed():
            self.next_event.clear()
            self.is_playing_flag = False
            
            # Autoplay logik
            if len(self.queue) == 0 and self.autoplay and self.current:
                try:
                    search_query = f"scsearch5:{self.current.uploader} track"
                    data = await self.bot.loop.run_in_executor(None, lambda: ytdl.extract_info(search_query, download=False))
                    if 'entries' in data and data['entries']:
                        entry = random.choice(data['entries'])
                        self.queue.append(Song(entry, self.bot.user))
                except Exception as e:
                    print(f"Błąd Autoplay: {e}")

            # Pobranie utworu z kolejki lub czekanie
            if len(self.queue) == 0:
                if not self.mode_247:
                    # Czekaj max 3 min, potem uciekaj
                    try:
                        await asyncio.wait_for(self.wait_for_song(), timeout=180.0)
                    except asyncio.TimeoutError:
                        return await self.destroy()
                else:
                    await self.wait_for_song()

            # Obsługa zapętlania
            if self.loop_mode == 'track' and self.current:
                pass
            else:
                if self.loop_mode == 'queue' and self.current:
                    self.queue.append(self.current)
                self.current = self.queue.pop(0)

            # Odświeżenie wygasłego linku przed startem
            await self.current.ensure_stream_url(self.bot)

            if not self.current.stream_url:
                print(f"Nie udało się pozyskać strumienia dla: {self.current.title}")
                await asyncio.sleep(2)
                continue

            self.start_time = time.time()
            self.seek_offset = 0
            
            try:
                source = self.recreate_source()
                self.voice_client.play(source, after=self.play_next)
                self.is_playing_flag = True
                await self.send_np_message()
            except Exception as e:
                print(f"Błąd startu FFmpeg: {e}")
                await asyncio.sleep(2) # Wstrzymanie awaryjne zapobiegające pętli procesów
            
            await self.next_event.wait()

            self.start_time = time.time()
            self.seek_offset = 0
            
            source = self.recreate_source()
            self.voice_client.play(source, after=self.play_next)
            self.is_playing_flag = True

            # Wysłanie panelu sterowania
            await self.send_np_message()
            
            await self.next_event.wait()

    async def wait_for_song(self):
        while len(self.queue) == 0:
            await asyncio.sleep(1)

    async def send_np_message(self):
        if self.now_playing_message:
            try:
                await self.now_playing_message.delete()
            except:
                pass
        
        embed = discord.Embed(title="🎶 Teraz odtwarzane", description=f"[{self.current.title}]({self.current.url})", color=discord.Color.brand_green())
        embed.add_field(name="Zlecił(a)", value=self.current.requester.mention, inline=True)
        embed.add_field(name="Autor", value=self.current.uploader, inline=True)
        if self.current.thumbnail:
            embed.set_thumbnail(url=self.current.thumbnail)
            
        view = PlayerView(self)
        channel = self._ctx.channel
        self.now_playing_message = await channel.send(embed=embed, view=view)

    async def destroy(self):
        self.bot.voice_states.pop(self.guild.id, None)
        if self.voice_client and self.voice_client.is_connected():
            await self.voice_client.disconnect()
        if self.audio_player:
            self.audio_player.cancel()

# --- INTERFEJS UI (PRZYCISKI) ---

class PlayerView(discord.ui.View):
    def __init__(self, voice_state: VoiceState):
        super().__init__(timeout=None)
        self.state = voice_state

    @discord.ui.button(label="⏯️", style=discord.ButtonStyle.primary)
    async def btn_pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.state.voice_client.is_paused():
            self.state.voice_client.resume()
            self.state.start_time += (time.time() - self.state.pause_start)
            await interaction.response.send_message("▶️ Wznowiono odtwarzanie.", ephemeral=True)
        elif self.state.voice_client.is_playing():
            self.state.voice_client.pause()
            self.state.pause_start = time.time()
            await interaction.response.send_message("⏸️ Zapauzowano.", ephemeral=True)

    @discord.ui.button(label="⏭️", style=discord.ButtonStyle.secondary)
    async def btn_skip(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.state.voice_client.stop()
        await interaction.response.send_message("⏭️ Pominięto utwór.", ephemeral=True)

    @discord.ui.button(label="🔁", style=discord.ButtonStyle.secondary)
    async def btn_loop(self, interaction: discord.Interaction, button: discord.ui.Button):
        modes = ['off', 'track', 'queue']
        idx = (modes.index(self.state.loop_mode) + 1) % len(modes)
        self.state.loop_mode = modes[idx]
        await interaction.response.send_message(f"🔁 Tryb pętli zmieniony na: **{self.state.loop_mode}**", ephemeral=True)

    @discord.ui.button(label="🔀", style=discord.ButtonStyle.secondary)
    async def btn_shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        if len(self.state.queue) > 0:
            random.shuffle(self.state.queue)
            await interaction.response.send_message("🔀 Kolejka została przetasowana.", ephemeral=True)
        else:
            await interaction.response.send_message("Kolejka jest pusta.", ephemeral=True)

    @discord.ui.button(label="⏹️", style=discord.ButtonStyle.danger)
    async def btn_stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        # Wymagane sprawdzenie DJ (uproszczone dla UI - każdy może kliknąć, ew. można dodać sprawdzanie ról)
        self.state.queue.clear()
        self.state.loop_mode = 'off'
        self.state.voice_client.stop()
        await interaction.response.send_message("⏹️ Odtwarzanie zatrzymane, kolejka wyczyszczona.", ephemeral=True)

class QueuePaginator(discord.ui.View):
    def __init__(self, state: VoiceState):
        super().__init__(timeout=60)
        self.state = state
        self.page = 1
        self.per_page = 10
        self.total_pages = math.ceil(len(state.queue) / self.per_page) if state.queue else 1

    def generate_embed(self):
        embed = discord.Embed(title=f"Kolejka serwera {self.state.guild.name}", color=discord.Color.blurple())
        
        if self.state.current:
            embed.add_field(name="Teraz Odtwarzane:", value=f"🎶 **{self.state.current.title}**\n", inline=False)
            
        if not self.state.queue:
            embed.description = "Brak utworów w kolejce."
            return embed

        start = (self.page - 1) * self.per_page
        end = start + self.per_page
        queue_slice = self.state.queue[start:end]
        
        desc = ""
        for i, song in enumerate(queue_slice, start=start + 1):
            desc += f"`{i}.` **[{song.title}]({song.url})** | `{format_time(song.duration)}`\n"
            
        embed.description = desc
        embed.set_footer(text=f"Strona {self.page}/{self.total_pages} | Filtry: {self.state.filter_name} | Pętla: {self.state.loop_mode}")
        return embed

    @discord.ui.button(label="◀️", style=discord.ButtonStyle.primary)
    async def prev_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page > 1:
            self.page -= 1
            await interaction.response.edit_message(embed=self.generate_embed(), view=self)
        else:
            await interaction.response.defer()

    @discord.ui.button(label="▶️", style=discord.ButtonStyle.primary)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.page < self.total_pages:
            self.page += 1
            await interaction.response.edit_message(embed=self.generate_embed(), view=self)
        else:
            await interaction.response.defer()

# --- GŁÓWNY COG BOTA ---

class Music(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.bot.voice_states = {}

    def get_state(self, ctx):
        state = self.bot.voice_states.get(ctx.guild.id)
        if not state:
            state = VoiceState(self.bot, ctx)
            self.bot.voice_states[ctx.guild.id] = state
        return state

    async def cog_before_invoke(self, ctx):
        ctx.voice_state = self.get_state(ctx)

    def is_dj():
        """Dekorator sprawdzający rolę DJ-a"""
        async def predicate(ctx):
            state = ctx.bot.voice_states.get(ctx.guild.id)
            if not state or not state.dj_role_id:
                return True
            if ctx.author.guild_permissions.administrator:
                return True
            role = ctx.guild.get_role(state.dj_role_id)
            if role in ctx.author.roles:
                return True
            raise commands.CheckFailure("❌ Ta komenda wymaga uprawnień DJ-a.")
        return commands.check(predicate)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        """Zarządzanie wychodzeniem bota po 3 minutach samotności"""
        if member.bot: return
        state = self.bot.voice_states.get(member.guild.id)
        if not state or not state.voice_client: return
        
        # Zliczamy prawdziwych użytkowników (nie-boty) na kanale bota
        bot_channel = state.voice_client.channel
        members_in_channel = [m for m in bot_channel.members if not m.bot]
        
        if len(members_in_channel) == 0 and not state.mode_247:
            await asyncio.sleep(180) # Czekamy 3 minuty
            # Sprawdzamy ponownie po 3 minutach
            if state.voice_client and state.voice_client.is_connected():
                members_now = [m for m in state.voice_client.channel.members if not m.bot]
                if len(members_now) == 0 and not state.mode_247:
                    await state.destroy()

    @commands.command(name='play', aliases=['p'])
    async def play(self, ctx, *, query: str):
        """Odtwarza utwór z SoundCloud, YouTube Music lub Spotify"""
        if not ctx.author.voice:
            return await ctx.send("❌ Musisz być na kanale głosowym!")
            
        if not ctx.voice_client:
            if ctx.guild.voice_client:
                try:
                    await ctx.guild.voice_client.disconnect(force=True)
                except Exception:
                    pass
                await asyncio.sleep(1)

            ctx.voice_state.voice_client = await ctx.author.voice.channel.connect(
                timeout=20.0,
                reconnect=True,
                self_deaf=True
            )
        else:
            ctx.voice_state.voice_client = ctx.voice_client

        # Określenie prefiksu wyszukiwania na podstawie ustawionego źródła
        search_prefix = "ytsearch:" if ctx.voice_state.search_source == 'ytm' else "scsearch:"

        # Obsługa linków ze Spotify
        if "spotify.com" in query:
            msg = await ctx.send("🔄 Konwertowanie linku Spotify...")
            sp_query = get_spotify_metadata(query)
            if sp_query:
                query = f"{search_prefix}{sp_query}"
            else:
                return await msg.edit(content="❌ Nie udało się odczytać danych ze Spotify.")
            await msg.delete()

        # Jeśli podano nazwę utworu (a nie bezpośredni link HTTP)
        if not query.startswith('http') and not query.startswith(('scsearch:', 'ytmsearch:', 'ytsearch:')):
            query = f"{search_prefix}{query}"

        clean_query = re.sub(r'^(scsearch:|ytmsearch:|ytsearch:)', '', query)
        provider_name = "YouTube Music" if "ytsearch:" in query else "SoundCloud"
        
        await ctx.send(f"🔎 Szukam na **{provider_name}**: `{clean_query}`...", delete_after=3)
        
        try:
            data = await self.bot.loop.run_in_executor(None, lambda: ytdl.extract_info(query, download=False))
            
            if 'entries' in data:
                if len(data['entries']) == 0:
                    return await ctx.send("❌ Nie znaleziono wyników.")
                    
                if query.startswith(('scsearch:', 'ytmsearch:', 'ytsearch:')):
                    song = Song(data['entries'][0], ctx.author)
                    ctx.voice_state.queue.append(song)
                    await ctx.send(f"✅ Dodano do kolejki: **{song.title}**")
                else:
                    count = 0
                    for entry in data['entries']:
                        if entry:
                            ctx.voice_state.queue.append(Song(entry, ctx.author))
                            count += 1
                    await ctx.send(f"✅ Dodano playlistę: **{count}** utworów.")
            else:
                song = Song(data, ctx.author)
                ctx.voice_state.queue.append(song)
                await ctx.send(f"✅ Dodano do kolejki: **{song.title}**")
                
        except Exception as e:
            await ctx.send(f"❌ Wystąpił błąd podczas wyszukiwania: {str(e)}")

    @commands.command(name='source', aliases=['src'])
    async def change_source(self, ctx, provider: str = None):
        """Zmienia źródło wyszukiwania na SoundCloud (sc) lub YouTube Music (ytmusic/ytm)"""
        if not provider:
            current = "YouTube Music 🎵" if ctx.voice_state.search_source == 'ytm' else "SoundCloud ☁️"
            return await ctx.send(f"ℹ️ Aktualne źródło wyszukiwania: **{current}**. Użyj `{PREFIX}source ytm` lub `{PREFIX}source sc`")

        provider = provider.lower()
        if provider in ['ytm', 'ytmusic', 'youtube', 'yt']:
            ctx.voice_state.search_source = 'ytm'
            await ctx.send("✅ Przełączono źródło wyszukiwania na: **YouTube Music** 🎵")
        elif provider in ['sc', 'soundcloud']:
            ctx.voice_state.search_source = 'sc'
            await ctx.send("✅ Przełączono źródło wyszukiwania na: **SoundCloud** ☁️")
        else:
            await ctx.send("❌ Nieznane źródło. Dostępne opcje: `sc` (SoundCloud), `ytm` (YouTube Music)")
            
        # NAPRAWA 1: Zabezpieczenie przed gubieniem sesji głosowej
        if not ctx.voice_client:
            if ctx.guild.voice_client:
                try:
                    await ctx.guild.voice_client.disconnect(force=True)
                except Exception:
                    pass
                await asyncio.sleep(1)

            ctx.voice_state.voice_client = await ctx.author.voice.channel.connect(
                timeout=20.0,
                reconnect=True,
                self_deaf=True
            )
        else:
            # Jeśli bot już jest na kanale, musimy zaktualizować jego wskaźnik!
            ctx.voice_state.voice_client = ctx.voice_client

        # Reszta kodu ze Spotify zostaje bez zmian...

        # Obsługa linków ze Spotify
        if "spotify.com" in query:
            msg = await ctx.send("🔄 Konwertowanie linku Spotify...")
            sp_query = get_spotify_metadata(query)
            if sp_query:
                query = f"scsearch:{sp_query}"
            else:
                return await msg.edit(content="❌ Nie udało się odczytać danych ze Spotify.")
            await msg.delete()

        # Defaultowo szukamy na SoundCloud jeśli nie podano linku
        if not query.startswith('http') and not query.startswith('scsearch:'):
            query = f"scsearch:{query}"

        await ctx.send(f"🔎 Szukam: `{query.replace('scsearch:', '')}`...", delete_after=3)
        
        try:
            data = await self.bot.loop.run_in_executor(None, lambda: ytdl.extract_info(query, download=False))
            
            if 'entries' in data:
                # To jest playlista lub wynik wyszukiwania
                if len(data['entries']) == 0:
                    return await ctx.send("❌ Nie znaleziono wyników.")
                    
                if query.startswith('scsearch:'):
                    # Bierzemy tylko pierwszy wynik z wyszukiwania
                    song = Song(data['entries'][0], ctx.author)
                    ctx.voice_state.queue.append(song)
                    await ctx.send(f"✅ Dodano do kolejki: **{song.title}**")
                else:
                    # Dodajemy całą playlistę
                    count = 0
                    for entry in data['entries']:
                        if entry:
                            ctx.voice_state.queue.append(Song(entry, ctx.author))
                            count += 1
                    await ctx.send(f"✅ Dodano playlistę: **{count}** utworów.")
            else:
                # Pojedynczy utwór (url)
                song = Song(data, ctx.author)
                ctx.voice_state.queue.append(song)
                await ctx.send(f"✅ Dodano do kolejki: **{song.title}**")
                
        except Exception as e:
            await ctx.send(f"❌ Wystąpił błąd podczas wyszukiwania: {str(e)}")

    @commands.command(name='skip', aliases=['s'])
    async def skip(self, ctx):
        """Pomija obecny utwór"""
        if not ctx.voice_client or not ctx.voice_client.is_playing():
            return await ctx.send("❌ Nic teraz nie gra.")
        ctx.voice_client.stop()
        await ctx.send("⏭️ Pominięto.")

    @commands.command(name='pause')
    async def pause(self, ctx):
        """Pauzuje odtwarzanie"""
        if ctx.voice_client and ctx.voice_client.is_playing():
            ctx.voice_client.pause()
            ctx.voice_state.pause_start = time.time()
            await ctx.send("⏸️ Zapauzowano.")

    @commands.command(name='resume')
    async def resume(self, ctx):
        """Wznawia odtwarzanie"""
        if ctx.voice_client and ctx.voice_client.is_paused():
            ctx.voice_client.resume()
            ctx.voice_state.start_time += (time.time() - ctx.voice_state.pause_start)
            await ctx.send("▶️ Wznowiono.")

    @commands.command(name='stop')
    async def stop(self, ctx):
        """Zatrzymuje odtwarzanie, czyści kolejkę i resetuje stan bota"""
        if not ctx.voice_client or not ctx.voice_client.is_connected():
            return await ctx.send("❌ Bot nie jest połączony z kanałem.")

        # Czyszczenie kolejki i reset stanu
        ctx.voice_state.queue.clear()
        ctx.voice_state.current = None
        ctx.voice_state.loop_mode = 'off'
        ctx.voice_state.is_playing_flag = False

        # Zatrzymanie odtwarzania w Discordzie
        if ctx.voice_client.is_playing() or ctx.voice_client.is_paused():
            ctx.voice_client.stop()

        await ctx.send("⏹️ Zatrzymano odtwarzanie i wyczyszczono kolejkę.")

    @commands.command(name='queue', aliases=['q'])
    async def queue(self, ctx):
        """Wyświetla listę utworów"""
        if not ctx.voice_state.queue and not ctx.voice_state.current:
            return await ctx.send("Kolejka jest pusta.")
        view = QueuePaginator(ctx.voice_state)
        await ctx.send(embed=view.generate_embed(), view=view)

    @commands.command(name='nowplaying', aliases=['np'])
    async def nowplaying(self, ctx):
        """Informacje o obecnym utworze i pasek postępu"""
        if not ctx.voice_state.current:
            return await ctx.send("❌ Nic teraz nie gra.")
        
        current = ctx.voice_state.get_current_time()
        total = ctx.voice_state.current.duration
        
        bar = create_progress_bar(current, total)
        embed = discord.Embed(title="🎶 Teraz Odtwarzane", description=f"**[{ctx.voice_state.current.title}]({ctx.voice_state.current.url})**", color=discord.Color.brand_green())
        embed.add_field(name="Postęp", value=f"`{format_time(current)}` {bar} `{format_time(total)}`", inline=False)
        embed.set_thumbnail(url=ctx.voice_state.current.thumbnail)
        
        await ctx.send(embed=embed)

    @commands.command(name='shuffle')
    async def shuffle(self, ctx):
        """Miesza kolejkę"""
        if len(ctx.voice_state.queue) == 0:
            return await ctx.send("❌ Kolejka jest pusta.")
        random.shuffle(ctx.voice_state.queue)
        await ctx.send("🔀 Kolejka została przetasowana.")

    @commands.command(name='loop')
    async def loop(self, ctx, mode: str = None):
        """Ustawia tryb pętli (off/track/queue)"""
        valid_modes = ['off', 'track', 'queue']
        if mode not in valid_modes:
            return await ctx.send(f"❌ Użycie: `{PREFIX}loop [off/track/queue]`")
        ctx.voice_state.loop_mode = mode
        await ctx.send(f"🔁 Tryb pętli zmieniony na: **{mode}**")

    @commands.command(name='seek')
    async def seek(self, ctx, seconds: int):
        """Przewija utwór do podanej sekundy"""
        if not ctx.voice_client or not ctx.voice_state.current:
            return await ctx.send("❌ Nic teraz nie gra.")
            
        dur = ctx.voice_state.current.duration
        if dur and seconds > dur:
            return await ctx.send("❌ Przewijasz poza długość utworu.")
            
        ctx.voice_state.seek_offset = seconds
        ctx.voice_state.start_time = time.time()
        
        new_source = ctx.voice_state.recreate_source(seek=seconds)
        ctx.voice_client.source = new_source
        await ctx.send(f"⏩ Przewinięto do `{format_time(seconds)}`")

    @commands.command(name='filter')
    @is_dj()
    async def filter(self, ctx, name: str = None):
        """Nakłada efekty dźwiękowe w locie (Wymaga DJ)"""
        if name not in FILTERS:
            return await ctx.send(f"❌ Dostępne filtry: {', '.join(FILTERS.keys())}")
            
        ctx.voice_state.filter_name = name
        
        if ctx.voice_client and ctx.voice_client.is_playing():
            # Aplikacja w locie za pomocą seek w to samo miejsce
            curr_time = int(ctx.voice_state.get_current_time())
            ctx.voice_state.seek_offset = curr_time
            ctx.voice_state.start_time = time.time()
            
            new_source = ctx.voice_state.recreate_source(seek=curr_time)
            ctx.voice_client.source = new_source
            
        await ctx.send(f"🎧 Zastosowano filtr: **{name}**")

    @commands.command(name='volume', aliases=['vol'])
    @is_dj()
    async def volume(self, ctx, vol: int):
        """Zmienia głośność 0-200 (Wymaga DJ)"""
        if not 0 <= vol <= 200:
            return await ctx.send("❌ Podaj wartość w przedziale od 0 do 200.")
            
        ctx.voice_state.volume = vol / 100.0
        if ctx.voice_client and ctx.voice_client.source:
            # PCMVolumeTransformer ma właściwość volume
            ctx.voice_client.source.volume = ctx.voice_state.volume
            
        await ctx.send(f"🔊 Zmieniono głośność na **{vol}%**")

    @commands.command(name='247', aliases=['mode247'])
    @is_dj()
    async def mode247(self, ctx):
        """Przełącza tryb 24/7 (Wymaga DJ)"""
        ctx.voice_state.mode_247 = not ctx.voice_state.mode_247
        stan = "włączony" if ctx.voice_state.mode_247 else "wyłączony"
        await ctx.send(f"🕒 Tryb 24/7 został **{stan}**.")

    @commands.command(name='autoplay')
    async def autoplay(self, ctx):
        """Automatyczne odtwarzanie podobnych ze SC"""
        ctx.voice_state.autoplay = not ctx.voice_state.autoplay
        stan = "włączony" if ctx.voice_state.autoplay else "wyłączony"
        await ctx.send(f"📻 Autoplay z SoundCloud został **{stan}**.")

    @commands.command(name='djrole')
    @commands.has_permissions(administrator=True)
    async def djrole(self, ctx, role: discord.Role):
        """Ustawia rolę DJ-a na serwerze (Tylko Admin)"""
        ctx.voice_state.dj_role_id = role.id
        await ctx.send(f"👑 Zaktualizowano rolę DJ-a na: {role.mention}")

# --- START BOTA ---

bot = commands.Bot(command_prefix=PREFIX, intents=INTENTS)

@bot.event
async def on_ready():
    print(f'Zalogowano jako: {bot.user.name}')
    print(f'ID Bota: {bot.user.id}')
    print('Bot jest gotowy do pracy!')
    await bot.add_cog(Music(bot))

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.CheckFailure):
        await ctx.send(str(error))
    else:
        print(f"Ignorowany błąd: {error}")

if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN")
    
    if not token:
        raise ValueError("❌ Nie znaleziono tokenu! Ustaw zmienną środowiskową DISCORD_TOKEN.")
        
    bot.run(token)