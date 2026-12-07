import asyncio
import io
import logging
import math
import os
import sqlite3
import aiohttp
from aiohttp import web
from PIL import Image, ImageDraw
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

# ================= НАСТРОЙКИ =================
BOT_NAME = "DotaStat"
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

WEBAPP_URL = os.getenv("WEBAPP_URL", "https://" + "1racoon196.github.io/DotaStat")


WEB_PORT = int(os.getenv("PORT", "8080"))

OPENDOTA_API = "https://" + "https://opendota.com"

DB_PATH = "dotastat.db"

logging.basicConfig(level=logging.INFO)
dp = Dispatcher()

KEY_ITEMS = {
    "bfury": ("Battle Fury", 16),
    "hand_of_midas": ("Hand of Midas", 11),
    "blink": ("Blink Dagger", 15),
    "black_king_bar": ("Black King Bar", 26),
    "manta": ("Manta Style", 24),
    "radiance": ("Radiance", 20),
    "aghanims_scepter": ("Aghanim's Scepter", 28),
    "orchid": ("Orchid Malevolence", 18),
    "desolator": ("Desolator", 21),
}

COUNTER_ITEMS_BY_TAG = {
    "Escape": ("Orchid Malevolence / Gleipnir / Scythe of Vyse", "против мобильных героев и эскейпов"),
    "Disabler": ("Black King Bar / Linken's Sphere / Lotus Orb", "против плотного контроля и станов"),
    "Nuker": ("Black King Bar / Pipe of Insight / Mage Slayer", "против сильного магического прокаста"),
    "Durable": ("Spirit Vessel / Eye of Skadi / Silver Edge", "против жирных героев и регена"),
    "Pusher": ("Boots of Travel / Mjollnir / Shiva's Guard", "для быстрого отпуша линий"),
}


# ================= БАЗА ДАННЫХ =================
def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS users (tg_id INTEGER PRIMARY KEY, account_id INTEGER)")


def set_user_account(tg_id: int, account_id: int) -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR REPLACE INTO users (tg_id, account_id) VALUES (?, ?)", (tg_id, account_id))


def get_user_account(tg_id: int) -> int | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT account_id FROM users WHERE tg_id = ?", (tg_id,)).fetchone()
        return row[0] if row else None


# ================= УТИЛИТЫ И OPENDOTA =================
async def fetch_json(session: aiohttp.ClientSession, url: str, method: str = "GET") -> dict | list | None:
    try:
        req = session.post(url) if method == "POST" else session.get(url)
        async with req as resp:
            if resp.status != 200:
                return None
            return await resp.json()
    except Exception:
        return None


def fmt_time(seconds: int) -> str:
    sign = "-" if seconds < 0 else ""
    s = abs(int(seconds))
    return f"{sign}{s // 60}:{s % 60:02d}"


def clean_npc_name(raw: str) -> str:
    return raw.replace("npc_dota_hero_", "").replace("npc_dota_", "").replace("_", " ").title()


async def ensure_parsed(session: aiohttp.ClientSession, match_id: int) -> dict | None:
    match = await fetch_json(session, f"{OPENDOTA_API}/matches/{match_id}")
    if not match or not isinstance(match, dict):
        return None
    players = match.get("players", [])
    if players and players[0].get("purchase_log") is None:
        await fetch_json(session, f"{OPENDOTA_API}/request/{match_id}", method="POST")
        for _ in range(5):
            await asyncio.sleep(4)
            match = await fetch_json(session, f"{OPENDOTA_API}/matches/{match_id}")
            if match and match.get("players", [{}])[0].get("purchase_log") is not None:
                break
    return match


# ================= КЛАВИАТУРЫ =================
def main_menu_kb(tg_id: int) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="📊 Последний матч"), KeyboardButton(text="🗂 История 5 матчей")],
        [KeyboardButton(text="🏆 Тир-лист меты"), KeyboardButton(text="⚔️ Контрпики героя")],
        [KeyboardButton(text="🔗 Привязать Account ID")],
    ]
    if WEBAPP_URL.startswith("https://"):
        acc_id = get_user_account(tg_id) or ""
        rows.insert(
            0,
            [KeyboardButton(text="📱 Открыть виджет DotaStat", web_app=WebAppInfo(url=f"{WEBAPP_URL}/?acc={acc_id}"))],
        )
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


# ================= ГЕНЕРАТОР КАРТЫ =================
def generate_minimap_image(deaths_log: list[dict], enemy_obs: list[dict], ally_obs: list[dict]) -> BufferedInputFile:
    size = 512
    img = Image.new("RGB", (size, size), color=(20, 26, 33))
    draw = ImageDraw.Draw(img)

    for step in range(64, size, 64):
        draw.line([(step, 0), (step, size)], fill=(32, 40, 48), width=1)
        draw.line([(0, step), (size, step)], fill=(32, 40, 48), width=1)

    draw.line([(40, 40), (size - 40, size - 40)], fill=(30, 70, 105), width=28)
    draw.rectangle([16, size - 96, 96, size - 16], outline=(76, 175, 80), width=3)
    draw.rectangle([size - 96, 16, size - 16, 96], outline=(244, 67, 54), width=3)

    def to_px(x: float, y: float) -> tuple[int, int]:
        nx = max(0.0, min(1.0, (x - 64) / 128.0))
        ny = max(0.0, min(1.0, (y - 64) / 128.0))
        return int(nx * (size - 40) + 20), int((1.0 - ny) * (size - 40) + 20)

    for w in ally_obs:
        if w.get("x") is not None and w.get("y") is not None:
            px, py = to_px(w["x"], w["y"])
            draw.ellipse([px - 5, py - 5, px + 5, py + 5], fill=(66, 165, 245))

    for w in enemy_obs:
        if w.get("x") is not None and w.get("y") is not None:
            px, py = to_px(w["x"], w["y"])
            draw.ellipse([px - 26, py - 26, px + 26, py + 26], outline=(255, 152, 0), width=1)
            draw.ellipse([px - 6, py - 6, px + 6, py + 6], fill=(255, 152, 0))

    for d in deaths_log:
        if d.get("x") is not None and d.get("y") is not None:
            px, py = to_px(d["x"], d["y"])
            draw.line([(px - 7, py - 7), (px + 7, py + 7)], fill=(255, 50, 50), width=3)
            draw.line([(px - 7, py + 7), (px + 7, py - 7)], fill=(255, 50, 50), width=3)
            draw.text((px + 9, py - 6), f"{int(d.get('time', 0) // 60)}m", fill=(255, 220, 220))

    draw.rectangle([8, 8, 225, 68], fill=(15, 20, 25), outline=(70, 80, 90))
    draw.text((16, 14), "X (красный) — твои смерти", fill=(255, 90, 90))
    draw.text((16, 30), "O (оранж) — варды врага", fill=(255, 170, 50))
    draw.text((16, 46), "O (синий) — ваши варды", fill=(90, 180, 255))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return BufferedInputFile(buf.read(), filename="dotastat_map.png")


# ================= РАЗБОР МАТЧА =================
def build_full_report(match: dict, player: dict, heroes_info: dict[int, dict]) -> tuple[str, list, list, list]:
    lines: list[str] = []
    is_radiant = player.get("isRadiant", True)
    hero_name = heroes_info.get(player.get("hero_id", 0), {}).get("localized_name", "Герой")
    duration = match.get("duration", 0)
    won = player.get("win") == 1

    lines.append(f"<b>{BOT_NAME} • Матч #{match.get('match_id')}</b>")
    lines.append(
        f"Герой: <b>{hero_name}</b> | {'Победа' if won else 'Поражение'} ({fmt_time(duration)})\n"
        f"K/D/A: <b>{player.get('kills')}/{player.get('deaths')}/{player.get('assists')}</b> | "
        f"CS: <b>{player.get('last_hits')}</b> | GPM: <b>{player.get('gold_per_min')}</b>\n"
    )

    purchase_log = player.get("purchase_log") or []
    if purchase_log:
        lines.append("<b>Тайминги ключевых слотов:</b>")
        seen, found = set(), False
        for entry in purchase_log:
            key, t = entry.get("key"), entry.get("time", 0)
            if key in KEY_ITEMS and key not in seen:
                seen.add(key)
                found = True
                title, norm = KEY_ITEMS[key]
                diff = (t / 60) - norm
                tag = f"позже нормы на {diff:.1f} мин" if diff > 2.5 else "в темпе"
                lines.append(f"• <b>{title}</b> — {fmt_time(t)} ({tag}, норма ~{norm}:00)")
        if not found:
            lines.append("• Стандартные кор-артефакты из списка не покупались.")
        lines.append("")

    enemy_obs, ally_obs = [], []
    enemy_roles: set[str] = set()
    for p in match.get("players", []):
        if p.get("isRadiant") != is_radiant:
            enemy_obs.extend(p.get("obs_log") or [])
            enemy_roles.update(heroes_info.get(p.get("hero_id", 0), {}).get("roles", []))
        else:
            ally_obs.extend(p.get("obs_log") or [])

    deaths_log = player.get("deaths_log") or []
    if deaths_log:
        lines.append("<b>Разбор смертей:</b>")
        for d in deaths_log[:7]:
            t = d.get("time", 0)
            killer = clean_npc_name(d.get("key", "неизвестно"))
            dx, dy = d.get("x"), d.get("y")
            under_ward = False
            if dx is not None and dy is not None:
                for w in enemy_obs:
                    wt, wx, wy = w.get("time", -9999), w.get("x"), w.get("y")
                    if wt <= t <= wt + 360 and wx is not None and wy is not None and math.hypot(dx - wx, dy - wy) <= 14:
                        under_ward = True
                        break
            note = " — <b>под вражеским вардом!</b>" if under_ward else ""
            lines.append(f"• <b>{fmt_time(t)}</b> — убил <b>{killer}</b>{note}")
        lines.append("")

    lines.append("<b>Рекомендации против вражеского пика:</b>")
    recs = 0
    for role_tag, (items_str, reason) in COUNTER_ITEMS_BY_TAG.items():
        if role_tag in enemy_roles and recs < 3:
            lines.append(f"• <b>{items_str}</b> ({reason})")
            recs += 1
    if recs == 0:
        lines.append("• Стандартная сборка по темпу игры.")

    return "\n".join(lines), deaths_log, enemy_obs, ally_obs

@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    acc_id = get_user_account(message.from_user.id)
    status = f"Привязан Account ID: <code>{acc_id}</code>" if acc_id else "Account ID пока не привязан."
    inline_rows = []
    if WEBAPP_URL.startswith("https://"):
        inline_rows.append(
            [InlineKeyboardButton(text="📱 Открыть виджет DotaStat", web_app=WebAppInfo(url=f"{WEBAPP_URL}/?acc={acc_id or ''}"))]
        )

    await message.answer(
        f"Привет! Я <b>{BOT_NAME}</b> — твой личный аналитик матчей в Dota 2.\n"
        f"{status}\n\n"
        "Отправь свой <b>Account ID</b> (число из ссылки OpenDota/Dotabuff) или выбери действие в меню:",
        parse_mode="HTML",
        reply_markup=main_menu_kb(message.from_user.id),
    )
    if inline_rows:
        await message.answer(
            "Визуальный дашборд с разбором игр и метой доступен в мини-приложении:",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=inline_rows),
        )


@dp.message(F.text == "🔗 Привязать Account ID")
async def ask_account_id(message: Message) -> None:
    await message.answer("Пришли свой числовой <b>Account ID</b> из Dota 2 (например, <code>123456789</code>).", parse_mode="HTML")


@dp.message(F.text == "📊 Последний матч")
async def btn_last_match(message: Message) -> None:
    acc_id = get_user_account(message.from_user.id)
    if not acc_id:
        await ask_account_id(message)
        return
    await process_match_analysis(message, acc_id, match_id=None)


@dp.message(F.text == "🗂 История 5 матчей")
async def btn_recent_matches(message: Message) -> None:
    acc_id = get_user_account(message.from_user.id)
    if not acc_id:
        await ask_account_id(message)
        return

    async with aiohttp.ClientSession() as session:
        recent = await fetch_json(session, f"{OPENDOTA_API}/players/{acc_id}/recentMatches")
        heroes_raw = await fetch_json(session, f"{OPENDOTA_API}/heroes") or []
        hero_map = {h["id"]: h["localized_name"] for h in heroes_raw if "id" in h}

    if not recent or not isinstance(recent, list):
        await message.answer("Не удалось загрузить матчи. Проверь открытость истории матчей в настройках Dota 2.")
        return

    buttons = []
    for m in recent[:5]:
        m_id = m["match_id"]
        h_name = hero_map.get(m.get("hero_id", 0), "Герой")
        won = (m.get("player_slot", 0) < 128) == m.get("radiant_win", False)
        res = "✅" if won else "❌"
        kda = f"{m.get('kills')}/{m.get('deaths')}/{m.get('assists')}"
        buttons.append([InlineKeyboardButton(text=f"{res} {h_name} ({kda}) — #{m_id}", callback_data=f"analyze:{m_id}")])

    await message.answer("Выбери матч для детального разбора:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("analyze:"))
async def cb_analyze_match(callback: CallbackQuery) -> None:
    acc_id = get_user_account(callback.from_user.id)
    if not acc_id:
        await callback.answer("Сначала привяжи Account ID!", show_alert=True)
        return
    match_id = int(callback.data.split(":")[1])
    await callback.answer("Анализирую матч...")
    await process_match_analysis(callback.message, acc_id, match_id=match_id)


@dp.message(F.text == "🏆 Тир-лист меты")
async def btn_meta_tierlist(message: Message) -> None:
    wait_msg = await message.answer("Загружаю актуальную мету...")
    async with aiohttp.ClientSession() as session:
        stats = await fetch_json(session, f"{OPENDOTA_API}/heroStats")

    if not stats or not isinstance(stats, list):
        await wait_msg.edit_text("Не удалось загрузить статистику.")
        return

    ranked = []
    for h in stats:
        picks = h.get("7_pick", 0) + h.get("8_pick", 0)
        wins = h.get("7_win", 0) + h.get("8_win", 0)
        if picks >= 50:
            ranked.append(((wins / picks) * 100, picks, h.get("localized_name", "Герой")))

    ranked.sort(reverse=True)
    lines = [f"<b>{BOT_NAME} • Топ-10 героев меты (Divine / Immortal):</b>\n"]
    for idx, (wr, picks, name) in enumerate(ranked[:10], 1):
        lines.append(f"{idx}. <b>{name}</b> — {wr:.1f}% WR ({picks} игр)")
    await wait_msg.edit_text("\n".join(lines), parse_mode="HTML")


@dp.message(F.text == "⚔️ Контрпики героя")
async def btn_counterpicks_prompt(message: Message) -> None:
    await message.answer("Напиши: <code>контрпик ИмяГероя</code> (например, <code>контрпик Pudge</code>)", parse_mode="HTML")


@dp.message(F.text.lower().startswith("контрпик "))
async def handle_counterpick(message: Message) -> None:
    query = message.text[9:].strip().lower()
    async with aiohttp.ClientSession() as session:
        heroes = await fetch_json(session, f"{OPENDOTA_API}/heroes") or []
        hero_map = {h["id"]: h["localized_name"] for h in heroes if "id" in h}
        target = next((h for h in heroes if query in h.get("localized_name", "").lower()), None)
        if not target:
            await message.answer("Герой не найден. Пример: <code>контрпик Invoker</code>", parse_mode="HTML")
            return
        matchups = await fetch_json(session, f"{OPENDOTA_API}/heroes/{target['id']}/matchups") or []

    counters = []
    for m in matchups:
        games, wins = m.get("games_played", 0), m.get("wins", 0)
        if games >= 30:
            counters.append((((games - wins) / games) * 100, games, hero_map.get(m["hero_id"], "Герой")))

    counters.sort(reverse=True)
    lines = [f"<b>Лучшие контрпики против {target['localized_name']}:</b>\n"]
    for idx, (wr, games, name) in enumerate(counters[:7], 1):
        lines.append(f"{idx}. <b>{name}</b> — {wr:.1f}% побед ({games} игр)")
    await message.answer("\n".join(lines), parse_mode="HTML")


async def process_match_analysis(message: Message, acc_id: int, match_id: int | None) -> None:
    status_msg = await message.answer("Парсю реплей и строю карту матча (10–20 сек)...")
    async with aiohttp.ClientSession() as session:
        heroes_raw = await fetch_json(session, f"{OPENDOTA_API}/heroes") or []
        heroes_info = {h["id"]: h for h in heroes_raw if "id" in h}

        if match_id is None:
            recent = await fetch_json(session, f"{OPENDOTA_API}/players/{acc_id}/recentMatches")
            if not recent or not isinstance(recent, list):
                await status_msg.edit_text("Матчи не найдены. Проверь ID и открытость истории матчей.")
                return
            match_id = recent[0]["match_id"]

        match_data = await ensure_parsed(session, match_id)
        if not match_data:
            await status_msg.edit_text("Не удалось загрузить данные матча.")
            return

    player_data = next((p for p in match_data.get("players", []) if p.get("account_id") == acc_id), None)
    if not player_data:
        await status_msg.edit_text("Account ID не найден в этом матче.")
        return

    report_text, deaths_log, enemy_obs, ally_obs = build_full_report(match_data, player_data, heroes_info)
    map_file = generate_minimap_image(deaths_log, enemy_obs, ally_obs)

    await status_msg.delete()
    await message.answer_photo(photo=map_file, caption=report_text, parse_mode="HTML")


@dp.message(F.text.regexp(r"^\d+$"))
async def handle_save_id(message: Message) -> None:
    acc_id = int(message.text.strip())
    set_user_account(message.from_user.id, acc_id)
    await message.answer(
        f"✅ Account ID <code>{acc_id}</code> привязан к <b>{BOT_NAME}</b>!",
        parse_mode="HTML",
        reply_markup=main_menu_kb(message.from_user.id),
    )
# ================= ВИДЖЕТ (TELEGRAM MINI APP) =================
WIDGET_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>DotaStat Widget</title>
  <script src="https://telegram.org"></script>
  <style>
    :root { --bg: #0f1419; --card: #19212a; --accent: #ff4c29; --win: #2ecc71; --lose: #e74c3c; --text: #f0f4f8; --muted: #8b9bb4; }
    body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: var(--bg); color: var(--text); padding: 16px; }
    .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; }
    .logo { font-size: 20px; font-weight: 800; letter-spacing: 0.5px; }
    .logo span { color: var(--accent); }
    .search-box { display: flex; gap: 8px; margin-bottom: 16px; }
    input { flex: 1; background: var(--card); border: 1px solid #2c3846; color: #fff; padding: 10px 12px; border-radius: 10px; font-size: 14px; outline: none; }
    button { background: var(--accent); border: none; color: #fff; font-weight: 700; padding: 10px 16px; border-radius: 10px; cursor: pointer; }
    .tabs { display: flex; gap: 8px; margin-bottom: 14px; }
    .tab { flex: 1; background: var(--card); text-align: center; padding: 8px; border-radius: 8px; font-size: 13px; color: var(--muted); cursor: pointer; }
    .tab.active { background: #263240; color: #fff; font-weight: 600; }
    .card { background: var(--card); border-radius: 12px; padding: 12px 14px; margin-bottom: 10px; border-left: 4px solid #34495e; }
    .card.win { border-left-color: var(--win); }
    .card.lose { border-left-color: var(--lose); }
    .row { display: flex; justify-content: space-between; align-items: center; }
    .hero { font-weight: 700; font-size: 15px; }
    .badge { font-size: 12px; font-weight: 700; padding: 2px 8px; border-radius: 6px; }
    .badge.win { background: rgba(46, 204, 113, 0.15); color: var(--win); }
    .badge.lose { background: rgba(231, 76, 60, 0.15); color: var(--lose); }
    .stats { font-size: 13px; color: var(--muted); margin-top: 6px; }
    .mistake { background: rgba(255, 76, 41, 0.12); border: 1px solid rgba(255, 76, 41, 0.35); padding: 8px 10px; border-radius: 8px; font-size: 12px; margin-top: 8px; color: #ffcabd; }
    .loader { text-align: center; color: var(--muted); padding: 24px; font-size: 14px; }
  </style>
</head>
<body>
  <div class="header">
    <div class="logo">Dota<span>Stat</span></div>
    <div style="font-size:12px;color:var(--muted)">Mini App</div>
  </div>
  <div class="search-box">
    <input id="accInput" type="number" placeholder="Введите Account ID..." />
    <button onclick="loadMatches()">Найти</button>
  </div>
  <div class="tabs">
    <div class="tab active" id="tabMatches" onclick="switchTab('matches')">Последние матчи</div>
    <div class="tab" id="tabMeta" onclick="switchTab('meta')">Мета патча</div>
  </div>
  <div id="content"><div class="loader">Введите ваш Account ID выше</div></div>

  <script>
    const tg = window.Telegram?.WebApp;
    if (tg) { tg.ready(); tg.expand(); }

    const params = new URLSearchParams(window.location.search);
    const initialAcc = params.get('acc');
    if (initialAcc) {
      document.getElementById('accInput').value = initialAcc;
      loadMatches();
    }

    function switchTab(tab) {
      document.getElementById('tabMatches').classList.toggle('active', tab === 'matches');
      document.getElementById('tabMeta').classList.toggle('active', tab === 'meta');
      if (tab === 'matches') loadMatches();
      else loadMeta();
    }

    async function loadMatches() {
      const acc = document.getElementById('accInput').value.trim();
      const box = document.getElementById('content');
      if (!acc) { box.innerHTML = '<div class="loader">Укажите Account ID</div>'; return; }
      box.innerHTML = '<div class="loader">Загружаем матчи из OpenDota...</div>';
      try {
        const res = await fetch(`/api/matches?acc=${acc}`);
        const data = await res.json();
        if (!data.matches || !data.matches.length) {
          box.innerHTML = '<div class="loader">Матчи не найдены или профиль скрыт</div>';
          return;
        }
        box.innerHTML = data.matches.map(m => `
          <div class="card ${m.won ? 'win' : 'lose'}">
            <div class="row">
              <div class="hero">${m.hero}</div>
              <div class="badge ${m.won ? 'win' : 'lose'}">${m.won ? 'Победа' : 'Поражение'} • ${m.duration}</div>
            </div>
            <div class="stats">K/D/A: <b>${m.kda}</b> • CS: <b>${m.cs}</b> • GPM: <b>${m.gpm}</b></div>
            ${m.tip ? `<div class="mistake">⚠️ ${m.tip}</div>` : ''}
          </div>
        `).join('');
      } catch (e) {
        box.innerHTML = '<div class="loader">Ошибка загрузки данных</div>';
      }
    }

    async function loadMeta() {
      const box = document.getElementById('content');
      box.innerHTML = '<div class="loader">Загружаем тир-лист...</div>';
      try {
        const res = await fetch('/api/meta');
        const data = await res.json();
        box.innerHTML = data.heroes.map((h, i) => `
          <div class="card">
            <div class="row">
              <div class="hero">#${i+1} ${h.name}</div>
              <div class="badge win">${h.wr}% WR</div>
            </div>
            <div class="stats">Матчей на высоких рангах: ${h.picks}</div>
          </div>
        `).join('');
      } catch (e) {
        box.innerHTML = '<div class="loader">Ошибка загрузки меты</div>';
      }
    }
  </script>
</body>
</html>"""


async def handle_widget_page(request: web.Request) -> web.Response:
    return web.Response(text=WIDGET_HTML, content_type="text/html")


async def handle_api_matches(request: web.Request) -> web.Response:
    acc = request.query.get("acc", "").strip()
    if not acc.isdigit():
        return web.json_response({"matches": []})

    async with aiohttp.ClientSession() as session:
        recent = await fetch_json(session, f"{OPENDOTA_API}/players/{acc}/recentMatches") or []
        heroes = await fetch_json(session, f"{OPENDOTA_API}/heroes") or []
        hero_map = {h["id"]: h["localized_name"] for h in heroes if "id" in h}

    result = []
    for m in recent[:8]:
        won = (m.get("player_slot", 0) < 128) == m.get("radiant_win", False)
        dur_sec = m.get("duration", 0)
        dur_min = max(dur_sec / 60, 1)
        deaths = m.get("deaths", 0)
        cs = m.get("last_hits", 0)
        tip = ""
        if deaths / dur_min >= 0.28:
            tip = f"Много смертей ({deaths} за {int(dur_min)} мин) — проверь позиционку и вижен."
        elif cs / dur_min < 4.5 and dur_min >= 20:
            tip = f"Низкий темп фарма ({cs} CS) — теряется золото между пачками."

        result.append(
            {
                "hero": hero_map.get(m.get("hero_id", 0), "Герой"),
                "won": won,
                "duration": fmt_time(dur_sec),
                "kda": f"{m.get('kills')}/{deaths}/{m.get('assists')}",
                "cs": cs,
                "gpm": m.get("gold_per_min", 0),
                "tip": tip,
            }
        )
    return web.json_response({"matches": result})


async def handle_api_meta(request: web.Request) -> web.Response:
    async with aiohttp.ClientSession() as session:
        stats = await fetch_json(session, f"{OPENDOTA_API}/heroStats") or []
    ranked = []
    for h in stats:
        picks = h.get("7_pick", 0) + h.get("8_pick", 0)
        wins = h.get("7_win", 0) + h.get("8_win", 0)
        if picks >= 50:
            ranked.append({"name": h.get("localized_name", "Герой"), "wr": round((wins / picks) * 100, 1), "picks": picks})
    ranked.sort(key=lambda x: x["wr"], reverse=True)
    return web.json_response({"heroes": ranked[:15]})


async def start_web_server() -> web.AppRunner:
    app = web.Application()
    app.router.add_get("/app", handle_widget_page)
    app.router.add_get("/api/matches", handle_api_matches)
    app.router.add_get("/api/meta", handle_api_meta)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", WEB_PORT)
    await site.start()
    return runner


# ================= ТОЧКА ВХОДА =================
async def main() -> None:
    init_db()
    web_runner = await start_web_server()
    bot = Bot(token=BOT_TOKEN)
    await bot.delete_webhook(drop_pending_updates=True)
    print(f"✅ {BOT_NAME} запущен! Локальный виджет: http://127.0.0.1:{WEB_PORT}/app")
    try:
        await dp.start_polling(bot)
    finally:
        await web_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
