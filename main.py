import asyncio
import math
import os
import platform
import random
import time
import traceback
from io import BytesIO
from typing import Optional

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands, tasks

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except ImportError:  # 沒裝 Pillow 時機器人仍可啟動，只是 Hilo 的牌桌圖片會失敗
    Image = ImageDraw = ImageFilter = ImageFont = None
    print("⚠️ 找不到 Pillow：Hilo 牌桌圖片無法產生，請確認 requirements.txt 內有一行 Pillow>=10.1")

try:
    import resource  # Linux / macOS only
except ImportError:  # Windows
    resource = None

# =====================================================
# 設定（都可以在 Railway 的 Variables 裡覆蓋）
# =====================================================
TOKEN = os.getenv("DISCORD_TOKEN")
_VOLUME = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")  # Railway 掛上 Volume 時會自動提供
DB_PATH = os.getenv("DB_PATH") or (os.path.join(_VOLUME, "bot.db") if _VOLUME else "data/bot.db")
ON_RAILWAY = bool(os.getenv("RAILWAY_PROJECT_ID") or os.getenv("RAILWAY_ENVIRONMENT_NAME"))

START_BALANCE = int(os.getenv("START_BALANCE", "1000"))  # 新玩家初始金錢
DAILY_AMOUNT = int(os.getenv("DAILY_AMOUNT", "10000"))   # 每日獎勵
HOURLY_AMOUNT = int(os.getenv("HOURLY_AMOUNT", "2000"))  # 每小時獎勵
MIN_BET = int(os.getenv("MIN_BET", "10"))
MAX_BET = int(os.getenv("MAX_BET", "100000"))
CURRENCY = os.getenv("CURRENCY_SYMBOL", "🪙")
# ---- Hilo 難度設定（都可以在 Railway Variables 覆蓋）----
HOUSE_FACTOR = float(os.getenv("HOUSE_FACTOR", "0.75"))  # 基本回報率（越小越難賺）
# 爆牌：一定抽到「猜錯」的牌。每一步的爆牌率 = 基礎 + 安全加成 + 連勝加成（有上限）
BUST_CHANCE = max(float(os.getenv("BUST_CHANCE", "30")), 0.0) / 100   # 基礎爆牌率（%）
BUST_HOT = max(float(os.getenv("BUST_HOT", "15")), 0.0) / 100         # 猜「牌數最多的那邊」時最多再加幾 %
BUST_STREAK = max(float(os.getenv("BUST_STREAK", "3")), 0.0) / 100    # 每連勝一次再加幾 %
BUST_MAX = min(max(float(os.getenv("BUST_MAX", "75")), 0.0), 90.0) / 100  # 爆牌率上限（%）
# 幸運命中：每一步有這個機率，不管猜的那邊機率多小，都直接抽到「猜對」的牌
LUCKY_CHANCE = min(max(float(os.getenv("LUCKY_CHANCE", "10")), 0.0), 40.0) / 100
# 冷門加碼上限（%）：猜中「機率小的那邊」時倍率額外加成，越冷門、連勝越多加越多
COLD_BONUS = max(float(os.getenv("COLD_BONUS", "35")), 0.0) / 100

DAY = 86400
HOUR = 3600


def fmt(n: int) -> str:
    return f"{CURRENCY} {n:,}"


def db_status() -> tuple[bool, str]:
    """資料庫會不會在重新部署後保留。"""
    if _VOLUME and os.path.abspath(DB_PATH).startswith(os.path.abspath(_VOLUME)):
        return True, f"✅ 永久儲存（Volume：{_VOLUME}）"
    if ON_RAILWAY:
        return False, "⚠️ 資料庫沒有放在 Volume 裡，重新部署會清空金錢與領取紀錄！"
    return True, "💻 本機執行（資料存在本機檔案）"


# 誰算管理員？（不需要設定任何環境變數）
#  1. 機器人作者（Developer Portal 裡這個 Application 的擁有者）— 所有伺服器都通用
#  2. 這個伺服器的服主 — 只在自己的伺服器有效
#  3. 被作者 / 服主用 /addadmin 加進名單的人
# （伺服器裡單純有「管理員」身分組的人不算，除非被加進名單）
def is_server_owner(interaction: discord.Interaction) -> bool:
    return interaction.guild is not None and interaction.guild.owner_id == interaction.user.id


def admin_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        bot = interaction.client
        if await bot.is_owner(interaction.user):
            return True
        if is_server_owner(interaction):
            return True
        if await bot.db.is_admin(interaction.user.id):
            return True
        raise app_commands.CheckFailure("❌ 只有機器人作者、服主或被指定的管理員可以使用這個指令")

    return app_commands.check(predicate)


def super_admin_only():
    """只有機器人作者或服主可以管理「管理員名單」。"""

    async def predicate(interaction: discord.Interaction) -> bool:
        if await interaction.client.is_owner(interaction.user) or is_server_owner(interaction):
            return True
        raise app_commands.CheckFailure("❌ 只有機器人作者或服主可以管理管理員名單")

    return app_commands.check(predicate)


# =====================================================
# 資料庫
# =====================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    balance     INTEGER NOT NULL DEFAULT 0,
    last_daily  REAL    NOT NULL DEFAULT 0,
    last_hourly REAL    NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS admins (
    user_id INTEGER PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS pending_stakes (
    user_id INTEGER PRIMARY KEY,
    amount  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS voice_channels (
    guild_id   INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS voice_stats (
    guild_id INTEGER PRIMARY KEY,
    seconds  INTEGER NOT NULL DEFAULT 0
);
"""


class Database:
    def __init__(self, path: str):
        self.path = path
        self.conn: Optional[aiosqlite.Connection] = None

    async def connect(self):
        folder = os.path.dirname(self.path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        await self.conn.executescript(SCHEMA)
        await self.conn.commit()

    async def close(self):
        if self.conn:
            await self.conn.close()

    # ---------- 金錢 ----------
    async def ensure_user(self, uid: int):
        await self.conn.execute(
            "INSERT OR IGNORE INTO users (user_id, balance) VALUES (?, ?)",
            (uid, START_BALANCE),
        )
        await self.conn.commit()

    async def get_balance(self, uid: int) -> int:
        await self.ensure_user(uid)
        async with self.conn.execute("SELECT balance FROM users WHERE user_id = ?", (uid,)) as c:
            row = await c.fetchone()
        return row[0]

    async def add_balance(self, uid: int, amount: int) -> int:
        await self.ensure_user(uid)
        await self.conn.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, uid))
        await self.conn.commit()
        return await self.get_balance(uid)

    async def take_balance(self, uid: int, amount: int) -> int:
        await self.ensure_user(uid)
        await self.conn.execute(
            "UPDATE users SET balance = MAX(balance - ?, 0) WHERE user_id = ?", (amount, uid)
        )
        await self.conn.commit()
        return await self.get_balance(uid)

    async def try_spend(self, uid: int, amount: int) -> bool:
        await self.ensure_user(uid)
        cur = await self.conn.execute(
            "UPDATE users SET balance = balance - ? WHERE user_id = ? AND balance >= ?",
            (amount, uid, amount),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def claim(self, uid: int, column: str, cooldown: int, amount: int):
        """column 只會是 last_daily / last_hourly（程式內固定值）。回傳 (成功與否, 下次可領時間戳)"""
        await self.ensure_user(uid)
        now = time.time()
        cur = await self.conn.execute(
            f"UPDATE users SET balance = balance + ?, {column} = ? "
            f"WHERE user_id = ? AND {column} <= ?",
            (amount, now, uid, now - cooldown),
        )
        await self.conn.commit()
        if cur.rowcount > 0:
            return True, now + cooldown
        async with self.conn.execute(f"SELECT {column} FROM users WHERE user_id = ?", (uid,)) as c:
            row = await c.fetchone()
        return False, row[0] + cooldown

    async def leaderboard(self, limit: int = 10):
        async with self.conn.execute(
            "SELECT user_id, balance FROM users ORDER BY balance DESC LIMIT ?", (limit,)
        ) as c:
            return await c.fetchall()

    # ---------- 多人遊戲押金（機器人重啟時會自動退款）----------
    async def stake_add(self, uid: int, amount: int):
        await self.conn.execute(
            "INSERT INTO pending_stakes (user_id, amount) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET amount = excluded.amount",
            (uid, amount),
        )
        await self.conn.commit()

    async def stake_remove(self, uid: int):
        await self.conn.execute("DELETE FROM pending_stakes WHERE user_id = ?", (uid,))
        await self.conn.commit()

    async def refund_stale_stakes(self) -> int:
        async with self.conn.execute("SELECT user_id, amount FROM pending_stakes") as c:
            rows = await c.fetchall()
        for uid, amount in rows:
            await self.add_balance(uid, amount)
            await self.stake_remove(uid)
        return len(rows)

    # ---------- 管理員名單 ----------
    async def add_admin(self, uid: int):
        await self.conn.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (uid,))
        await self.conn.commit()

    async def remove_admin(self, uid: int):
        await self.conn.execute("DELETE FROM admins WHERE user_id = ?", (uid,))
        await self.conn.commit()

    async def is_admin(self, uid: int) -> bool:
        async with self.conn.execute("SELECT 1 FROM admins WHERE user_id = ?", (uid,)) as c:
            return await c.fetchone() is not None

    async def list_admins(self):
        async with self.conn.execute("SELECT user_id FROM admins") as c:
            return [r[0] for r in await c.fetchall()]

    # ---------- 語音 ----------
    async def set_voice_channel(self, guild_id: int, channel_id: int):
        await self.conn.execute(
            "INSERT INTO voice_channels (guild_id, channel_id) VALUES (?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET channel_id = excluded.channel_id",
            (guild_id, channel_id),
        )
        await self.conn.commit()

    async def remove_voice_channel(self, guild_id: int):
        await self.conn.execute("DELETE FROM voice_channels WHERE guild_id = ?", (guild_id,))
        await self.conn.commit()

    async def get_voice_channels(self):
        async with self.conn.execute("SELECT guild_id, channel_id FROM voice_channels") as c:
            return await c.fetchall()

    async def add_voice_seconds(self, guild_id: int, seconds: int):
        await self.conn.execute(
            "INSERT INTO voice_stats (guild_id, seconds) VALUES (?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET seconds = seconds + excluded.seconds",
            (guild_id, seconds),
        )
        await self.conn.commit()

    async def get_voice_seconds(self, guild_id: int) -> int:
        async with self.conn.execute("SELECT seconds FROM voice_stats WHERE guild_id = ?", (guild_id,)) as c:
            row = await c.fetchone()
        return row[0] if row else 0


# =====================================================
# Bot 本體
# =====================================================
class EconomyBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()  # 不需要任何特權 Intent
        super().__init__(command_prefix="!", intents=intents)
        self.db = Database(DB_PATH)
        self.start_time = time.time()
        self.active_hilo: set[int] = set()
        self.joker_games: dict[int, "JokerGame"] = {}    # 頻道 ID → 牌局
        self.joker_players: dict[int, "JokerGame"] = {}  # 玩家 ID → 牌局

    async def setup_hook(self):
        existed = os.path.exists(DB_PATH)
        await self.db.connect()
        ok_db, db_text = db_status()
        print(f"💾 資料庫：{DB_PATH}（{'沿用既有檔案' if existed else '新建檔案'}）｜{db_text}")
        print(f"🎁 領錢設定：每日 {DAILY_AMOUNT:,}／每小時 {HOURLY_AMOUNT:,}／新玩家起始 {START_BALANCE:,}")
        refunded = await self.db.refund_stale_stakes()  # 上次重啟時還沒結算的多人牌局，全額退款
        if refunded:
            print(f"♻️ 已退還 {refunded} 筆未結算的牌局下注")
        await self.add_cog(General(self))
        await self.add_cog(Economy(self))
        await self.add_cog(HiloCog(self))
        await self.add_cog(JokerCog(self))
        await self.add_cog(VoiceHang(self))
        await self.add_cog(AdminCog(self))
        self.tree.on_error = self.on_tree_error
        await self.tree.sync()  # 啟動時自動同步斜線指令

    async def on_ready(self):
        print(f"✅ 已登入：{self.user}（ID: {self.user.id}），在 {len(self.guilds)} 個伺服器")

    async def close(self):
        await self.db.close()
        await super().close()

    async def on_tree_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.CheckFailure):
            msg = str(error) or "❌ 你沒有權限使用這個指令"
        else:
            traceback.print_exception(type(error), error, error.__traceback__)
            msg = "⚠️ 發生錯誤，請稍後再試"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except discord.HTTPException:
            pass


# =====================================================
# 一般：/ping
# =====================================================
def format_duration(seconds: float) -> str:
    seconds = int(seconds)
    d, rem = divmod(seconds, DAY)
    h, rem = divmod(rem, HOUR)
    m, s = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d}天")
    if h or d:
        parts.append(f"{h}小時")
    parts.append(f"{m}分")
    if not d:
        parts.append(f"{s}秒")
    return " ".join(parts)


class General(commands.Cog):
    def __init__(self, bot: EconomyBot):
        self.bot = bot

    @app_commands.command(name="ping", description="查看機器人狀態與延遲")
    async def ping(self, interaction: discord.Interaction):
        t0 = time.perf_counter()
        await interaction.response.send_message("🏓 測量中…")
        api_ms = (time.perf_counter() - t0) * 1000
        ws_ms = self.bot.latency * 1000

        embed = discord.Embed(title="🏓 Pong!", color=discord.Color.green())
        embed.add_field(name="WebSocket 延遲", value=f"{ws_ms:.0f} ms")
        embed.add_field(name="API 回應時間", value=f"{api_ms:.0f} ms")
        embed.add_field(name="運行時間", value=format_duration(time.time() - self.bot.start_time))
        embed.add_field(name="伺服器數量", value=str(len(self.bot.guilds)))
        if resource is not None:
            mem_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
            embed.add_field(name="記憶體使用", value=f"{mem_mb:.0f} MB")
        embed.add_field(name="版本", value=f"Python {platform.python_version()}\ndiscord.py {discord.__version__}")
        embed.add_field(name="🎁 領錢設定", value=f"每日 {fmt(DAILY_AMOUNT)}\n每小時 {fmt(HOURLY_AMOUNT)}")
        ok_db, db_text = db_status()
        embed.add_field(name="💾 資料庫", value=db_text, inline=False)
        if not ok_db:
            embed.color = discord.Color.orange()
        await interaction.edit_original_response(content=None, embed=embed)


# =====================================================
# 金錢系統
# =====================================================
class Economy(commands.Cog):
    def __init__(self, bot: EconomyBot):
        self.bot = bot

    @app_commands.command(name="balance", description="查看餘額")
    @app_commands.describe(member="要查看的人（不填就是自己）")
    async def balance(self, interaction: discord.Interaction, member: Optional[discord.User] = None):
        target = member or interaction.user
        bal = await self.bot.db.get_balance(target.id)
        embed = discord.Embed(
            description=f"💰 **{target.display_name}** 的餘額：**{fmt(bal)}**",
            color=discord.Color.gold(),
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="daily", description="領取每日獎勵")
    async def daily(self, interaction: discord.Interaction):
        ok, next_ts = await self.bot.db.claim(interaction.user.id, "last_daily", DAY, DAILY_AMOUNT)
        if ok:
            bal = await self.bot.db.get_balance(interaction.user.id)
            await interaction.response.send_message(
                f"🎁 領取成功！獲得 **{fmt(DAILY_AMOUNT)}**，目前餘額 **{fmt(bal)}**"
            )
        else:
            await interaction.response.send_message(
                f"⏳ 你今天已經領過了，下次可領：<t:{int(next_ts)}:R>", ephemeral=True
            )

    @app_commands.command(name="hourly", description="領取每小時獎勵")
    async def hourly(self, interaction: discord.Interaction):
        ok, next_ts = await self.bot.db.claim(interaction.user.id, "last_hourly", HOUR, HOURLY_AMOUNT)
        if ok:
            bal = await self.bot.db.get_balance(interaction.user.id)
            await interaction.response.send_message(
                f"⏰ 領取成功！獲得 **{fmt(HOURLY_AMOUNT)}**，目前餘額 **{fmt(bal)}**"
            )
        else:
            await interaction.response.send_message(
                f"⏳ 還沒到時間，下次可領：<t:{int(next_ts)}:R>", ephemeral=True
            )

    @app_commands.command(name="pay", description="轉帳給其他人")
    @app_commands.describe(member="收款人", amount="金額")
    async def pay(self, interaction: discord.Interaction, member: discord.User, amount: app_commands.Range[int, 1]):
        if member.bot or member.id == interaction.user.id:
            return await interaction.response.send_message("❌ 不能轉給自己或機器人", ephemeral=True)
        if not await self.bot.db.try_spend(interaction.user.id, amount):
            return await interaction.response.send_message("❌ 餘額不足", ephemeral=True)
        await self.bot.db.add_balance(member.id, amount)
        await interaction.response.send_message(f"💸 {interaction.user.mention} 轉了 **{fmt(amount)}** 給 {member.mention}")

    @app_commands.command(name="leaderboard", description="財富排行榜")
    async def leaderboard(self, interaction: discord.Interaction):
        rows = await self.bot.db.leaderboard(10)
        if not rows:
            return await interaction.response.send_message("目前還沒有人上榜")
        medals = ["🥇", "🥈", "🥉"]
        lines = []
        for i, (uid, bal) in enumerate(rows):
            prefix = medals[i] if i < 3 else f"`{i + 1}.`"
            lines.append(f"{prefix} <@{uid}> — **{fmt(bal)}**")
        embed = discord.Embed(title="🏆 財富排行榜", description="\n".join(lines), color=discord.Color.gold())
        await interaction.response.send_message(embed=embed)

    # ---------- 管理員 ----------
    @app_commands.command(name="give", description="【管理員】贈與金錢給某人")
    @app_commands.describe(member="對象", amount="金額")
    @admin_only()
    async def give(self, interaction: discord.Interaction, member: discord.User, amount: app_commands.Range[int, 1]):
        bal = await self.bot.db.add_balance(member.id, amount)
        await interaction.response.send_message(
            f"🎁 管理員 {interaction.user.mention} 贈與 {member.mention} **{fmt(amount)}**\n對方目前餘額：**{fmt(bal)}**"
        )

    @app_commands.command(name="take", description="【管理員】扣除某人的金錢")
    @app_commands.describe(member="對象", amount="金額")
    @admin_only()
    async def take(self, interaction: discord.Interaction, member: discord.User, amount: app_commands.Range[int, 1]):
        bal = await self.bot.db.take_balance(member.id, amount)
        await interaction.response.send_message(
            f"🧾 已扣除 {member.mention} **{fmt(amount)}**，對方目前餘額：**{fmt(bal)}**"
        )


# =====================================================
# Hilo 高低牌（圖片牌桌 + 按鈕介面）
# =====================================================
# 牌的大小：2 最小 … 10、J、Q、K，A 最大（內部用 1~13 比大小）
RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]
SUITS = ["♠", "♥", "♦", "♣"]
SUIT_EMOJI = {"♠": "♠️", "♥": "♥️", "♦": "♦️", "♣": "♣️"}


def draw_card() -> tuple[int, str]:
    return random.randint(1, 13), random.choice(SUITS)


def card_str(rank: int, suit: str) -> str:
    """一行文字版（牌路用）"""
    return f"{SUIT_EMOJI[suit]}{RANKS[rank - 1]}"


def bust_chance(count: int, streak: int) -> float:
    """這一步的爆牌率：基礎 + 越安全的那邊越高 + 連勝越多越高。"""
    b = BUST_CHANCE + BUST_HOT * count / 13 + BUST_STREAK * streak
    return min(b, BUST_MAX, 0.95 - LUCKY_CHANCE)


def win_prob(count: int, streak: int) -> float:
    """實際勝率 = 幸運命中率 + 正常抽牌的比例 × 牌面機率。count 是「猜中」的點數種類（共 13 種）。"""
    return LUCKY_CHANCE + (1 - bust_chance(count, streak) - LUCKY_CHANCE) * count / 13


def cold_bonus(count: int, streak: int) -> float:
    """冷門加碼倍數：猜的那邊牌越少（越冷門）加碼越多，連勝越多加碼越高（連勝 3 次達上限）。"""
    coldness = max(0.0, 1 - 2 * count / 13)
    ramp = min(1.0, 0.4 + 0.2 * streak)
    return 1 + COLD_BONUS * coldness * ramp


def step_multiplier(count: int, streak: int) -> float:
    """這一步猜對的倍率：勝率越低倍率越高，再乘上冷門加碼。"""
    return HOUSE_FACTOR / win_prob(count, streak) * cold_bonus(count, streak)


def side_text(count: int, streak: int) -> str:
    """按鈕 / 機率區塊用的文字：倍率 + 冷門加碼"""
    text = f"x{step_multiplier(count, streak):.2f}"
    bonus = cold_bonus(count, streak)
    if bonus > 1.005:
        text += f" 🔥+{(bonus - 1) * 100:.0f}%"
    return text


def prob_bar(p: float, width: int = 10) -> str:
    filled = round(p * width)
    return "█" * filled + "░" * (width - filled)


def prob_line(label: str, p: float, tail: str) -> str:
    return f"{label}  {prob_bar(p)} {p * 100:5.1f}%  {tail}"


# ---------- 牌桌圖片（Pillow 繪製）----------
IMG_W, IMG_H = 640, 300
SS = 2  # 超取樣倍率，讓邊緣更平滑

_FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]
_font_cache: dict = {}


def _font(size: int):
    size = max(8, int(size))
    if size in _font_cache:
        return _font_cache[size]
    font = None
    for p in _FONT_PATHS:
        if os.path.exists(p):
            try:
                font = ImageFont.truetype(p, size)
                break
            except OSError:
                pass
    if font is None:
        try:
            font = ImageFont.load_default(size=size)  # Pillow >= 10.1
        except TypeError:
            font = ImageFont.load_default()
    _font_cache[size] = font
    return font


def _draw_suit(d, suit: str, cx: float, cy: float, s: float, color):
    """在 (cx, cy) 畫出大小約 s 的花色圖案。"""
    if suit == "♦":
        d.polygon([(cx, cy - s * 0.62), (cx + s * 0.42, cy), (cx, cy + s * 0.62), (cx - s * 0.42, cy)], fill=color)
    elif suit == "♥":
        r = s * 0.27
        cy = cy - 0.15 * r
        d.ellipse([cx - 2 * r, cy - 1.55 * r, cx, cy + 0.45 * r], fill=color)
        d.ellipse([cx, cy - 1.55 * r, cx + 2 * r, cy + 0.45 * r], fill=color)
        d.polygon([(cx - 1.93 * r, cy - 0.25 * r), (cx + 1.93 * r, cy - 0.25 * r), (cx, cy + 1.95 * r)], fill=color)
    elif suit == "♠":
        r = s * 0.27
        cy = cy - 0.1 * r
        d.ellipse([cx - 2 * r, cy - 0.45 * r, cx, cy + 1.55 * r], fill=color)
        d.ellipse([cx, cy - 0.45 * r, cx + 2 * r, cy + 1.55 * r], fill=color)
        d.polygon([(cx, cy - 1.95 * r), (cx - 1.93 * r, cy + 0.25 * r), (cx + 1.93 * r, cy + 0.25 * r)], fill=color)
        d.polygon([(cx - 0.7 * r, cy + 2.05 * r), (cx + 0.7 * r, cy + 2.05 * r), (cx, cy + 0.6 * r)], fill=color)
        d.rectangle([cx - 0.35 * r, cy - 0.1 * r, cx + 0.35 * r, cy + 1.2 * r], fill=color)
    else:  # ♣
        r = s * 0.23
        cy = cy - 0.2 * r
        for x, y in [(cx, cy - 1.0 * r), (cx - 1.15 * r, cy + 0.6 * r), (cx + 1.15 * r, cy + 0.6 * r)]:
            d.ellipse([x - r, y - r, x + r, y + r], fill=color)
        d.ellipse([cx - 0.7 * r, cy - 0.3 * r, cx + 0.7 * r, cy + 1.1 * r], fill=color)
        d.polygon([(cx - 0.7 * r, cy + 2.1 * r), (cx + 0.7 * r, cy + 2.1 * r), (cx, cy + 0.5 * r)], fill=color)


_STATE_RGB = {
    "play": (255, 214, 102),
    "win": (87, 242, 135),
    "lose": (237, 66, 69),
    "cash": (255, 200, 60),
    "timeout": (160, 165, 175),
}


def _paste_card(canvas, x, y, scale, rank, suit, face_up=True, dim=False, ring=None, badge=None):
    u = scale * SS
    w, h = int(150 * u), int(210 * u)
    x, y = int(x), int(y)
    size = canvas.size

    # 陰影
    shadow = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        [x + 3 * u, y + 7 * u, x + w + 3 * u, y + h + 7 * u], radius=14 * u, fill=(0, 0, 0, 120)
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(6 * u))
    canvas.alpha_composite(shadow)

    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    if face_up and rank == 0:
        _draw_joker_face(d, x, y, w, h, u)
    elif face_up:
        d.rounded_rectangle([x, y, x + w, y + h], radius=14 * u, fill=(251, 251, 248, 255),
                            outline=(205, 205, 198, 255), width=max(1, int(1.5 * u)))
        color = (200, 30, 48, 255) if suit in "♥♦" else (28, 28, 36, 255)
        label = RANKS[rank - 1]

        # 左上角（右下角用旋轉 180 度的同一張）
        corner = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        cd = ImageDraw.Draw(corner)
        ccx = 25 * u
        cd.text((ccx, 10 * u), label, font=_font(30 * u), fill=color, anchor="mt")
        _draw_suit(cd, suit, ccx, 62 * u, 24 * u, color)
        layer.alpha_composite(corner, (x, y))
        layer.alpha_composite(corner.rotate(180), (x, y))

        # 中央大花色
        _draw_suit(d, suit, x + w / 2, y + h / 2, 78 * u, color)
    else:
        d.rounded_rectangle([x, y, x + w, y + h], radius=14 * u, fill=(44, 62, 140, 255),
                            outline=(235, 240, 255, 255), width=max(1, int(2.5 * u)))
        d.rounded_rectangle([x + 9 * u, y + 9 * u, x + w - 9 * u, y + h - 9 * u], radius=9 * u,
                            outline=(150, 170, 255, 255), width=max(1, int(1.5 * u)))
        # 菱格底紋
        step = 22 * u
        for i in range(-12, 13):
            off = i * step
            d.line([(x + w / 2 + off - h / 2, y + h - 12 * u), (x + w / 2 + off + h / 2, y + 12 * u)],
                   fill=(96, 118, 210, 90), width=max(1, int(1.2 * u)))
            d.line([(x + w / 2 + off + h / 2, y + h - 12 * u), (x + w / 2 + off - h / 2, y + 12 * u)],
                   fill=(96, 118, 210, 90), width=max(1, int(1.2 * u)))
        # 把超出內框的線條蓋回去
        mask = Image.new("L", size, 0)
        ImageDraw.Draw(mask).rounded_rectangle([x + 9 * u, y + 9 * u, x + w - 9 * u, y + h - 9 * u], radius=9 * u, fill=255)
        base = Image.new("RGBA", size, (0, 0, 0, 0))
        ImageDraw.Draw(base).rounded_rectangle([x, y, x + w, y + h], radius=14 * u, fill=(44, 62, 140, 255))
        pattern = Image.composite(layer, Image.new("RGBA", size, (0, 0, 0, 0)), mask)
        layer = Image.alpha_composite(base, pattern)
        d = ImageDraw.Draw(layer)
        d.rounded_rectangle([x, y, x + w, y + h], radius=14 * u, outline=(235, 240, 255, 255), width=max(1, int(2.5 * u)))
        d.rounded_rectangle([x + 9 * u, y + 9 * u, x + w - 9 * u, y + h - 9 * u], radius=9 * u,
                            outline=(150, 170, 255, 255), width=max(1, int(1.5 * u)))
        d.ellipse([x + w / 2 - 34 * u, y + h / 2 - 34 * u, x + w / 2 + 34 * u, y + h / 2 + 34 * u],
                  fill=(30, 44, 105, 255), outline=(150, 170, 255, 255), width=max(1, int(2 * u)))
        if badge is None:
            d.text((x + w / 2, y + h / 2 + 2 * u), "?", font=_font(52 * u), fill=(235, 240, 255, 255), anchor="mm")
        else:  # 抽牌用的號碼徽章（放在左上角，疊牌時也看得到）
            bx, by, br = x + 24 * u, y + 28 * u, 19 * u
            d.ellipse([bx - br, by - br, bx + br, by + br], fill=(255, 214, 102, 255), outline=(60, 45, 10, 255),
                      width=max(1, int(1.5 * u)))
            d.text((bx, by + 1 * u), str(badge), font=_font(26 * u), fill=(40, 30, 5, 255), anchor="mm")

    if dim:
        veil = Image.new("RGBA", size, (0, 0, 0, 0))
        ImageDraw.Draw(veil).rounded_rectangle([x, y, x + w, y + h], radius=14 * u, fill=(0, 0, 0, 105))
        layer.alpha_composite(veil)
    if ring:
        ImageDraw.Draw(layer).rounded_rectangle(
            [x - 2 * u, y - 2 * u, x + w + 2 * u, y + h + 2 * u], radius=16 * u,
            outline=ring + (255,), width=max(2, int(4 * u)))

    canvas.alpha_composite(layer)


def render_table(prev, cur, multiplier: float, state: str = "play") -> bytes:
    if Image is None:
        raise RuntimeError("Pillow 未安裝，無法產生牌桌圖片")
    W, H = IMG_W * SS, IMG_H * SS
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    d = ImageDraw.Draw(canvas)

    # 綠色牌桌漸層
    for yy in range(H):
        t = yy / H
        d.line([(0, yy), (W, yy)], fill=(int(24 - 12 * t), int(104 - 50 * t), int(72 - 32 * t), 255))
    # 中央柔光
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([W * 0.15, H * 0.1, W * 0.85, H * 1.0], fill=(255, 255, 255, 26))
    canvas.alpha_composite(glow.filter(ImageFilter.GaussianBlur(40 * SS)))
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    d.rounded_rectangle([6 * SS, 6 * SS, W - 6 * SS, H - 6 * SS], radius=18 * SS,
                        outline=(255, 255, 255, 46), width=2 * SS)

    # 左上品牌、右上倍率
    d.text((22 * SS, 18 * SS), "HILO", font=_font(22 * SS), fill=(255, 255, 255, 150), anchor="lt")
    tag = f"x{multiplier:.2f}"
    f = _font(24 * SS)
    tw = d.textlength(tag, font=f)
    pad = 12 * SS
    x1 = W - 22 * SS
    d.rounded_rectangle([x1 - tw - 2 * pad, 12 * SS, x1, 12 * SS + 36 * SS], radius=18 * SS, fill=(0, 0, 0, 120))
    d.text((x1 - pad, 12 * SS + 18 * SS), tag, font=f, fill=(255, 214, 102, 255), anchor="rm")
    canvas.alpha_composite(overlay)
    arrows = []

    # 排版：[上一張] → [現在] → [下一張?]
    gap = 40
    slots = []
    if prev:
        slots.append(("prev", 0.8))
    slots.append(("cur", 1.0))
    if state in ("play", "win"):
        slots.append(("next", 0.8))
    total = sum(150 * s for _, s in slots) + gap * (len(slots) - 1)
    x = (IMG_W - total) / 2
    cy = IMG_H / 2 + 12

    ring = _STATE_RGB.get(state, _STATE_RGB["play"])
    for i, (kind, s) in enumerate(slots):
        cw, ch = 150 * s, 210 * s
        px, py = x * SS, (cy - ch / 2) * SS
        if kind == "prev":
            _paste_card(canvas, px, py, s, prev[0], prev[1], dim=True)
        elif kind == "cur":
            _paste_card(canvas, px, py, s, cur[0], cur[1], ring=ring)
        else:
            _paste_card(canvas, px, py, s, 0, "♠", face_up=False)
        x += cw
        if i < len(slots) - 1:  # 箭頭
            ax, ay = (x + gap / 2) * SS, cy * SS
            arrows.append((ax, ay))
            x += gap

    arrow_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ad = ImageDraw.Draw(arrow_layer)
    for ax, ay in arrows:
        ad.line([(ax - 6 * SS, ay - 12 * SS), (ax + 6 * SS, ay), (ax - 6 * SS, ay + 12 * SS)],
                fill=(255, 255, 255, 170), width=4 * SS, joint="curve")
    canvas.alpha_composite(arrow_layer)

    out = canvas.convert("RGB").resize((IMG_W, IMG_H), Image.LANCZOS)  # 輸出不透明圖片，深淺色主題都一樣
    buf = BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()



def _star_points(cx: float, cy: float, big: float, small: float):
    pts = []
    for k in range(10):
        ang = math.radians(-90 + k * 36)
        rad = big if k % 2 == 0 else small
        pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
    return pts


def _draw_joker_face(d, x, y, w, h, u):
    """鬼牌牌面"""
    d.rounded_rectangle([x, y, x + w, y + h], radius=14 * u, fill=(252, 246, 255, 255),
                        outline=(150, 92, 205, 255), width=max(1, int(2 * u)))
    d.rounded_rectangle([x + 8 * u, y + 8 * u, x + w - 8 * u, y + h - 8 * u], radius=9 * u,
                        outline=(190, 150, 230, 255), width=max(1, int(1.5 * u)))
    cx, cy = x + w / 2, y + h / 2 - 10 * u
    d.polygon(_star_points(cx, cy, 52 * u, 22 * u), fill=(150, 70, 205, 255))
    d.polygon(_star_points(cx, cy, 30 * u, 13 * u), fill=(255, 205, 70, 255))
    d.text((x + w / 2, y + h - 30 * u), "JOKER", font=_font(21 * u), fill=(140, 60, 190, 255), anchor="mm")
    d.text((x + 22 * u, y + 24 * u), "J", font=_font(26 * u), fill=(140, 60, 190, 255), anchor="mm")


def _felt(width: int, height: int):
    """綠色牌桌背景（已放大 SS 倍）"""
    W, H = width * SS, height * SS
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    d = ImageDraw.Draw(canvas)
    for yy in range(H):
        t = yy / H
        d.line([(0, yy), (W, yy)], fill=(int(24 - 12 * t), int(104 - 50 * t), int(72 - 32 * t), 255))
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse([W * 0.1, H * 0.05, W * 0.9, H * 1.0], fill=(255, 255, 255, 26))
    canvas.alpha_composite(glow.filter(ImageFilter.GaussianBlur(40 * SS)))
    border = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(border).rounded_rectangle([6 * SS, 6 * SS, W - 6 * SS, H - 6 * SS], radius=18 * SS,
                                             outline=(255, 255, 255, 46), width=2 * SS)
    canvas.alpha_composite(border)
    return canvas


def _to_png(canvas, width: int, height: int) -> bytes:
    out = canvas.convert("RGB").resize((width, height), Image.LANCZOS)
    buf = BytesIO()
    out.save(buf, format="PNG")
    return buf.getvalue()


def _fan_rows(n: int, per_row: int = 12):
    """牌太多時分成多排，每排最多 per_row 張。回傳 [(起, 迄), ...]"""
    rows = max(1, math.ceil(n / per_row))
    size = math.ceil(n / rows)
    return [(i * size, min(n, (i + 1) * size)) for i in range(rows)]


def render_backs(n: int) -> bytes:
    """被抽牌的人的手牌（牌背朝上、標上號碼，對應下面的按鈕 / 選單）"""
    if Image is None:
        raise RuntimeError("Pillow 未安裝，無法產生牌桌圖片")
    n = max(1, n)
    groups = _fan_rows(n)
    W = 640
    scale = 0.8 if len(groups) == 1 else 0.7
    cw, ch = 150 * scale, 210 * scale
    row_gap = ch * 0.66
    H = int(max(224, 40 + ch + (len(groups) - 1) * row_gap))
    canvas = _felt(W, H)
    y_start = (H - (ch + (len(groups) - 1) * row_gap)) / 2
    for r, (a, b) in enumerate(groups):
        cnt = b - a
        step = 0 if cnt == 1 else min(cw + 14, (W - 48 - cw) / (cnt - 1))
        x0 = (W - (cw + step * (cnt - 1))) / 2
        for k in range(cnt):
            _paste_card(canvas, (x0 + k * step) * SS, (y_start + r * row_gap) * SS, scale, 0, "♠",
                        face_up=False, badge=a + k + 1)
    return _to_png(canvas, W, H)


def render_hand(cards) -> bytes:
    """自己的手牌（正面朝上，鬼牌會有金色外框；超過 12 張會分成多排）"""
    if Image is None:
        raise RuntimeError("Pillow 未安裝，無法產生牌桌圖片")
    n = max(1, len(cards))
    groups = _fan_rows(n)
    scale = 0.72 if len(groups) == 1 else 0.66
    cw, ch = 150 * scale, 210 * scale
    step = 0 if n == 1 else 50
    widest = max(b - a for a, b in groups)
    row_gap = ch * 0.66
    W = int(max(360, 48 + cw + step * (widest - 1)))
    H = int(60 + ch + (len(groups) - 1) * row_gap)
    canvas = _felt(W, H)
    for r, (a, b) in enumerate(groups):
        for k, (rank, suit) in enumerate(cards[a:b]):
            _paste_card(canvas, (24 + k * step) * SS, (30 + r * row_gap) * SS, scale, rank, suit,
                        ring=(255, 214, 102) if rank == 0 else None)
    return _to_png(canvas, W, H)


STATE_COLORS = {
    "play": discord.Color.blurple(),
    "win": discord.Color.green(),
    "lose": discord.Color.red(),
    "cash": discord.Color.gold(),
    "timeout": discord.Color.light_grey(),
}


class HiloView(discord.ui.View):
    def __init__(self, bot: EconomyBot, owner: discord.abc.User, bet: int):
        super().__init__(timeout=120)
        self.bot = bot
        self.owner = owner
        self.bet = bet
        self.message: Optional[discord.Message] = None
        self.finished = False
        self.state = "play"

        self.rank, self.suit = draw_card()
        self.prev: Optional[tuple[int, str]] = None
        self.multiplier = 1.0
        self.streak = 0
        self.history = [card_str(self.rank, self.suit)]
        self.note = (
            "猜下一張牌比現在的 **更高** 還是 **更低**？\n"
            "💥 越安全的那邊越容易爆牌，連勝越多爆牌率越高\n"
            f"🍀 幸運命中 {LUCKY_CHANCE * 100:.0f}%　🔥 冷門加碼最高 +{COLD_BONUS * 100:.0f}%　🟰 同點算輸\n"
            "🃏 **A 最大** → K → Q → J → 10 … → **2 最小**"
        )
        self.refresh_buttons()

    @property
    def payout(self) -> int:
        return int(self.bet * self.multiplier)

    # ---------- 畫面 ----------
    def refresh_buttons(self):
        higher_count = 13 - self.rank
        lower_count = self.rank - 1

        self.higher.disabled = self.finished or higher_count == 0
        self.higher.label = (
            f"更高 {win_prob(higher_count, self.streak) * 100:.0f}% · {side_text(higher_count, self.streak)}"
            if higher_count else "更高 · 不可選"
        )

        self.lower.disabled = self.finished or lower_count == 0
        self.lower.label = (
            f"更低 {win_prob(lower_count, self.streak) * 100:.0f}% · {side_text(lower_count, self.streak)}"
            if lower_count else "更低 · 不可選"
        )

        self.cashout.disabled = self.finished or self.streak == 0
        self.cashout.label = f"提現 {self.payout:,}" if self.streak else "提現（先猜一次）"

    def make_embed(self) -> discord.Embed:
        higher_count = 13 - self.rank
        lower_count = self.rank - 1

        embed = discord.Embed(description=self.note, color=STATE_COLORS[self.state])
        embed.set_author(name=f"{self.owner.display_name} 的 Hilo 牌桌", icon_url=self.owner.display_avatar.url)
        embed.add_field(name="💵 下注", value=f"**{fmt(self.bet)}**")
        embed.add_field(name="✖️ 倍率", value=f"**x{self.multiplier:.2f}**")
        embed.add_field(name="💰 可提現", value=f"**{fmt(self.payout)}**")

        if not self.finished:
            lines = []
            for label, cnt in (("▲ 更高", higher_count), ("▼ 更低", lower_count)):
                if cnt:
                    lines.append(prob_line(label, win_prob(cnt, self.streak), side_text(cnt, self.streak)))
                    lines.append(f"       💥 爆牌 {bust_chance(cnt, self.streak) * 100:.0f}%")
                else:
                    lines.append(prob_line(label, 0.0, "不可選"))
            lines.append(f"🍀 幸運命中 {LUCKY_CHANCE * 100:.0f}% · 🟰 同點算輸")
            odds = "\n".join(lines)
            embed.add_field(name="📊 下一張的勝率（已含爆牌與幸運）", value=f"```\n{odds}\n```", inline=False)

        embed.set_image(url="attachment://hilo.png")
        path = " → ".join(self.history[-6:])
        embed.set_footer(text=f"🔥 連勝 {self.streak}　🎴 {path}")
        return embed

    async def render(self) -> tuple[discord.Embed, discord.File]:
        embed = self.make_embed()
        data = await asyncio.to_thread(
            render_table, self.prev, (self.rank, self.suit), self.multiplier, self.state
        )
        return embed, discord.File(BytesIO(data), filename="hilo.png")

    def next_view(self) -> discord.ui.View:
        """遊戲結束後畫面下方要放的按鈕：輸掉或提現後可以「同樣賭注再來一局」。"""
        if self.finished and self.state in ("lose", "cash"):
            return RematchView(self.bot, self.owner, self.bet)
        return self

    def end_game(self, state: str):
        self.finished = True
        self.state = state
        self.bot.active_hilo.discard(self.owner.id)
        self.refresh_buttons()
        self.stop()

    # ---------- 互動 ----------
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner.id:
            await interaction.response.send_message("❌ 這不是你的遊戲，用 `/hilo` 開一局吧！", ephemeral=True)
            return False
        return True

    async def guess(self, interaction: discord.Interaction, direction: str):
        if self.finished:
            return await interaction.response.defer()

        old = self.rank
        self.prev = (self.rank, self.suit)
        count = (13 - old) if direction == "high" else (old - 1)

        # 爆牌：不管猜哪邊，都會抽到「猜錯」的牌（爆牌率依「猜的那邊」與「連勝數」而定）
        # 幸運：不管猜的那邊機率多小，都會抽到「猜對」的牌
        streak = self.streak
        bust = bust_chance(count, streak)
        roll = random.random()
        busted = roll < bust
        lucky = (not busted) and roll < bust + LUCKY_CHANCE
        if busted:
            new_rank = random.randint(1, old) if direction == "high" else random.randint(old, 13)
            new_suit = random.choice(SUITS)
        elif lucky:
            new_rank = random.randint(old + 1, 13) if direction == "high" else random.randint(1, old - 1)
            new_suit = random.choice(SUITS)
        else:
            new_rank, new_suit = draw_card()

        self.rank, self.suit = new_rank, new_suit
        self.history.append(card_str(new_rank, new_suit))

        won = (new_rank > old) if direction == "high" else (new_rank < old)
        if won:
            self.multiplier *= step_multiplier(count, streak)
            self.streak += 1
            self.state = "win"
            head = "🍀 **幸運命中！**" if lucky else "✅ **猜對了！**"
            bonus = cold_bonus(count, streak)
            if bonus > 1.005:
                head += f" 🔥 **冷門加碼 +{(bonus - 1) * 100:.0f}%**"
            self.note = f"{head}\n可提現 **{fmt(self.payout)}**，要繼續還是收手？"
        else:
            if busted:
                reason = f"💥 **爆牌！**（這一步爆牌率 {bust * 100:.0f}%）"
            elif new_rank == old:
                reason = "🟰 **數字一樣，同點算輸！**"
            else:
                reason = "❌ **猜錯了！**"
            self.end_game("lose")
            bal = await self.bot.db.get_balance(self.owner.id)
            self.note = f"{reason} 你輸掉了 **{fmt(self.bet)}**\n目前餘額：**{fmt(bal)}**"
        if won:
            self.refresh_buttons()

        embed, file = await self.render()
        view = self.next_view()
        await interaction.response.edit_message(embed=embed, attachments=[file], view=view)
        if isinstance(view, RematchView):
            view.message = interaction.message

    @discord.ui.button(label="更高", emoji="🔼", style=discord.ButtonStyle.primary, row=0)
    async def higher(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.guess(interaction, "high")

    @discord.ui.button(label="更低", emoji="🔽", style=discord.ButtonStyle.danger, row=0)
    async def lower(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.guess(interaction, "low")

    @discord.ui.button(label="提現", emoji="💰", style=discord.ButtonStyle.success, row=1)
    async def cashout(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.finished:
            return await interaction.response.defer()
        payout = self.payout
        self.end_game("cash")  # 先標記結束，避免連點重複領錢
        bal = await self.bot.db.add_balance(self.owner.id, payout)
        self.note = f"💰 **提現成功！** 獲得 **{fmt(payout)}**（淨賺 {fmt(payout - self.bet)}）\n目前餘額：**{fmt(bal)}**"
        embed, file = await self.render()
        view = self.next_view()
        await interaction.response.edit_message(embed=embed, attachments=[file], view=view)
        if isinstance(view, RematchView):
            view.message = interaction.message

    async def on_timeout(self):
        if self.finished:
            return
        payout = self.payout  # 沒猜過就是退回本金；有連勝就是自動提現
        had_streak = self.streak > 0
        self.end_game("timeout")
        bal = await self.bot.db.add_balance(self.owner.id, payout)
        what = f"已自動提現 {fmt(payout)}" if had_streak else f"已退回賭注 {fmt(payout)}"
        self.note = f"⏰ **操作逾時，{what}**\n目前餘額：**{fmt(bal)}**"
        if self.message:
            try:
                embed, file = await self.render()
                await self.message.edit(embed=embed, attachments=[file], view=self)
            except discord.HTTPException:
                pass


class RematchView(discord.ui.View):
    """遊戲結束後的「再來一局」按鈕（沿用上一局的賭注）。"""

    def __init__(self, bot: EconomyBot, owner: discord.abc.User, bet: int):
        super().__init__(timeout=60)
        self.bot = bot
        self.owner = owner
        self.bet = bet
        self.used = False
        self.message: Optional[discord.Message] = None
        self.again.label = f"再來一局（{bet:,}）"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner.id:
            await interaction.response.send_message("❌ 這不是你的牌桌，用 `/hilo` 開一局吧！", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="再來一局", emoji="🔁", style=discord.ButtonStyle.primary)
    async def again(self, interaction: discord.Interaction, button: discord.ui.Button):
        uid = self.owner.id
        if self.used or uid in self.bot.active_hilo:
            return await interaction.response.send_message("❌ 你已經有一局進行中了", ephemeral=True)
        self.used = True  # 先標記，避免連點開出兩局

        if not await self.bot.db.try_spend(uid, self.bet):
            self.used = False
            bal = await self.bot.db.get_balance(uid)
            return await interaction.response.send_message(
                f"❌ 餘額不足！你只有 **{fmt(bal)}**，下注要 **{fmt(self.bet)}**（可用 `/daily`、`/hourly` 領錢）",
                ephemeral=True,
            )

        self.bot.active_hilo.add(uid)
        self.stop()
        game = HiloView(self.bot, self.owner, self.bet)
        try:
            embed, file = await game.render()
        except Exception:
            traceback.print_exc()
            self.bot.active_hilo.discard(uid)
            await self.bot.db.add_balance(uid, self.bet)
            return await interaction.response.send_message("⚠️ 牌桌產生失敗，已退回你的賭注", ephemeral=True)

        await interaction.response.edit_message(embed=embed, attachments=[file], view=game)
        game.message = interaction.message

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)  # 逾時就把按鈕收起來
            except discord.HTTPException:
                pass


class HiloCog(commands.Cog):
    def __init__(self, bot: EconomyBot):
        self.bot = bot

    @app_commands.command(name="hilo", description="玩 Hilo 高低牌，連續猜對倍率會越滾越高！")
    @app_commands.describe(bet="下注金額")
    async def hilo(self, interaction: discord.Interaction, bet: app_commands.Range[int, MIN_BET, MAX_BET]):
        if interaction.user.id in self.bot.active_hilo:
            return await interaction.response.send_message("❌ 你已經有一局進行中了", ephemeral=True)
        if not await self.bot.db.try_spend(interaction.user.id, bet):
            bal = await self.bot.db.get_balance(interaction.user.id)
            return await interaction.response.send_message(
                f"❌ 餘額不足！你只有 **{fmt(bal)}**（可用 `/daily`、`/hourly` 領錢）", ephemeral=True
            )

        self.bot.active_hilo.add(interaction.user.id)
        view = HiloView(self.bot, interaction.user, bet)
        try:
            embed, file = await view.render()
        except Exception:
            traceback.print_exc()
            self.bot.active_hilo.discard(interaction.user.id)
            await self.bot.db.add_balance(interaction.user.id, bet)
            return await interaction.response.send_message(
                "⚠️ 牌桌圖片產生失敗，已退回你的賭注（請管理員檢查 Railway Logs）", ephemeral=True
            )

        await interaction.response.send_message(embed=embed, file=file, view=view)
        view.message = await interaction.original_response()


# =====================================================
# 抽鬼牌（多人 + 電腦）
# =====================================================
JOKER_MIN_PLAYERS = max(2, int(os.getenv("JOKER_MIN_PLAYERS", "2")))
JOKER_MAX_PLAYERS = max(JOKER_MIN_PLAYERS, min(int(os.getenv("JOKER_MAX_PLAYERS", "6")), 8))
JOKER_TURN_SECONDS = max(10, int(os.getenv("JOKER_TURN_SECONDS", "45")))
JOKER_LOBBY_SECONDS = max(30, int(os.getenv("JOKER_LOBBY_SECONDS", "180")))

# 電腦等級：(名稱, 抽牌時感覺到鬼牌的機率)
# 盲抽沒有「選擇」可言，所以強度 = 抽牌時「直覺」避開鬼牌的機率；越強的電腦越容易讓你抱到鬼牌，
# 所以贏它的系統獎金也越高（見 JokerGame.system_bonus）。
BOT_LEVELS = {
    "easy": ("簡單", 0.00),
    "normal": ("一般", 0.30),
    "hard": ("困難", 0.60),
}
BOT_DELAY = (1.2, 2.4)  # 電腦出牌前的「思考」秒數

Card = tuple[int, str]  # (點數 1~13, 花色)；鬼牌是 (0, "J")
JOKER_CARD: Card = (0, "J")


def new_deck() -> list[Card]:
    deck = [(r, s) for r in range(1, 14) for s in SUITS] + [JOKER_CARD]
    random.shuffle(deck)
    return deck


def sort_hand(hand: list[Card]) -> list[Card]:
    return sorted(hand, key=lambda c: (c[0] == 0, c[0], c[1]))


def card_label(card: Card) -> str:
    return "🃏鬼牌" if card[0] == 0 else f"{SUIT_EMOJI[card[1]]}{RANKS[card[0] - 1]}"


def pair_key(card: Card):
    """同點數且同顏色（紅 ♥♦ / 黑 ♠♣）才算一對；鬼牌不能成對。"""
    if card[0] == 0:
        return None
    return (card[0], 0 if card[1] in "♠♣" else 1)


def discard_pairs(hand: list[Card]) -> tuple[list[Card], list[Card]]:
    """把手牌裡成對的牌丟掉。回傳 (剩下的牌, 被丟掉的牌)。"""
    by_key: dict = {}
    for c in hand:
        by_key.setdefault(pair_key(c), []).append(c)
    keep: list[Card] = []
    dropped: list[Card] = []
    for key, cards in by_key.items():
        if key is None:
            keep.extend(cards)
            continue
        pairs = len(cards) // 2
        dropped += cards[: pairs * 2]
        if len(cards) % 2:
            keep.append(cards[-1])
    return keep, dropped


def bot_pick_position(level: str, hand: list[Card]) -> int:
    """電腦抽牌：有機率『感覺』到鬼牌在哪，就避開它；其餘情況純隨機。"""
    sense = BOT_LEVELS[level][1]
    joker_idx = next((i for i, c in enumerate(hand) if c[0] == 0), None)
    if joker_idx is not None and len(hand) > 1 and random.random() < sense:
        return random.choice([i for i in range(len(hand)) if i != joker_idx])
    return random.randrange(len(hand))


class BotPlayer:
    def __init__(self, bid: int, level: str, number: int):
        self.id = bid
        self.level = level
        self.name = f"電腦{number}（{BOT_LEVELS[level][0]}）"
        self.display_name = self.name


class JokerGame:
    def __init__(self, bot: EconomyBot, channel, host: discord.abc.User, ante: int):
        self.bot = bot
        self.channel = channel
        self.host = host
        self.ante = ante
        self.players: dict[int, discord.abc.User] = {host.id: host}  # 真人（加入順序）
        self.bots: dict[int, BotPlayer] = {}                          # 電腦（id 為負數）
        self._bot_seq = 0
        self.order: list[int] = []
        self.hands: dict[int, list[Card]] = {}
        self.state = "lobby"  # lobby / playing / finished / cancelled
        self.message: Optional[discord.Message] = None
        self.lobby_view: Optional[discord.ui.View] = None
        self.view: Optional[discord.ui.View] = None
        self.lock = asyncio.Lock()
        self.cur = 0
        self.target: Optional[int] = None
        self.turn_id = 0
        self.timer: Optional[asyncio.Task] = None
        self.log: list[str] = []
        self.out: list[int] = []  # 脫身順序
        self.afk: dict[int, int] = {}
        self.hand_dm: dict[int, discord.Message] = {}
        self.dm_failed: set[int] = set()
        self._dm_locks: dict[int, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()

    # ---------- 座位 / 名稱 / 下注 ----------
    def seat_count(self) -> int:
        return len(self.players) + len(self.bots)

    def who(self, uid: int) -> str:
        return f"<@{uid}>" if uid > 0 else f"🤖**{self.bots[uid].name}**"

    @property
    def pot(self) -> int:
        """真人下注湊成的獎池（電腦不下注）"""
        return self.ante * len(self.players)

    def system_bonus(self) -> int:
        """單人挑戰電腦時，沒輸的話可以拿到的系統獎金（多位真人同場時沒有，錢只在真人之間流動）。
        依「真人輸牌的機率 q」計算，讓長期期望報酬約 -5%（電腦越強 q 越高，獎金就越高）：
        q ≈ (1/座位數) × (1 + c × 電腦平均的「感覺鬼牌機率」)；獎金 = 下注 × (q − 0.05) / (1 − q)。"""
        n = self.seat_count()
        if len(self.players) != 1 or not self.bots or n < 2:
            return 0
        sense = sum(BOT_LEVELS[b.level][1] for b in self.bots.values()) / (n - 1)
        c = 0.81 if n == 2 else 0.65  # 用模擬校準的係數
        q = (1 / n) * (1 + c * sense)
        return max(0, int(self.ante * (q - 0.05) / (1 - q)))

    def _bg(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ---------- 大廳 ----------
    def lobby_embed(self) -> discord.Embed:
        lines = [f"{'👑' if uid == self.host.id else '🙋'} <@{uid}>" for uid in self.players]
        lines += [f"🤖 **{b.name}**" for b in self.bots.values()]
        embed = discord.Embed(title="🃏 抽鬼牌 · 招募中", color=discord.Color.blurple())
        bonus = self.system_bonus()
        bonus_text = f"\n🎁 **贏電腦的系統獎金：沒輸的真人每人 +{fmt(bonus)}**（輸了照扣下注）" if bonus else ""
        embed.description = (
            f"每位真人下注 **{fmt(self.ante)}**，目前獎池 **{fmt(self.pot)}**{bonus_text}\n"
            "📜 **規則**：發牌後先把成對的牌丟掉（**同點數且同顏色**才算一對，紅 ♥♦／黑 ♠♣），"
            "之後輪流從下一位的手牌**盲抽一張**，湊成對就丟掉，手牌清空就脫身。"
            "**最後抱著 🃏 鬼牌的人輸掉下注，其他人平分獎池。**\n"
            "🤖 房主可以加入電腦：簡單＝純運氣、一般＝30% 機率感覺到鬼牌、困難＝60%。"
            "電腦不下注。**只有你一位真人時**，沒輸就能拿系統獎金，電腦越強獎金越高；多位真人同場時電腦只是陪玩。\n"
            "📩 開局後每個人的手牌會自動私訊給你（請開放伺服器成員私訊），之後每回合自動更新。"
        )
        embed.add_field(name=f"玩家（{self.seat_count()}/{JOKER_MAX_PLAYERS}）", value="\n".join(lines), inline=False)
        embed.set_footer(
            text=f"需要 {JOKER_MIN_PLAYERS}～{JOKER_MAX_PLAYERS} 位（含電腦）・房主按「開始」・{JOKER_LOBBY_SECONDS} 秒內沒開始會自動取消並退款"
        )
        return embed

    async def add_player(self, user: discord.abc.User) -> Optional[str]:
        """回傳錯誤訊息；成功回傳 None"""
        if user.id in self.players:
            return "你已經在這場牌局裡了"
        if user.id in self.bot.joker_players:
            return "你正在另一場抽鬼牌裡"
        if self.seat_count() >= JOKER_MAX_PLAYERS:
            return "位子已滿"
        if not await self.bot.db.try_spend(user.id, self.ante):
            bal = await self.bot.db.get_balance(user.id)
            return f"餘額不足！下注要 {fmt(self.ante)}，你只有 {fmt(bal)}"
        await self.bot.db.stake_add(user.id, self.ante)
        self.players[user.id] = user
        self.bot.joker_players[user.id] = self
        return None

    async def remove_player(self, uid: int):
        self.players.pop(uid, None)
        self.bot.joker_players.pop(uid, None)
        await self.bot.db.add_balance(uid, self.ante)
        await self.bot.db.stake_remove(uid)

    def add_bot(self, level: str) -> Optional[str]:
        if self.seat_count() >= JOKER_MAX_PLAYERS:
            return "位子已滿"
        self._bot_seq += 1
        bid = -self._bot_seq
        self.bots[bid] = BotPlayer(bid, level, self._bot_seq)
        return None

    def remove_bot(self) -> bool:
        if not self.bots:
            return False
        self.bots.pop(next(reversed(self.bots)))
        return True

    # ---------- 開局 ----------
    async def start(self):
        self.state = "playing"
        if self.lobby_view:
            self.lobby_view.stop()
        self.order = list(self.players) + list(self.bots)
        random.shuffle(self.order)
        self.hands = {u: [] for u in self.order}
        for i, card in enumerate(new_deck()):
            self.hands[self.order[i % len(self.order)]].append(card)
        for u in self.order:
            keep, _ = discard_pairs(self.hands[u])
            random.shuffle(keep)
            self.hands[u] = keep
            if not keep:
                self.out.append(u)
        self.log = ["🃏 發牌完成，成對的牌已經先丟掉了"]
        self._bg(self._push_hands(list(self.players)))
        self.cur = self._next_alive_index(-1)
        await self._begin_turn()

    def _alive(self) -> list[int]:
        return [u for u in self.order if self.hands[u]]

    def _next_alive_index(self, start: int) -> int:
        n = len(self.order)
        for step in range(1, n + 1):
            j = (start + step) % n
            if self.hands[self.order[j]]:
                return j
        return start

    # ---------- 手牌私訊 / 查看 ----------
    async def hand_payload(self, uid: int, note: Optional[str] = None):
        hand = sort_hand(self.hands.get(uid, []))
        has_joker = any(c[0] == 0 for c in hand)
        if not hand:
            title, desc, color = "🃏 你的手牌（已清空）", "✅ 你已經脫身了！", discord.Color.green()
        else:
            title = f"🃏 你的手牌（{len(hand)} 張）"
            desc = "😱 **鬼牌在你手上！** 想辦法把它丟給別人" if has_joker else "😌 你手上沒有鬼牌"
            color = discord.Color.gold() if has_joker else discord.Color.green()
        if note:
            desc += f"\n{note}"
        embed = discord.Embed(title=title, description=desc, color=color)
        if self.message:
            embed.add_field(name="牌局", value=f"[回到牌局]({self.message.jump_url})")
        file = None
        if hand:
            try:
                data = await asyncio.to_thread(render_hand, hand)
                file = discord.File(BytesIO(data), filename="hand.png")
                embed.set_image(url="attachment://hand.png")
            except Exception:
                traceback.print_exc()
                embed.add_field(name="手牌", value="　".join(card_label(c) for c in hand), inline=False)
        return embed, file

    async def _push_hand(self, uid: int, note: Optional[str] = None):
        if uid not in self.players or uid in self.dm_failed:
            return
        lock = self._dm_locks.setdefault(uid, asyncio.Lock())
        async with lock:  # 在鎖裡才畫圖，確保永遠是最新的牌
            try:
                embed, file = await self.hand_payload(uid, note)
                msg = self.hand_dm.get(uid)
                if msg is None:
                    kwargs = {"embed": embed}
                    if file:
                        kwargs["file"] = file
                    self.hand_dm[uid] = await self.players[uid].send(**kwargs)
                else:
                    await msg.edit(embed=embed, attachments=[file] if file else [])
            except discord.Forbidden:
                self.dm_failed.add(uid)
            except discord.HTTPException:
                traceback.print_exc()

    async def _push_hands(self, uids, note: Optional[str] = None):
        await asyncio.gather(*(self._push_hand(u, note) for u in uids), return_exceptions=True)

    # ---------- 每一回合 ----------
    async def _begin_turn(self):
        alive = self._alive()
        if len(alive) <= 1:
            return await self._finish(alive[0] if alive else None)
        self.target = self.order[self._next_alive_index(self.cur)]
        random.shuffle(self.hands[self.target])  # 每回合重洗，避免靠位置記牌
        self.turn_id += 1
        await self._render_board()
        self._start_timer()

    def board_embed(self, has_image: bool) -> discord.Embed:
        drawer = self.order[self.cur]
        n = len(self.hands[self.target])
        embed = discord.Embed(title="🃏 抽鬼牌", color=discord.Color.blurple())
        if drawer in self.bots:
            hint = "🤖 電腦思考中…"
        else:
            hint = f"⏱ **{JOKER_TURN_SECONDS}** 秒內按下面的號碼選一張，逾時會自動隨機抽"
        embed.description = f"輪到 {self.who(drawer)} 抽 {self.who(self.target)} 的牌（對方有 **{n}** 張）\n{hint}"
        if self.dm_failed:
            names = "、".join(self.who(u) for u in self.dm_failed)
            embed.description += f"\n⚠️ {names} 沒開私訊，請按「查看我的手牌」看牌"
        lines = []
        for uid in self.order:
            cnt = len(self.hands[uid])
            pointer = "👉" if uid == drawer else ("🎯" if uid == self.target else "▫️")
            status = f"✅ 脫身（第 {self.out.index(uid) + 1} 位）" if cnt == 0 else f"🎴 {cnt} 張"
            lines.append(f"{pointer} {self.who(uid)} — {status}")
        embed.add_field(name="玩家", value="\n".join(lines), inline=False)
        embed.add_field(name="💰 獎池", value=f"**{fmt(self.pot)}**")
        bonus = self.system_bonus()
        embed.add_field(name="🎁 系統獎金" if bonus else "🃏 規則",
                        value=f"沒輸的真人 +{fmt(bonus)}" if bonus else "最後抱著鬼牌的人輸", inline=True)
        if self.log:
            embed.add_field(name="📜 最近", value="\n".join(self.log[-4:]), inline=False)
        if has_image:
            embed.set_image(url="attachment://backs.png")
        embed.set_footer(text="每個人的手牌會自動私訊給你；沒收到可以按「查看我的手牌」")
        return embed

    async def _render_board(self):
        n = len(self.hands[self.target])
        file = None
        try:
            data = await asyncio.to_thread(render_backs, n)
            file = discord.File(BytesIO(data), filename="backs.png")
        except Exception:
            traceback.print_exc()
        embed = self.board_embed(file is not None)
        if self.view:
            self.view.stop()
        drawer = self.order[self.cur]
        self.view = DrawView(self, drawer, n, self.turn_id, disabled=drawer in self.bots)
        try:
            await self.message.edit(embed=embed, attachments=[file] if file else [], view=self.view)
        except discord.NotFound:
            await self.cancel("牌局訊息被刪除了", edit=False)
        except discord.HTTPException:
            traceback.print_exc()

    def _start_timer(self):
        self._cancel_timer()
        uid = self.order[self.cur]
        if uid in self.bots:
            self.timer = asyncio.create_task(self._bot_turn(self.turn_id, uid))
            return
        delay = min(3, JOKER_TURN_SECONDS) if self.afk.get(uid, 0) >= 2 else JOKER_TURN_SECONDS
        self.timer = asyncio.create_task(self._timeout(self.turn_id, uid, delay))

    def _cancel_timer(self):
        if self.timer and self.timer is not asyncio.current_task():
            self.timer.cancel()
        self.timer = None

    async def _timeout(self, tid: int, uid: int, delay: float):
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if self.state != "playing" or self.turn_id != tid:
            return
        self.afk[uid] = self.afk.get(uid, 0) + 1
        n = len(self.hands[self.target])
        await self.pick(uid, random.randrange(n), turn_id=tid, auto=True)

    async def _bot_turn(self, tid: int, uid: int):
        try:
            await asyncio.sleep(random.uniform(*BOT_DELAY))
        except asyncio.CancelledError:
            return
        if self.state != "playing" or self.turn_id != tid:
            return
        pos = bot_pick_position(self.bots[uid].level, self.hands[self.target])
        await self.pick(uid, pos, turn_id=tid)

    async def pick(self, drawer_uid: int, pos: int, turn_id: Optional[int] = None, auto: bool = False):
        async with self.lock:
            if self.state != "playing":
                return
            if turn_id is not None and turn_id != self.turn_id:
                return
            if self.order[self.cur] != drawer_uid:
                return
            target = self.target
            target_hand = self.hands[target]
            if not 0 <= pos < len(target_hand):
                return
            self._cancel_timer()
            self.turn_id += 1
            if not auto:
                self.afk[drawer_uid] = 0

            card = target_hand.pop(pos)
            mine = self.hands[drawer_uid]
            partner: Optional[Card] = None
            key = pair_key(card)
            if key is not None:
                for i, c in enumerate(mine):
                    if pair_key(c) == key:
                        partner = mine.pop(i)
                        break
            if partner is None:
                mine.append(card)
                random.shuffle(mine)

            text = f"🎴 {self.who(drawer_uid)} 抽了 {self.who(target)} 的一張牌"
            if partner is not None:
                text += f"，湊成一對 {card_label(card)}{card_label(partner)} 丟掉"
            if auto:
                text += "（逾時自動抽）"
            self.log.append(text)
            for uid in (target, drawer_uid):
                if not self.hands[uid] and uid not in self.out:
                    self.out.append(uid)
                    self.log.append(f"✅ {self.who(uid)} 手牌清空，脫身了！")
            self.log = self.log[-8:]
            self._bg(self._push_hands([target, drawer_uid]))

            alive = self._alive()
            if len(alive) <= 1:
                return await self._finish(alive[0] if alive else None)
            self.cur = self._next_alive_index(self.cur)
            await self._begin_turn()

    # ---------- 結束 ----------
    def _cleanup(self):
        if self.bot.joker_games.get(self.channel.id) is self:
            self.bot.joker_games.pop(self.channel.id, None)
        for uid in list(self.players):
            if self.bot.joker_players.get(uid) is self:
                self.bot.joker_players.pop(uid, None)

    async def _finish(self, loser: Optional[int]):
        self.state = "finished"
        self._cancel_timer()
        if self.view:
            self.view.stop()
        seats = list(self.order)
        humans = list(self.players)
        bonus = self.system_bonus()
        payouts: dict[int, int] = {}  # 真人 → 實際入帳金額（輸家為 0）
        if loser is None:
            payouts = {u: self.ante for u in humans}  # 異常情況：全部退款
            bonus = 0
        elif loser in self.bots:
            payouts = {u: self.ante + bonus for u in humans}  # 輸的是電腦：拿回下注 + 系統獎金
        else:
            winners = [u for u in humans if u != loser]
            if winners:
                base, rest = divmod(self.pot, len(winners))
                payouts = {u: base + bonus for u in winners}
                first = next((u for u in self.out if u in payouts), winners[0])
                payouts[first] += rest
        for uid in humans:
            await self.bot.db.add_balance(uid, payouts.get(uid, 0))
            await self.bot.db.stake_remove(uid)
        self._cleanup()

        lines = []
        for uid in seats:
            if uid == loser:
                if uid > 0:
                    lines.append(f"💀 {self.who(uid)} — **-{fmt(self.ante)}**（抱著鬼牌）")
                else:
                    lines.append(f"💀 {self.who(uid)} — 抱著鬼牌")
            elif uid > 0:
                extra = f"（含系統獎金 {fmt(bonus)}）" if bonus else ""
                lines.append(f"🏆 {self.who(uid)} — **+{fmt(payouts[uid] - self.ante)}**{extra}")
            else:
                lines.append(f"🏆 {self.who(uid)}")
        embed = discord.Embed(title="🃏 抽鬼牌 · 結束", color=discord.Color.red() if loser else discord.Color.light_grey())
        embed.description = (
            f"💀 {self.who(loser)} 手上留著鬼牌，輸掉了這一局！" if loser else "牌局異常結束，所有下注都已退回。"
        )
        embed.add_field(name="結算", value="\n".join(lines), inline=False)
        embed.add_field(name="💰 獎池", value=fmt(self.pot))
        if self.log:
            embed.add_field(name="📜 最後", value="\n".join(self.log[-3:]), inline=False)
        embed.set_footer(text="想再玩一局？用 /joker 重新開局")
        try:
            await self.message.edit(embed=embed, attachments=[], view=None)
        except discord.HTTPException:
            pass
        note = f"🏁 牌局結束：{self.who(loser)} 抱著鬼牌輸了" if loser else "🏁 牌局結束"
        self._bg(self._push_hands(list(self.players), note))

    async def cancel(self, reason: str, edit: bool = True):
        if self.state in ("finished", "cancelled"):
            return
        self.state = "cancelled"
        self._cancel_timer()
        for v in (self.lobby_view, self.view):
            if v:
                v.stop()
        for uid in list(self.players):
            await self.bot.db.add_balance(uid, self.ante)
            await self.bot.db.stake_remove(uid)
        self._cleanup()
        if edit and self.message:
            embed = discord.Embed(
                title="🃏 抽鬼牌 · 已取消", description=f"{reason}\n所有人的下注都已退回。",
                color=discord.Color.light_grey(),
            )
            try:
                await self.message.edit(embed=embed, attachments=[], view=None)
            except discord.HTTPException:
                pass


class LobbyView(discord.ui.View):
    def __init__(self, game: JokerGame):
        super().__init__(timeout=JOKER_LOBBY_SECONDS)
        self.game = game

    @discord.ui.button(label="加入", emoji="🙋", style=discord.ButtonStyle.success, row=0)
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        g = self.game
        start_now = False
        async with g.lock:
            if g.state != "lobby":
                return await interaction.response.send_message("❌ 這場牌局已經開始或結束了", ephemeral=True)
            err = await g.add_player(interaction.user)
            if err:
                return await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            start_now = g.seat_count() >= JOKER_MAX_PLAYERS
        if start_now:
            await interaction.response.defer()
            return await g.start()
        await interaction.response.edit_message(embed=g.lobby_embed(), view=self)

    @discord.ui.button(label="離開", emoji="🚪", style=discord.ButtonStyle.secondary, row=0)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        g = self.game
        async with g.lock:
            if g.state != "lobby":
                return await interaction.response.send_message("❌ 牌局已經開始，不能離開了", ephemeral=True)
            if interaction.user.id == g.host.id:
                return await interaction.response.send_message("❌ 房主不能離開，要的話請按「取消」", ephemeral=True)
            if interaction.user.id not in g.players:
                return await interaction.response.send_message("❌ 你不在這場牌局裡", ephemeral=True)
            await g.remove_player(interaction.user.id)
        await interaction.response.edit_message(embed=g.lobby_embed(), view=self)

    @discord.ui.button(label="開始", emoji="▶️", style=discord.ButtonStyle.primary, row=0)
    async def start_game(self, interaction: discord.Interaction, button: discord.ui.Button):
        g = self.game
        if interaction.user.id != g.host.id:
            return await interaction.response.send_message("❌ 只有房主可以開始", ephemeral=True)
        async with g.lock:
            if g.state != "lobby":
                return await interaction.response.send_message("❌ 這場牌局已經開始或結束了", ephemeral=True)
            if g.seat_count() < JOKER_MIN_PLAYERS:
                return await interaction.response.send_message(
                    f"❌ 至少要 {JOKER_MIN_PLAYERS} 位才能開始（目前 {g.seat_count()} 位），可以按下面的 🤖 加入電腦", ephemeral=True
                )
        await interaction.response.defer()
        await g.start()

    @discord.ui.button(label="取消", emoji="✖️", style=discord.ButtonStyle.danger, row=0)
    async def cancel_game(self, interaction: discord.Interaction, button: discord.ui.Button):
        g = self.game
        if interaction.user.id != g.host.id:
            return await interaction.response.send_message("❌ 只有房主可以取消", ephemeral=True)
        await interaction.response.defer()
        await g.cancel("房主取消了牌局")

    async def _add_bot(self, interaction: discord.Interaction, level: str):
        g = self.game
        if interaction.user.id != g.host.id:
            return await interaction.response.send_message("❌ 只有房主可以加入電腦", ephemeral=True)
        async with g.lock:
            if g.state != "lobby":
                return await interaction.response.send_message("❌ 這場牌局已經開始或結束了", ephemeral=True)
            err = g.add_bot(level)
            if err:
                return await interaction.response.send_message(f"❌ {err}", ephemeral=True)
        await interaction.response.edit_message(embed=g.lobby_embed(), view=self)

    @discord.ui.button(label="簡單", emoji="🤖", style=discord.ButtonStyle.secondary, row=1)
    async def bot_easy(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._add_bot(interaction, "easy")

    @discord.ui.button(label="一般", emoji="🤖", style=discord.ButtonStyle.secondary, row=1)
    async def bot_normal(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._add_bot(interaction, "normal")

    @discord.ui.button(label="困難", emoji="🤖", style=discord.ButtonStyle.secondary, row=1)
    async def bot_hard(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._add_bot(interaction, "hard")

    @discord.ui.button(label="移除電腦", emoji="🗑️", style=discord.ButtonStyle.secondary, row=1)
    async def bot_remove(self, interaction: discord.Interaction, button: discord.ui.Button):
        g = self.game
        if interaction.user.id != g.host.id:
            return await interaction.response.send_message("❌ 只有房主可以移除電腦", ephemeral=True)
        async with g.lock:
            if g.state != "lobby":
                return await interaction.response.send_message("❌ 這場牌局已經開始或結束了", ephemeral=True)
            if not g.remove_bot():
                return await interaction.response.send_message("❌ 目前沒有電腦可以移除", ephemeral=True)
        await interaction.response.edit_message(embed=g.lobby_embed(), view=self)

    async def on_timeout(self):
        if self.game.state == "lobby":
            await self.game.cancel("等太久沒人開始，已自動取消")


class DrawView(discord.ui.View):
    """抽牌畫面：被抽的牌用號碼表示（24 張以內用按鈕，更多用選單），只有輪到的人能選。"""

    def __init__(self, game: JokerGame, drawer_id: int, n: int, turn_id: int, disabled: bool = False):
        super().__init__(timeout=None)
        self.game = game
        self.drawer_id = drawer_id
        self.turn_id = turn_id
        if n <= 24:
            for i in range(n):
                btn = discord.ui.Button(label=str(i + 1), style=discord.ButtonStyle.secondary,
                                        row=i // 5, disabled=disabled)
                btn.callback = self._make_callback(i)
                self.add_item(btn)
            rows_used = (n + 4) // 5
            hand_row = rows_used - 1 if n % 5 else rows_used
        else:
            for si, start in enumerate(range(0, n, 25)):
                end = min(n, start + 25)
                options = [discord.SelectOption(label=f"第 {i + 1} 張", value=str(i)) for i in range(start, end)]
                select = discord.ui.Select(placeholder=f"選一張牌（{start + 1}～{end}）", options=options,
                                           row=si, disabled=disabled)
                select.callback = self._make_select_callback(select)
                self.add_item(select)
            hand_row = (n + 24) // 25
        hand_btn = discord.ui.Button(label="查看我的手牌", emoji="🃏", style=discord.ButtonStyle.primary, row=hand_row)
        hand_btn.callback = self._show_hand
        self.add_item(hand_btn)

    def _make_callback(self, idx: int):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.drawer_id:
                return await interaction.response.send_message("❌ 現在不是你抽牌喔", ephemeral=True)
            await interaction.response.defer()
            await self.game.pick(self.drawer_id, idx, turn_id=self.turn_id)

        return callback

    def _make_select_callback(self, select: discord.ui.Select):
        async def callback(interaction: discord.Interaction):
            if interaction.user.id != self.drawer_id:
                return await interaction.response.send_message("❌ 現在不是你抽牌喔", ephemeral=True)
            await interaction.response.defer()
            await self.game.pick(self.drawer_id, int(select.values[0]), turn_id=self.turn_id)

        return callback

    async def _show_hand(self, interaction: discord.Interaction):
        g = self.game
        uid = interaction.user.id
        if uid not in g.players or uid not in g.hands:
            return await interaction.response.send_message("❌ 你不在這場牌局裡", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        embed, file = await g.hand_payload(uid)
        if file:
            await interaction.followup.send(embed=embed, file=file, ephemeral=True)
        else:
            await interaction.followup.send(embed=embed, ephemeral=True)


class JokerCog(commands.Cog):
    def __init__(self, bot: EconomyBot):
        self.bot = bot

    @app_commands.command(name="joker", description="開一場抽鬼牌！可以找朋友或加電腦，最後抱著鬼牌的人輸掉下注")
    @app_commands.describe(bet="每位真人下注金額")
    @app_commands.guild_only()
    async def joker(self, interaction: discord.Interaction, bet: app_commands.Range[int, MIN_BET, MAX_BET]):
        channel = interaction.channel
        if channel is None:
            return await interaction.response.send_message("❌ 找不到頻道", ephemeral=True)
        if channel.id in self.bot.joker_games:
            return await interaction.response.send_message("❌ 這個頻道已經有一場抽鬼牌了", ephemeral=True)
        if interaction.user.id in self.bot.joker_players:
            return await interaction.response.send_message("❌ 你正在另一場抽鬼牌裡", ephemeral=True)

        game = JokerGame(self.bot, channel, interaction.user, bet)
        self.bot.joker_games[channel.id] = game  # 先佔位，避免同時開兩場
        if not await self.bot.db.try_spend(interaction.user.id, bet):
            self.bot.joker_games.pop(channel.id, None)
            bal = await self.bot.db.get_balance(interaction.user.id)
            return await interaction.response.send_message(
                f"❌ 餘額不足！下注要 **{fmt(bet)}**，你只有 **{fmt(bal)}**", ephemeral=True
            )
        await self.bot.db.stake_add(interaction.user.id, bet)
        self.bot.joker_players[interaction.user.id] = game

        await interaction.response.defer(ephemeral=True)
        try:
            game.lobby_view = LobbyView(game)
            game.message = await channel.send(embed=game.lobby_embed(), view=game.lobby_view)
        except discord.HTTPException:
            traceback.print_exc()
            await game.cancel("機器人無法在這個頻道發言", edit=False)
            return await interaction.followup.send(
                "❌ 機器人無法在這個頻道發送訊息，請確認它有「傳送訊息」與「嵌入連結」權限（已退回下注）", ephemeral=True
            )
        await interaction.followup.send("✅ 牌局已建立！等朋友按「加入」，或按 🤖 加入電腦，再按「開始」", ephemeral=True)


# =====================================================
# 語音掛時數
# =====================================================
class VoiceHang(commands.Cog):
    def __init__(self, bot: EconomyBot):
        self.bot = bot

    async def cog_load(self):
        self.voice_loop.start()

    async def cog_unload(self):
        self.voice_loop.cancel()

    @tasks.loop(seconds=60)
    async def voice_loop(self):
        """每分鐘：檢查是否仍在語音（掉線就自動重連）並累計掛機時數。"""
        for guild_id, channel_id in await self.bot.db.get_voice_channels():
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                channel = guild.get_channel(channel_id)
                if channel is None:
                    continue
                try:
                    if vc is not None:
                        await vc.disconnect(force=True)
                    await channel.connect(self_deaf=True)
                except Exception as e:
                    print(f"[語音] 重連 {guild.name} 失敗：{e}")
                continue
            await self.bot.db.add_voice_seconds(guild_id, 60)

    @voice_loop.before_loop
    async def before_voice_loop(self):
        await self.bot.wait_until_ready()

    @voice_loop.error
    async def voice_loop_error(self, error: Exception):
        traceback.print_exception(type(error), error, error.__traceback__)

    @app_commands.command(name="join", description="【管理員】讓機器人進語音頻道掛時數")
    @app_commands.describe(channel="要加入的語音頻道（不填就加入你目前所在的頻道）")
    @app_commands.guild_only()
    @admin_only()
    async def join(self, interaction: discord.Interaction, channel: Optional[discord.VoiceChannel] = None):
        if channel is None:
            voice = getattr(interaction.user, "voice", None)
            if voice is None or voice.channel is None:
                return await interaction.response.send_message(
                    "❌ 請先進入一個語音頻道，或用 `channel` 參數指定頻道", ephemeral=True
                )
            channel = voice.channel

        await interaction.response.defer(ephemeral=True)
        try:
            vc = interaction.guild.voice_client
            if vc is not None and vc.is_connected():
                await vc.move_to(channel)
            else:
                if vc is not None:
                    await vc.disconnect(force=True)
                await channel.connect(self_deaf=True)
        except Exception as e:
            return await interaction.followup.send(f"❌ 加入失敗：`{e}`", ephemeral=True)

        await self.bot.db.set_voice_channel(interaction.guild.id, channel.id)
        await interaction.followup.send(
            f"🎧 已加入 {channel.mention} 開始掛時數！\n掉線或重啟後會自動回來。", ephemeral=True
        )

    @app_commands.command(name="leave", description="【管理員】讓機器人離開語音頻道")
    @app_commands.guild_only()
    @admin_only()
    async def leave(self, interaction: discord.Interaction):
        await self.bot.db.remove_voice_channel(interaction.guild.id)
        vc = interaction.guild.voice_client
        if vc is not None:
            await vc.disconnect(force=True)
        await interaction.response.send_message("👋 已離開語音頻道", ephemeral=True)

    @app_commands.command(name="voicetime", description="查看機器人在語音掛了多久")
    @app_commands.guild_only()
    async def voicetime(self, interaction: discord.Interaction):
        seconds = await self.bot.db.get_voice_seconds(interaction.guild.id)
        vc = interaction.guild.voice_client
        status = f"🟢 目前在 {vc.channel.mention}" if vc and vc.is_connected() else "🔴 目前不在語音中"
        hours = seconds / 3600
        embed = discord.Embed(title="🎧 語音掛機時數", color=discord.Color.blurple())
        embed.add_field(name="累計時數", value=f"**{hours:.1f}** 小時（{format_duration(seconds)}）", inline=False)
        embed.add_field(name="狀態", value=status, inline=False)
        await interaction.response.send_message(embed=embed)


# =====================================================
# 管理員設定（全部在 Discord 內操作）
# =====================================================
class AdminCog(commands.Cog):
    def __init__(self, bot: EconomyBot):
        self.bot = bot

    @app_commands.command(name="addadmin", description="【作者/服主】新增機器人管理員")
    @app_commands.describe(member="要加入管理員名單的人")
    @super_admin_only()
    async def addadmin(self, interaction: discord.Interaction, member: discord.User):
        if member.bot:
            return await interaction.response.send_message("❌ 不能把機器人設為管理員", ephemeral=True)
        await self.bot.db.add_admin(member.id)
        await interaction.response.send_message(f"✅ 已將 {member.mention} 加入機器人管理員名單", ephemeral=True)

    @app_commands.command(name="removeadmin", description="【作者/服主】移除機器人管理員")
    @app_commands.describe(member="要移除的人")
    @super_admin_only()
    async def removeadmin(self, interaction: discord.Interaction, member: discord.User):
        await self.bot.db.remove_admin(member.id)
        await interaction.response.send_message(f"🗑️ 已將 {member.mention} 從管理員名單移除", ephemeral=True)

    @app_commands.command(name="admins", description="【管理員】查看機器人管理員名單")
    @admin_only()
    async def admins(self, interaction: discord.Interaction):
        ids = await self.bot.db.list_admins()
        body = "\n".join(f"• <@{i}>" for i in ids) if ids else "（名單是空的）"
        embed = discord.Embed(
            title="🛡️ 機器人管理員",
            description=body + "\n\n另外，**機器人作者**與**這個伺服器的服主**預設就是管理員，不用加進名單。",
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="sync", description="【管理員】重新同步斜線指令")
    @admin_only()
    async def sync(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        synced = await self.bot.tree.sync()
        await interaction.followup.send(f"🔄 已同步 {len(synced)} 個指令（Discord 端可能需要幾秒～幾分鐘更新）", ephemeral=True)


# =====================================================
if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("❌ 找不到 DISCORD_TOKEN，請在 Railway 的 Variables 設定機器人 Token")
    EconomyBot().run(TOKEN)
