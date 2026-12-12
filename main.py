import os
import platform
import random
import time
import traceback
from typing import Optional

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands, tasks

try:
    import resource  # Linux / macOS only
except ImportError:  # Windows
    resource = None

# =====================================================
# 設定（都可以在 Railway 的 Variables 裡覆蓋）
# =====================================================
TOKEN = os.getenv("DISCORD_TOKEN")
DB_PATH = os.getenv("DB_PATH", "data/bot.db")

START_BALANCE = int(os.getenv("START_BALANCE", "1000"))  # 新玩家初始金錢
DAILY_AMOUNT = int(os.getenv("DAILY_AMOUNT", "500"))     # 每日獎勵
HOURLY_AMOUNT = int(os.getenv("HOURLY_AMOUNT", "50"))    # 每小時獎勵
MIN_BET = int(os.getenv("MIN_BET", "10"))
MAX_BET = int(os.getenv("MAX_BET", "100000"))
CURRENCY = os.getenv("CURRENCY_SYMBOL", "🪙")
HOUSE_FACTOR = 0.96  # Hilo 莊家抽水係數（越小越難賺）

DAY = 86400
HOUR = 3600


def fmt(n: int) -> str:
    return f"{CURRENCY} {n:,}"


# 誰算管理員？（不需要設定任何環境變數）
#  1. 機器人的擁有者（建立 Application 的人）
#  2. 伺服器裡有「管理員」權限的人
#  3. 被擁有者 / 管理員用 /addadmin 加進名單的人
def is_owner_or_perm(interaction: discord.Interaction) -> bool:
    return isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator


def admin_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        bot = interaction.client
        if await bot.is_owner(interaction.user):
            return True
        if is_owner_or_perm(interaction):
            return True
        if await bot.db.is_admin(interaction.user.id):
            return True
        raise app_commands.CheckFailure("❌ 只有管理員可以使用這個指令")

    return app_commands.check(predicate)


def super_admin_only():
    """只有機器人擁有者或伺服器管理員可以管理「管理員名單」。"""

    async def predicate(interaction: discord.Interaction) -> bool:
        if await interaction.client.is_owner(interaction.user) or is_owner_or_perm(interaction):
            return True
        raise app_commands.CheckFailure("❌ 只有機器人擁有者或伺服器管理員可以管理管理員名單")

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

    async def setup_hook(self):
        await self.db.connect()
        await self.add_cog(General(self))
        await self.add_cog(Economy(self))
        await self.add_cog(HiloCog(self))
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
# Hilo 高低牌（按鈕介面）
# =====================================================
RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
SUITS = ["♠", "♥", "♦", "♣"]
SUIT_EMOJI = {"♠": "♠️", "♥": "♥️", "♦": "♦️", "♣": "♣️"}


def draw_card() -> tuple[int, str]:
    return random.randint(1, 13), random.choice(SUITS)


def card_str(rank: int, suit: str) -> str:
    """一行文字版（牌路用）"""
    return f"{SUIT_EMOJI[suit]}{RANKS[rank - 1]}"


def card_lines(rank: int, suit: str) -> list[str]:
    """撲克牌圖案（共 7 行）"""
    r = RANKS[rank - 1]
    return [
        "╭─────────╮",
        f"│ {r:<7} │",
        "│         │",
        f"│    {suit}\ufe0e    │",
        "│         │",
        f"│ {r:>7} │",
        "╰─────────╯",
    ]


def back_lines() -> list[str]:
    """牌背（第一回合還沒有上一張牌時顯示）"""
    return ["╭─────────╮"] + ["│▒▒▒▒▒▒▒▒▒│"] * 5 + ["╰─────────╯"]


def render_cards(prev: Optional[tuple[int, str]], cur: tuple[int, str]) -> str:
    left = card_lines(*prev) if prev else back_lines()
    right = card_lines(*cur)
    rows = []
    for i, (l, r) in enumerate(zip(left, right)):
        rows.append(l + ("  →  " if i == 3 else "     ") + r)
    return "\n".join(rows)


def prob_bar(p: float, width: int = 10) -> str:
    filled = round(p * width)
    return "█" * filled + "░" * (width - filled)


def prob_line(label: str, count: int, tail: str) -> str:
    p = count / 13
    return f"{label}  {prob_bar(p)} {p * 100:5.1f}%  {tail}"


def step_multiplier(winning_count: int) -> float:
    """猜中的牌數越少，賠率越高。"""
    return HOUSE_FACTOR * 13 / winning_count


class HiloView(discord.ui.View):
    def __init__(self, bot: EconomyBot, owner: discord.abc.User, bet: int):
        super().__init__(timeout=120)
        self.bot = bot
        self.owner = owner
        self.bet = bet
        self.message: Optional[discord.Message] = None
        self.finished = False

        self.rank, self.suit = draw_card()
        self.prev: Optional[tuple[int, str]] = None
        self.multiplier = 1.0
        self.streak = 0
        self.history = [card_str(self.rank, self.suit)]
        self.note = "猜猜下一張牌會比現在的**更高**還是**更低**？\n⚠️ 數字一樣算**輸**！"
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
            f"更高 {higher_count / 13 * 100:.0f}% · x{step_multiplier(higher_count):.2f}"
            if higher_count else "更高 · 不可選"
        )

        self.lower.disabled = self.finished or lower_count == 0
        self.lower.label = (
            f"更低 {lower_count / 13 * 100:.0f}% · x{step_multiplier(lower_count):.2f}"
            if lower_count else "更低 · 不可選"
        )

        self.cashout.disabled = self.finished or self.streak == 0
        self.cashout.label = f"提現 {self.payout:,}" if self.streak else "提現（先猜一次）"

    def make_embed(self, color: discord.Color = discord.Color.blurple()) -> discord.Embed:
        higher_count = 13 - self.rank
        lower_count = self.rank - 1

        embed = discord.Embed(title="🃏  HILO 高低牌", color=color)
        embed.set_author(name=f"{self.owner.display_name} 的牌桌", icon_url=self.owner.display_avatar.url)

        cards = render_cards(self.prev, (self.rank, self.suit))
        embed.description = f"{self.note}\n```\n{cards}\n```"

        odds = "\n".join([
            prob_line("▲ 更高", higher_count, f"x{step_multiplier(higher_count):.2f}" if higher_count else "不可選"),
            prob_line("▼ 更低", lower_count, f"x{step_multiplier(lower_count):.2f}" if lower_count else "不可選"),
            prob_line("● 平手", 1, "算輸"),
        ])
        embed.add_field(name="📊 下一張牌的機率", value=f"```\n{odds}\n```", inline=False)

        embed.add_field(name="💵 下注", value=fmt(self.bet))
        embed.add_field(name="✖️ 目前倍率", value=f"x{self.multiplier:.2f}")
        embed.add_field(name="💰 可提現", value=fmt(self.payout))
        embed.add_field(name="🔥 連勝", value=str(self.streak))
        embed.add_field(name="🎴 牌路", value=" → ".join(self.history[-8:]), inline=False)
        embed.set_footer(text="按鈕上的 % 是猜中機率，x 是這一步的倍率")
        return embed

    def end_game(self):
        self.finished = True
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
        new_rank, new_suit = draw_card()
        self.rank, self.suit = new_rank, new_suit
        self.history.append(card_str(new_rank, new_suit))

        won = (new_rank > old) if direction == "high" else (new_rank < old)
        if won:
            self.multiplier *= step_multiplier(count)
            self.streak += 1
            self.note = f"✅ **猜對了！** 目前可提現 **{fmt(self.payout)}**，要繼續還是收手？"
            color = discord.Color.green()
        else:
            tie = new_rank == old
            self.end_game()
            bal = await self.bot.db.get_balance(self.owner.id)
            reason = "🟰 **數字一樣，平手算輸！**" if tie else "💥 **猜錯了！**"
            self.note = f"{reason} 你輸掉了 **{fmt(self.bet)}**\n目前餘額：**{fmt(bal)}**"
            return await interaction.response.edit_message(
                embed=self.make_embed(discord.Color.red()), view=self
            )

        self.refresh_buttons()
        await interaction.response.edit_message(embed=self.make_embed(color), view=self)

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
        self.end_game()  # 先標記結束，避免連點重複領錢
        bal = await self.bot.db.add_balance(self.owner.id, payout)
        self.note = f"💰 **提現成功！** 獲得 **{fmt(payout)}**（淨賺 {fmt(payout - self.bet)}）\n目前餘額：**{fmt(bal)}**"
        await interaction.response.edit_message(embed=self.make_embed(discord.Color.gold()), view=self)

    async def on_timeout(self):
        if self.finished:
            return
        payout = self.payout  # 沒猜過就是退回本金；有連勝就是自動提現
        self.end_game()
        bal = await self.bot.db.add_balance(self.owner.id, payout)
        self.note = f"⏰ **操作逾時，已自動提現 {fmt(payout)}**\n目前餘額：**{fmt(bal)}**"
        if self.message:
            try:
                await self.message.edit(embed=self.make_embed(discord.Color.light_grey()), view=self)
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
        await interaction.response.send_message(embed=view.make_embed(), view=view)
        view.message = await interaction.original_response()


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

    @app_commands.command(name="addadmin", description="【擁有者/伺服器管理員】新增機器人管理員")
    @app_commands.describe(member="要加入管理員名單的人")
    @super_admin_only()
    async def addadmin(self, interaction: discord.Interaction, member: discord.User):
        if member.bot:
            return await interaction.response.send_message("❌ 不能把機器人設為管理員", ephemeral=True)
        await self.bot.db.add_admin(member.id)
        await interaction.response.send_message(f"✅ 已將 {member.mention} 加入機器人管理員名單", ephemeral=True)

    @app_commands.command(name="removeadmin", description="【擁有者/伺服器管理員】移除機器人管理員")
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
            description=body + "\n\n另外，**機器人擁有者**與**有伺服器「管理員」權限的人**也一律可以使用管理指令。",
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
