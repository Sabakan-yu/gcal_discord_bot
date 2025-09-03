import os, asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import logging
import ssl, random, aiohttp

import discord
from discord import app_commands
from discord.ext import commands

from fastapi import FastAPI
import uvicorn

import google.auth
from google_auth_httplib2 import AuthorizedHttp
from httplib2 import Http
from googleapiclient.discovery import build

import ssl
from tenacity import retry, wait_exponential, stop_after_attempt, retry_if_exception_type
from googleapiclient.errors import HttpError


discord.utils.setup_logging(level=logging.INFO)

# ====== Env ======
DISCORD_TOKEN     = os.getenv("DISCORD_TOKEN")
CALENDAR_ID       = os.getenv("CALENDAR_ID")
DISCORD_GUILD_ID  = os.getenv("DISCORD_GUILD_ID")  # "1410..." みたいな数字文字列
TZ = os.getenv("TZ", "Asia/Tokyo")
if not DISCORD_TOKEN: raise RuntimeError("DISCORD_TOKEN 未設定")
if not CALENDAR_ID:   raise RuntimeError("CALENDAR_ID 未設定")

JST = ZoneInfo(TZ)

# ====== Discord Bot（setup_hookで確実に同期）======
intents = discord.Intents.default()

# ====== Google Calendar Client（タイムアウト付きで安定）======
_gcal = None
def get_gcal():
    global _gcal
    if _gcal is None:
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/calendar.events"])
        authed_http = AuthorizedHttp(creds, http=Http(timeout=5))
        _gcal = build("calendar", "v3", http=authed_http, cache_discovery=False)
    return _gcal

# ---- Bot 定義 ----
class MyBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=discord.Intents.default())
        self.guild_obj = discord.Object(id=int(DISCORD_GUILD_ID)) if DISCORD_GUILD_ID else None

    async def setup_hook(self) -> None:
        print("[setup_hook] registering & syncing...", flush=True)

        # 1) まずツリーをクリーン（ギルド限定の場合はギルド側だけ消す）
        self.tree.clear_commands(guild=None) 
        await self.tree.sync(guild=None) 

        if self.guild_obj:
            self.tree.clear_commands(guild=self.guild_obj)
            await self.tree.sync(guild=self.guild_obj)

        # 2) 以降は“グローバル”として登録
        cmds = [today, tomorrow, ping, addevent]
        for c in cmds:
            self.tree.add_command(c)
        synced = await self.tree.sync()
        print(f"[setup_hook] SYNC OK global: {[c.name for c in synced]}", flush=True)

bot = MyBot()

# 必要ならギルド限定デコレータを作る（ある場合のみ適用）
def guild_scope():
    return app_commands.guilds(bot.guild_obj.id) if bot.guild_obj else (lambda f: f)

def parse_md_hm(md: str, hm: str) -> datetime:
    """年=今年固定。md=MMDD、hm=H/HMM/HHMM を JST datetime に変換。過去なら翌年繰り上げ。"""
    if not (md.isdecimal() and len(md) == 4):
        raise ValueError("月日は4桁の数字で指定（例 0827）")
    mm, dd = int(md[:2]), int(md[2:])
    if not hm.isdecimal() or not (1 <= len(hm) <= 4):
        raise ValueError("時刻は 1〜4桁の数字で指定（例 9 / 930 / 1300）")
    if   len(hm) <= 2: hh, mi = int(hm), 0
    elif len(hm) == 3: hh, mi = int(hm[0]), int(hm[1:])
    else:              hh, mi = int(hm[:2]), int(hm[2:])
    if not (0 <= hh <= 23 and 0 <= mi <= 59):
        raise ValueError("時刻の範囲が不正（0–23時、0–59分）")

    now = datetime.now(JST)
    dt  = datetime(now.year, mm, dd, hh, mi, tzinfo=JST)
    if dt < now:
        # 年末に01/05等を入れたときは翌年に回す
        dt = datetime(now.year + 1, mm, dd, hh, mi, tzinfo=JST)
    return dt


def list_events_between(start_dt: datetime, end_dt: datetime):
    svc = get_gcal()
    return svc.events().list(
        calendarId=CALENDAR_ID,
        timeMin=start_dt.isoformat(),
        timeMax=end_dt.isoformat(),
        singleEvents=True,
        orderBy="startTime",
        maxResults=50,
    ).execute().get("items", [])


def fmt_event(ev):
    s = ev.get("start", {})
    e = ev.get("end", {})
    st = s.get("dateTime") or s.get("date")
    et = e.get("dateTime") or e.get("date")
    # 終日対応
    if "T" in st:
        sd = datetime.fromisoformat(st).astimezone(JST)
        ed = datetime.fromisoformat(et).astimezone(JST) if et and "T" in et else None
        tstr = f"{sd.strftime('%H:%M')}" + (f"–{ed.strftime('%H:%M')}" if ed else "")
    else:
        tstr = "終日"
    return f"- {tstr} {ev.get('summary','(無題)')}"

async def safe_reply(interaction: discord.Interaction, content: str, ephemeral: bool = True):
    """defer 済みなら edit、未deferなら send。常に1回だけ応答する"""
    try:
        if interaction.response.is_done():
            await interaction.edit_original_response(content=content)
        else:
            await interaction.response.send_message(content, ephemeral=ephemeral)
    except discord.HTTPException as e:
        # すでにack済み等で落ちたら followup にフォールバック
        try:
            await interaction.followup.send(content, ephemeral=ephemeral)
        except Exception:
            print(f"[safe_reply] fallback failed: {type(e).__name__}: {e}")

async def run_bot_loop():
    backoff = 1
    while True:
        try:
            print("[bot] starting bot.start() ...")
            await bot.start(DISCORD_TOKEN)
            backoff = 1  # 正常稼働に戻ったらリセット
        except (ssl.SSLError,
                aiohttp.ClientConnectorError,
                aiohttp.ServerDisconnectedError,
                aiohttp.ClientOSError,
                BrokenPipeError) as e:
            # ネットワーク切断は指数バックオフで自動復帰
            print(f"[bot] net error: {type(e).__name__}: {e} → retry in {backoff}s")
            await asyncio.sleep(backoff + random.random())
            backoff = min(backoff * 2, 60)
            continue
        except Exception as e:
            print(f"[bot] crashed: {type(e).__name__}: {e} → retry in 5s")
            await asyncio.sleep(5)
            continue
        else:
            print("[bot] exited normally; restarting in 5s")
            await asyncio.sleep(5)

@app_commands.command(name="today", description="今日の予定を一覧表示")
async def today(interaction: discord.Interaction):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
    try:
        now = datetime.now(JST)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end   = start + timedelta(days=1)
        items = await asyncio.to_thread(lambda: list_events_between(start, end))
        msg = "今日は予定がありません。" if not items else ("**今日の予定**\n" + "\n".join(fmt_event(ev) for ev in items))
    except Exception as e:
        msg = f"エラー: {type(e).__name__} {e}"
    await safe_reply(interaction, msg, ephemeral=True)


@app_commands.command(name="tomorrow", description="明日の予定を一覧表示")
async def tomorrow(interaction: discord.Interaction):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
    try:
        now = datetime.now(JST)
        start = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        end   = start + timedelta(days=1)
        items = await asyncio.to_thread(lambda: list_events_between(start, end))
        msg = "明日は予定がありません。" if not items else (
            "**明日の予定**\n" + "\n".join(fmt_event(ev) for ev in items)
        )
    except Exception as e:
        msg = f"エラー: {type(e).__name__} {e}"
    await safe_reply(interaction, msg, ephemeral=True)


@app_commands.command(name="ping", description="疎通テスト")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("pong", ephemeral=True)

@app_commands.command(name="addevent", description="MMDD/HHMM で予定を追加")
@app_commands.describe(
    title="予定のタイトル",
    md="月日（例 0827）",
    hm="開始時刻（例 9 / 930 / 1300）",
    duration_minutes="予定の長さ（分、既定60）",
)
async def addevent(
    interaction: discord.Interaction,
    title: str,
    md: str,
    hm: str,
    duration_minutes: app_commands.Range[int, 1, 1440] = 60,
):
    # creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/calendar.events"])
    # gcal = build("calendar", "v3", credentials=creds)
    ack = False
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)
        ack = True
    try:
        start_dt = parse_md_hm(md, hm)
        end_dt   = start_dt + timedelta(minutes=duration_minutes)
        body = {
            "summary": title,
            "start": {"dateTime": start_dt.isoformat(), "timeZone": TZ},
            "end":   {"dateTime": end_dt.isoformat(),   "timeZone": TZ},
        }
        def _insert():
            svc = get_gcal()
            return svc.events().insert(calendarId=CALENDAR_ID, body=body).execute()

        ev = await asyncio.to_thread(
            lambda: get_gcal().events().insert(calendarId=CALENDAR_ID, body=body).execute()
        )
        url = ev.get("htmlLink")
        msg = f"作成しました: <{url}>\n日時: {start_dt:%Y-%m-%d %H:%M} {TZ}"
    except Exception as e:
        msg = f"エラー: {type(e).__name__} {e}"

    if ack:
        await interaction.edit_original_response(content=msg)
    else:
        await interaction.followup.send(msg, ephemeral=True)


# ====== FastAPI（ヘルスチェック用）======
app = FastAPI()
@app.get("/")
def health():
    return {"ok": True}

# ====== 常駐安定：Bot 自己再起動ループ ======
async def run_http():
    # FastAPIを先に必ず起動して、Cloud RunのPORT判定を満たす
    config = uvicorn.Config(app, host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
    server = uvicorn.Server(config)
    await server.serve()

async def run_bot():
    print("[bot] starting...", flush=True)
    try:
        await bot.start(DISCORD_TOKEN)
    except Exception as e:
        import traceback
        print(f"[bot] crashed: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc()
        # botが一度でも落ちたら数秒待って再起動（Cloud Runでも常駐を維持）
        await asyncio.sleep(5)
        return await run_bot()

async def main():
    # HTTPを先に立ち上げつつ、1秒後にBotを並行起動
    http_task = asyncio.create_task(run_http())
    await asyncio.sleep(1)
    bot_task = asyncio.create_task(run_bot())

    # どちらかが例外で落ちたらログを出してもう片方も止める
    done, pending = await asyncio.wait({http_task, bot_task}, return_when=asyncio.FIRST_EXCEPTION)
    for t in done:
        exc = t.exception()
        if exc:
            print(f"[main] task exception: {type(exc).__name__}: {exc}", flush=True)
    for t in pending:
        t.cancel()

if __name__ == "__main__":
    print(f"[boot] PORT={os.getenv('PORT','8080')} starting...", flush=True)
    try:
        asyncio.run(main())
    except Exception as e:
        import traceback
        print(f"[boot] FATAL: {type(e).__name__}: {e}", flush=True)
        traceback.print_exc()
