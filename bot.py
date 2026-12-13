import asyncio
import bz2
import logging
import shutil
import json
import tempfile
from pathlib import Path
import os
import re
import html
from collections import defaultdict, deque
import secrets
import time
from urllib.parse import urlencode, urlsplit
from typing import Any, Dict, List, Optional

import aiohttp
import database as dbm
from database import init_database, close_database, get_pool, DatabaseUnavailable
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://1racoon196" + ".github" + ".io/DotaStat")
# Versioned launch URL bypasses Telegram WebView cache after frontend releases.
WEBAPP_LAUNCH_URL = WEBAPP_URL + ("&" if "?" in WEBAPP_URL else "?") + "v=20261213-1"
OPENDOTA_API = "https://api." + "opendota" + ".com/api"
AUTO_MATCH_POLL_SECONDS = max(120, int(os.getenv("AUTO_MATCH_POLL_SECONDS", "300")))
AUTO_MATCH_SCAN_LIMIT = max(1, min(100, int(os.getenv("AUTO_MATCH_SCAN_LIMIT", "50"))))
PORT = int(os.getenv("PORT", "8080"))
AUTH_BASE_URL = os.getenv("AUTH_BASE_URL", "https://dotastat-bot.onrender.com").rstrip("/")
ADMIN_IDS = {883461578} | {int(value) for value in os.getenv("ADMIN_IDS", "").replace(";", ",").split(",") if value.strip().isdigit()}
STEAM_OPENID_URL = "https://steamcommunity.com/openid/login"
STEAM_PENDING: Dict[str, float] = {}
STEAM_CODES: Dict[str, Dict[str, Any]] = {}

logging.basicConfig(level=logging.INFO)
router = Router()

USER_ACCOUNTS: Dict[int, int] = {}
HEROES_CACHE: Dict[int, Dict[str, Any]] = {}

# Playback responses are large; serialize this endpoint on the 512 MB Render instance.
STRATZ_PLAYBACK_SEMAPHORE = asyncio.Semaphore(1)


async def _get_bound_account(user_id: int) -> Optional[int]:
    """Сначала память, затем БД — привязка переживает перезапуск бота."""
    acc_id = USER_ACCOUNTS.get(user_id)
    if acc_id:
        return acc_id
    try:
        acc_id = await dbm.get_steam_account(user_id)
    except Exception:
        logging.exception("Could not load Dota account binding")
        return None
    if acc_id:
        USER_ACCOUNTS[user_id] = int(acc_id)
    return acc_id


class UserStates(StatesGroup):
    waiting_account_id = State()
    waiting_hero_name = State()
    waiting_support_question = State()
    waiting_support_answer = State()


# ================= РАБОТА С OPENDOTA API =================
async def fetch_json(session: aiohttp.ClientSession, url: str) -> Optional[Any]:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if resp.status == 200:
                return await resp.json()
    except Exception as e:
        logging.error(f"OpenDota error: {e}")
    return None


async def get_heroes_map(session: aiohttp.ClientSession) -> Dict[int, Dict[str, Any]]:
    global HEROES_CACHE
    if HEROES_CACHE:
        return HEROES_CACHE
    data = await fetch_json(session, f"{OPENDOTA_API}/heroStats")
    if isinstance(data, list):
        HEROES_CACHE = {h["id"]: h for h in data}
    return HEROES_CACHE


def format_duration(seconds: int) -> str:
    mins, secs = divmod(seconds, 60)
    return f"{mins}:{secs:02d}"


# ================= КЛАВИАТУРЫ =================
def main_menu_kb(user_id: int) -> InlineKeyboardMarkup:
    # Главное меню намеренно упрощено до трёх основных действий.
    app_link = WEBAPP_LAUNCH_URL
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📱 Открыть DotaStat Mini App", web_app=WebAppInfo(url=app_link))],
        [InlineKeyboardButton(text="❓ Частые вопросы", callback_data="faq_home")],
        [InlineKeyboardButton(text="🛟 Техническая поддержка", callback_data="support_ask")],
    ])
# ================= ОБРАБОТЧИКИ TELEGRAM-БОТА =================
@router.message(CommandStart())
async def cmd_start(message: Message):
    if (message.text or "").strip().endswith(" support"):
        await message.answer("🛟 <b>Центр поддержки DotaStat</b>\n\nВыбери частый вопрос или задай свой — я передам его специалисту.", reply_markup=faq_home_kb(), parse_mode="HTML")
        return
    await message.answer(
        "👋 <b>Добро пожаловать в DotaStat!</b>\n\n"
        "Твой помощник для статистики и разбора матчей Dota 2.\n"
        "🧪 <i>Бета-версия: некоторые функции ещё тестируются и могут работать нестабильно.</i>\n\n"
        "Выбери нужный раздел ниже:",
        reply_markup=main_menu_kb(message.from_user.id),
        parse_mode="HTML",
    )



# ================= ЦЕНТР ПОДДЕРЖКИ =================
def faq_home_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📱 Что такое DotaStat?", callback_data="faq_about")],
        [InlineKeyboardButton(text="🔐 Как подключить Steam?", callback_data="faq_steam")],
        [InlineKeyboardButton(text="🎮 Где найти свои матчи?", callback_data="faq_matches")],
        [InlineKeyboardButton(text="📊 Что показывает разбор игры?", callback_data="faq_analysis")],
        [InlineKeyboardButton(text="🧪 О бета-версии", callback_data="faq_beta")],
        [InlineKeyboardButton(text="🛟 Нужна помощь специалиста", callback_data="support_ask")],
    ])


FAQ_ANSWERS = {
    "faq_about": (
        "✨ <b>DotaStat</b> — помощник для разбора твоих игр в Dota 2. "
        "В Mini App можно открыть профиль, посмотреть историю матчей и изучить статистику, "
        "а для поддерживаемых матчей — перейти к более подробному разбору."
    ),
    "faq_steam": (
        "🔐 Чтобы начать, открой Mini App кнопкой в главном меню и подключи свой Steam-профиль. "
        "Убедись, что выбран нужный аккаунт. Если не получается войти или привязать профиль, "
        "напиши в техническую поддержку."
    ),
    "faq_matches": (
        "🎮 После подключения профиля открой раздел матчей в Mini App. "
        "История может обновляться с задержкой. Проверь, что история матчей Dota 2 доступна "
        "для просмотра и что ты подключил правильный Steam-аккаунт."
    ),
    "faq_analysis": (
        "📊 В разборе игры DotaStat собирает доступную статистику матча: показатели героев, "
        "экономику, ключевые события и другие игровые данные. Набор деталей зависит от того, "
        "доступен ли реплей и какие данные удалось обработать."
    ),
    "faq_beta": (
        "🧪 <b>DotaStat сейчас находится в бета-версии.</b> Некоторые функции могут работать "
        "нестабильно, отдельные матчи или показатели могут быть недоступны, а интерфейс и "
        "аналитика продолжают улучшаться. Спасибо, что тестируешь проект и помогаешь нам "
        "становиться лучше! Если заметил ошибку — сообщи нам через техническую поддержку."
    ),
}


@router.callback_query(F.data == "faq_home")
async def cb_faq_home(callback: CallbackQuery):
    await callback.message.answer(
        "📚 <b>Центр знаний DotaStat</b>\n\n"
        "Рады видеть тебя! Здесь собрали ответы о приложении и его возможностях. "
        "Выбери интересующую тему ниже.\n\n"
        "🧪 <i>Напоминаем: проект находится в бета-версии, поэтому некоторые функции "
        "могут работать неидеально.</i>",
        reply_markup=faq_home_kb(),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data.startswith("faq_"))
async def cb_support_faq(callback: CallbackQuery):
    answer = FAQ_ANSWERS.get(callback.data)
    if answer:
        await callback.message.answer(
            answer,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📚 К другим вопросам", callback_data="faq_home")],
                [InlineKeyboardButton(text="🛟 Написать специалисту", callback_data="support_ask")],
            ]),
            parse_mode="HTML",
        )
    await callback.answer()


@router.message(Command("faq"))
async def cmd_faq(message: Message):
    await message.answer(
        "📚 <b>Центр знаний DotaStat</b>\n\n"
        "Здесь собрали короткие ответы о приложении. Выбери тему ниже.\n\n"
        "🧪 <i>DotaStat находится в бета-версии: некоторые функции могут работать нестабильно.</i>",
        reply_markup=faq_home_kb(),
        parse_mode="HTML",
    )


@router.message(Command("support"))
async def cmd_support(message: Message, state: FSMContext):
    await state.set_state(UserStates.waiting_support_question)
    await message.answer(
        "🛟 <b>Техническая поддержка DotaStat</b>\n\n"
        "Опиши свою проблему одним сообщением — мы перешлём её специалисту. "
        "Когда администратор подготовит ответ, бот пришлёт его сюда.\n\n"
        "🧪 Проект пока в бета-версии. Если столкнулся с ошибкой, по возможности укажи, "
        "что именно нажимал и что произошло.",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "support_home")
async def cb_support_home(callback: CallbackQuery):
    await callback.message.answer(
        "📚 <b>Центр знаний DotaStat</b>",
        reply_markup=faq_home_kb(),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "support_ask")
async def cb_support_ask(callback: CallbackQuery, state: FSMContext):
    await state.set_state(UserStates.waiting_support_question)
    await callback.message.answer("🛟 <b>Техническая поддержка DotaStat</b>\n\nОпиши свою проблему одним сообщением — мы перешлём её специалисту. Когда администратор ответит, бот пришлёт ответ сюда.\n\n🧪 <i>Сейчас DotaStat в бета-версии. Если можешь, укажи шаги, после которых возникла ошибка.</i>", parse_mode="HTML")
    await callback.answer()


@router.message(UserStates.waiting_support_question)
async def process_support_question(message: Message, state: FSMContext, bot: Bot):
    question = (message.text or message.caption or "").strip()
    if not question:
        await message.answer("Пожалуйста, отправь вопрос текстом.")
        return
    if len(question) > 3500:
        await message.answer("Сообщение слишком длинное. Сократи вопрос до 3500 символов.")
        return
    user = message.from_user
    try:
        ticket_id = await dbm.create_ticket(user.id, user.username or "", user.full_name or "", question)
    except DatabaseUnavailable:
        await state.clear()
        await message.answer("⚠️ Сейчас не получается сохранить обращение (база данных недоступна). Попробуй чуть позже.")
        return
    await state.clear()
    await message.answer(f"✅ Обращение #{ticket_id} принято.\n\n<b>Перенаправляю специалисту.</b> Ответ придёт сюда в этот чат.", parse_mode="HTML")
    if not ADMIN_IDS:
        logging.error("SUPPORT: ADMIN_IDS is empty; ticket #%s saved but not forwarded", ticket_id)
        await message.answer("Сейчас специалисты не подключены к уведомлениям. Обращение сохранено, но ответ может задержаться.")
        return
    admin_text = (
        f"🆕 <b>Новое обращение #{ticket_id}</b>\n"
        f"От: {html.escape(user.full_name or 'Пользователь')} "
        f"(@{html.escape(user.username or 'нет username')})\n"
        f"Telegram ID: <code>{user.id}</code>\n\n"
        f"{html.escape(question)}"
    )
    admin_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"✉️ Ответить на #{ticket_id}", callback_data=f"support_answer:{ticket_id}")]
    ])
    delivered = 0
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, admin_text, parse_mode="HTML", reply_markup=admin_kb)
            delivered += 1
        except Exception:
            logging.exception("Could not notify support admin %s", admin_id)
    if not delivered:
        await message.answer("Не удалось уведомить специалистов автоматически. Попробуй позже или напиши @dotastatick_bot ещё раз.")


@router.callback_query(F.data.startswith("support_answer:"))
async def cb_support_answer(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Отвечать на обращения могут только администраторы.", show_alert=True)
        return
    try:
        ticket_id = int(callback.data.split(":", 1)[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректный номер обращения.", show_alert=True)
        return
    try:
        ticket = await dbm.get_ticket(ticket_id)
    except DatabaseUnavailable:
        await callback.answer("База данных недоступна, попробуй позже.", show_alert=True)
        return
    if not ticket or ticket["status"] not in ("open", "reviewing"):
        await callback.answer("Обращение уже закрыто или не найдено.", show_alert=True)
        return
    await state.set_state(UserStates.waiting_support_answer)
    await state.update_data(support_ticket_id=ticket_id)
    await callback.message.answer(f"✍️ Напиши ответ для обращения #{ticket_id}. Ответ появится в приложении DotaStat, в разделе «Мои обращения».")
    await callback.answer()


@router.message(UserStates.waiting_support_answer)
async def process_support_answer(message: Message, state: FSMContext, bot: Bot):
    if message.from_user.id not in ADMIN_IDS:
        await state.clear()
        return
    answer = (message.text or "").strip()
    if not answer:
        await message.answer("Ответ должен быть текстовым сообщением.")
        return
    data = await state.get_data()
    ticket_id = int(data.get("support_ticket_id", 0))
    try:
        ticket = await dbm.get_ticket(ticket_id)
        if not ticket or ticket["status"] not in ("open", "reviewing"):
            await state.clear()
            await message.answer("Обращение уже закрыто или не найдено.")
            return
        await dbm.answer_ticket(ticket_id, answer)
    except DatabaseUnavailable:
        await message.answer("База данных недоступна, ответ не сохранён. Попробуй позже.")
        return
    try:
        await bot.send_message(
            ticket["user_id"],
            f"🔔 Уведомление! На ваше обращение #{ticket_id} поступил ответ специалиста.\n\n📩 Ответ доступен в приложении DotaStat → «Поддержка» → «Мои обращения». Сам ответ находится только в приложении."
        )
    except Exception:
        logging.exception("Could not notify user that support ticket %s has been answered", ticket_id)
    await message.answer(f"✅ Ответ по обращению #{ticket_id} сохранён. Пользователь увидит его в приложении DotaStat.")
    await state.clear()


@router.message(Command("support_open"))
async def cmd_support_open(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    try:
        rows = await dbm.open_tickets(20)
    except DatabaseUnavailable:
        await message.answer("База данных недоступна.")
        return
    if not rows:
        await message.answer("Открытых обращений нет.")
        return
    for row in rows:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"Ответить #{row['id']}", callback_data=f"support_answer:{row['id']}")]
        ])
        await message.answer(
            f"🆕 <b>Обращение #{row['id']}</b>\nОт: {html.escape(row['display_name'] or '')} (ID <code>{row['user_id']}</code>)\n{html.escape(row['question'][:2500])}",
            parse_mode="HTML", reply_markup=kb
        )



@router.callback_query(F.data == "bind_acc")
async def cb_bind_acc(callback: CallbackQuery, state: FSMContext):
    await state.set_state(UserStates.waiting_account_id)
    await callback.message.answer(
        "✍️ Отправь свой числовой <b>Account ID</b> из Dota 2 (например: <code>1288113030</code>):",
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(UserStates.waiting_account_id)
async def process_account_id(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if not text.isdigit() or not (1 <= int(text) <= 0xFFFFFFFF):
        await message.answer("❌ Введи корректный числовой Account ID Dota 2 (от 1 до 4294967295):")
        return
    acc_id = int(text)
    USER_ACCOUNTS[message.from_user.id] = acc_id
    try:
        await dbm.save_steam_account(message.from_user.id, acc_id)
    except Exception:
        logging.exception("Could not persist Dota account binding")
    await state.clear()
    await message.answer(
        f"✅ Профиль <code>{acc_id}</code> привязан! Открывай Mini App:",
        reply_markup=main_menu_kb(message.from_user.id),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "my_matches")
async def cb_my_matches(callback: CallbackQuery):
    acc_id = await _get_bound_account(callback.from_user.id)
    if not acc_id:
        await callback.answer("Сначала привяжи аккаунт или зайди в Mini App!", show_alert=True)
        return
    await callback.answer("Загружаем матчи...")
    async with aiohttp.ClientSession() as session:
        heroes = await get_heroes_map(session)
        matches = await fetch_json(session, f"{OPENDOTA_API}/players/{acc_id}/recentMatches")

    if not matches or not isinstance(matches, list):
        await callback.message.answer("⚠️ Матчи не найдены. Проверь, открыта ли история матчей в Dota 2.")
        return

    buttons = []
    for m in matches[:6]:
        h_name = heroes.get(m.get("hero_id"), {}).get("localized_name", "Герой")
        won = (m.get("player_slot", 0) < 128) == m.get("radiant_win")
        icon = "🟢" if won else "🔴"
        kda = f"{m.get('kills')}/{m.get('deaths')}/{m.get('assists')}"
        buttons.append([InlineKeyboardButton(
            text=f"{icon} {h_name} ({kda}) • {format_duration(m.get('duration', 0))}",
            callback_data=f"match_{m.get('match_id')}_{m.get('hero_id')}",
        )])

    await callback.message.answer(
        "🎮 <b>Последние матчи (нажми для разбора):</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
        parse_mode="HTML",
    )


async def _send_replay_coach_report(message: Message, match_id: int, hero_id: int, hero_name: str) -> None:
    try:
        if match_id not in REPLAY_RESULTS:
            await _run_replay_parse(match_id)
        data = REPLAY_RESULTS.get(match_id) or {}
        report = data.get("coach_report") or {}
        players = report.get("players") or []
        player = next((p for p in players if int(p.get("hero_id") or 0) == hero_id), None)
        if not player:
            await message.answer(
                "Реплей удалось обработать, но парсер не смог надёжно сопоставить твоего героя с игроком. "
                "Я не буду придумывать персональные выводы. Попробуй другой матч."
            )
            return

        stats = player.get("stats") or {}
        lines = [
            f"📋 <b>Разбор реплея: {html.escape(hero_name)}</b>",
            f"⚔️ K/D/A: <b>{stats.get('kills', 0)}/{stats.get('deaths', 0)}/{stats.get('assists', 0)}</b>",
        ]
        for label, key in (("GPM", "gpm"), ("XPM", "xpm"), ("Добивания", "last_hits"), ("Net worth", "net_worth")):
            value = stats.get(key)
            if value is not None:
                lines.append(f"{label}: <b>{html.escape(str(round(float(value))))}</b>")
        lines.append("")
        insights = player.get("insights") or []
        if insights:
            lines.append("🔎 <b>Наблюдения по данным реплея</b>")
            for insight in insights[:6]:
                lines.append(f"\n<b>{html.escape(str(insight.get('title') or 'Наблюдение'))}</b>")
                if insight.get("evidence"):
                    evidence = ", ".join(
                        f"{html.escape(str(k))}: {html.escape(str(v))}"
                        for k, v in insight["evidence"].items() if v is not None
                    )
                    if evidence:
                        lines.append(f"<i>Данные: {evidence}</i>")
                if insight.get("explanation"):
                    lines.append(html.escape(str(insight["explanation"])))
                if insight.get("recommendation"):
                    lines.append("👉 " + html.escape(str(insight["recommendation"])))
        else:
            lines.append("По этому игроку не найдено достаточно подтверждённых сигналов для персональных советов.")
        evidence = report.get("evidence") or {}
        lines.append(
            f"\n<i>Источник: реплей .dem · игроков: {evidence.get('players', 0)} · "
            f"драк: {evidence.get('fights', 0)} · объектов: {evidence.get('objectives', 0)}.</i>"
        )
        await message.answer("\n".join(lines), parse_mode="HTML")
    except Exception:
        logging.exception("Telegram replay coach failed for match %s", match_id)
        await message.answer(
            "Не удалось построить разбор этого матча. Возможно, Valve уже удалила реплей "
            "или он недоступен для скачивания. Я не буду заменять его общими советами по KDA."
        )


@router.callback_query(F.data.startswith("match_"))
async def cb_match_detail(callback: CallbackQuery):
    try:
        parts = (callback.data or "").split("_")
        if len(parts) != 3:
            raise ValueError("Invalid callback payload")
        match_id, hero_id = int(parts[1]), int(parts[2])
        if match_id <= 0 or hero_id <= 0:
            raise ValueError("Invalid match or hero ID")
    except (TypeError, ValueError, IndexError):
        await callback.answer("Не удалось распознать матч. Открой список матчей заново.", show_alert=True)
        return
    if not await _get_bound_account(callback.from_user.id):
        await callback.answer("Сначала привяжи Steam-аккаунт.", show_alert=True)
        return
    await callback.answer("Запускаем анализ настоящего реплея…")
    async with aiohttp.ClientSession() as session:
        heroes = await get_heroes_map(session)
    hero_name = heroes.get(hero_id, {}).get("localized_name", "Герой")
    status = await callback.message.answer(
        f"🎬 Загружаю и анализирую реплей матча <code>{match_id}</code>. "
        "Это может занять несколько минут. Если реплей недоступен, сообщу об этом без выдуманных советов."
    )
    task = asyncio.create_task(_send_replay_coach_report(status, match_id, hero_id, hero_name))
    REPLAY_TASKS.add(task)
    task.add_done_callback(REPLAY_TASKS.discard)


@router.callback_query(F.data == "meta_heroes")
async def cb_meta_heroes(callback: CallbackQuery):
    await callback.answer("Загружаем мету...")
    async with aiohttp.ClientSession() as session:
        heroes = await get_heroes_map(session)
    ranked = []
    for h in heroes.values():
        picks = h.get("7_pick", 0) + h.get("8_pick", 0)
        wins = h.get("7_win", 0) + h.get("8_win", 0)
        if picks >= 50:
            ranked.append((h.get("localized_name", "?"), (wins / picks) * 100))
    ranked.sort(key=lambda x: x[1], reverse=True)
    lines = [f"{i}. <b>{n}</b> — <code>{w:.1f}%</code> WR" for i, (n, w) in enumerate(ranked[:10], 1)]
    await callback.message.answer("🔥 <b>Топ-10 героев меты:</b>\n\n" + "\n".join(lines), parse_mode="HTML")


@router.callback_query(F.data == "counter_pick")
async def cb_counter_pick(callback: CallbackQuery, state: FSMContext):
    await state.set_state(UserStates.waiting_hero_name)
    await callback.message.answer("🛡 Напиши имя вражеского героя на английском (например: <code>Pudge</code>):", parse_mode="HTML")
    await callback.answer()


@router.message(UserStates.waiting_hero_name)
async def process_hero_counter(message: Message, state: FSMContext):
    query = (message.text or "").strip().lower()
    async with aiohttp.ClientSession() as session:
        heroes = await get_heroes_map(session)
        target = next((h for h in heroes.values() if query in h.get("localized_name", "").lower()), None)
        if not target:
            await message.answer("❌ Герой не найден. Попробуй ещё раз (например: <code>Invoker</code>):", parse_mode="HTML")
            return
        matchups = await fetch_json(session, f"{OPENDOTA_API}/heroes/{target['id']}/matchups")

    await state.clear()
    if not matchups:
        await message.answer("⚠️ Нет данных по контрпикам.")
        return

    counters = []
    for m in matchups:
        gp = m.get("games_played", 0)
        if gp >= 30:
            c_name = heroes.get(m["hero_id"], {}).get("localized_name", "Герой")
            counters.append((c_name, ((gp - m.get("wins", 0)) / gp) * 100))
    counters.sort(key=lambda x: x[1], reverse=True)
    lines = [f"{i}. <b>{n}</b> — <code>{w:.1f}%</code> WR" for i, (n, w) in enumerate(counters[:7], 1)]
    await message.answer(f"🎯 <b>Лучшие контрпики против {target['localized_name']}:</b>\n\n" + "\n".join(lines), parse_mode="HTML")


# ================= DOTA 2 REPLAY PARSER API =================
REPLAY_JOBS: Dict[int, Dict[str, Any]] = {}
REPLAY_RESULTS: Dict[int, Dict[str, Any]] = {}
REPLAY_TASKS = set()
REPLAY_SEMAPHORE = asyncio.Semaphore(1)
MAX_REPLAY_CACHE = 3
REPLAY_LAST_REQUEST: Dict[str, float] = {}


def _webapp_origin() -> str:
    parsed = urlsplit(WEBAPP_URL)
    return parsed.scheme + "://" + parsed.netloc


def _replay_cors_headers() -> Dict[str, str]:
    return {"Access-Control-Allow-Origin": _webapp_origin(), "Vary": "Origin", "Cache-Control": "no-store"}


def _serialize_replay_frames(demo_path: Path) -> Dict[str, Any]:
    import gem

    frames = gem.parse_to_dataframe(str(demo_path), include=["analysis"])
    from match_analyzer import build_coach_report
    payload: Dict[str, Any] = {"match_id": int(demo_path.stem), "tables": {}, "sampling": {}}
    for name, frame in frames.items():
        if not hasattr(frame, "to_json"):
            continue
        row_count = len(frame)
        limit = 25000 if name == "positions" else 12000 if name in {"combat_log", "events"} else 5000
        if row_count > limit and name == "positions":
            time_col = next((c for c in frame.columns if str(c).lower() in {"time", "tick", "t", "seconds", "game_time"}), None)
            if time_col is not None:
                unique_times = frame[time_col].dropna().drop_duplicates().sort_values()
                step = max(1, (len(unique_times) * 10 + limit - 1) // limit)
                keep_times = set(unique_times.iloc[::step].tolist())
                frame = frame[frame[time_col].isin(keep_times)]
            else:
                step = (row_count + limit - 1) // limit
                frame = frame.iloc[::step]
            payload["sampling"][name] = {"original_rows": row_count, "returned_rows": len(frame), "sample_step": step, "preserves_player_rows_per_sample": time_col is not None}
        elif row_count > limit:
            step = (row_count + limit - 1) // limit
            frame = frame.iloc[::step]
            payload["sampling"][name] = {"original_rows": row_count, "returned_rows": len(frame), "every_nth_row": step}
        payload["tables"][name] = json.loads(frame.to_json(orient="records"))
    payload["coach_report"] = build_coach_report(frames, int(demo_path.stem))
    return payload


def _download_and_parse_replay(match_id: int) -> Dict[str, Any]:
    import gem
    with tempfile.TemporaryDirectory(prefix=f"dotastat-{match_id}-") as tmp:
        gem.fetch_replay(match_id, tmp)
        candidates = list(Path(tmp).rglob("*.dem"))
        if not candidates:
            raise RuntimeError("OpenDota не вернула распакованный .dem-файл. Возможно, реплей уже недоступен.")
        result = _serialize_replay_frames(candidates[0])
        result["match_id"] = match_id
        return result


def _decompress_uploaded_replay(source: Path, destination: Path) -> None:
    # Защита от bz2-бомб: ограничиваем и сжатый, и распакованный размер.
    max_output_bytes = 512 * 1024 * 1024
    written = 0
    with bz2.open(source, "rb") as compressed, destination.open("wb") as output:
        while True:
            chunk = compressed.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > max_output_bytes:
                raise ValueError("Распакованный реплей слишком большой (лимит 512 МБ).")
            output.write(chunk)


async def _persist_replay_analysis(match_id: int, data: Dict[str, Any]) -> None:
    """Best-effort durable storage; the in-memory result remains available if DB is offline."""
    try:
        await dbm.save_match_analysis(match_id, None, data)
        logging.info("Persisted replay analysis for match %s", match_id)
    except Exception:
        logging.exception("Could not persist replay analysis for match %s", match_id)


async def _run_uploaded_replay(match_id: int, demo_path: Path, work_dir: Path) -> None:
    async with REPLAY_SEMAPHORE:
        REPLAY_JOBS[match_id] = {"status": "processing", "message": "Разбираем загруженный реплей Dota 2"}
        try:
            data = await asyncio.to_thread(_serialize_replay_frames, demo_path)
            data["match_id"] = match_id
            data["replay_source"] = "uploaded"
            REPLAY_RESULTS[match_id] = data
            await _persist_replay_analysis(match_id, data)
            REPLAY_JOBS[match_id] = {
                "status": "ready",
                "message": "Реплей разобран",
                "tables": list(data.get("tables", {}).keys()),
                "sampling": data.get("sampling", {}),
            }
            while len(REPLAY_RESULTS) > MAX_REPLAY_CACHE:
                oldest = next(iter(REPLAY_RESULTS))
                REPLAY_RESULTS.pop(oldest, None)
                REPLAY_JOBS.pop(oldest, None)
        except Exception as exc:
            logging.exception("Uploaded replay parsing failed for match %s", match_id)
            REPLAY_JOBS[match_id] = {"status": "error", "message": str(exc)[:400]}
        finally:
            await asyncio.to_thread(shutil.rmtree, work_dir, True)


async def handle_replay_upload(request: web.Request) -> web.Response:
    if request.headers.get("Origin", "") != _webapp_origin():
        return web.json_response({"error": "origin_not_allowed"}, status=403, headers=_replay_cors_headers())
    try:
        match_id = int(request.match_info.get("match_id", ""))
        if match_id <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return web.json_response({"error": "invalid_match_id"}, status=400, headers=_replay_cors_headers())

    max_bytes = 512 * 1024 * 1024
    if request.content_length and request.content_length > max_bytes:
        return web.json_response({"status": "error", "message": "Файл слишком большой. Максимум — 512 МБ."}, status=413, headers=_replay_cors_headers())
    if REPLAY_JOBS.get(match_id, {}).get("status") in {"queued", "processing"}:
        return web.json_response({"status": "busy", "message": "Этот матч уже обрабатывается."}, status=409, headers=_replay_cors_headers())

    work_dir = Path(tempfile.mkdtemp(prefix=f"dotastat-upload-{match_id}-"))
    source_path = work_dir / "upload"
    try:
        multipart = await request.multipart()
        part = await multipart.next()
        if part is None or part.name != "replay" or not part.filename:
            raise ValueError("Выбери файл реплея .dem или .dem.bz2.")
        filename = part.filename.lower()
        if not (filename.endswith(".dem") or filename.endswith(".dem.bz2") or filename.endswith(".bz2")):
            raise ValueError("Поддерживаются только файлы .dem и .dem.bz2.")
        written = 0
        with source_path.open("wb") as output:
            while True:
                chunk = await part.read_chunk(size=1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise ValueError("Файл слишком большой. Максимум — 512 МБ.")
                output.write(chunk)
        if written < 1024:
            raise ValueError("Файл реплея пустой или повреждён.")
        if filename.endswith(".bz2"):
            demo_path = work_dir / f"{match_id}.dem"
            await asyncio.to_thread(_decompress_uploaded_replay, source_path, demo_path)
            source_path.unlink(missing_ok=True)
        else:
            demo_path = work_dir / f"{match_id}.dem"
            source_path.rename(demo_path)
        REPLAY_JOBS[match_id] = {"status": "queued", "message": "Файл загружен, начинаем разбор"}
        task = asyncio.create_task(_run_uploaded_replay(match_id, demo_path, work_dir))
        REPLAY_TASKS.add(task)
        task.add_done_callback(REPLAY_TASKS.discard)
        return web.json_response(REPLAY_JOBS[match_id], status=202, headers=_replay_cors_headers())
    except (ValueError, OSError, EOFError) as exc:
        await asyncio.to_thread(shutil.rmtree, work_dir, True)
        return web.json_response({"status": "error", "message": str(exc)[:300]}, status=400, headers=_replay_cors_headers())
    except Exception:
        logging.exception("Replay upload failed for match %s", match_id)
        await asyncio.to_thread(shutil.rmtree, work_dir, True)
        return web.json_response({"status": "error", "message": "Не удалось принять файл реплея."}, status=500, headers=_replay_cors_headers())


async def _run_replay_parse(match_id: int) -> None:
    async with REPLAY_SEMAPHORE:
        REPLAY_JOBS[match_id] = {"status": "processing", "message": "Скачиваем и разбираем реплей Dota 2"}
        try:
            data = await asyncio.to_thread(_download_and_parse_replay, match_id)
            REPLAY_RESULTS[match_id] = data
            await _persist_replay_analysis(match_id, data)
            REPLAY_JOBS[match_id] = {"status": "ready", "message": "Реплей разобран", "tables": list(data.get("tables", {}).keys()), "sampling": data.get("sampling", {})}
            while len(REPLAY_RESULTS) > MAX_REPLAY_CACHE:
                oldest = next(iter(REPLAY_RESULTS))
                REPLAY_RESULTS.pop(oldest, None)
                REPLAY_JOBS.pop(oldest, None)
        except Exception as exc:
            logging.exception("Replay parsing failed for match %s", match_id)
            REPLAY_JOBS[match_id] = {"status": "error", "message": str(exc)[:400]}


async def handle_stratz_playback(request: web.Request) -> web.Response:
    """Limit concurrent STRATZ playback processing to protect the small Render instance."""
    if STRATZ_PLAYBACK_SEMAPHORE.locked():
        return web.json_response(
            {"status": "busy", "message": "Сейчас обрабатывается другой Playback. Повтори запрос через несколько секунд."},
            status=429,
            headers=_replay_cors_headers(),
        )
    async with STRATZ_PLAYBACK_SEMAPHORE:
        return await _handle_stratz_playback(request)


async def _handle_stratz_playback(request: web.Request) -> web.Response:
    """Return STRATZ parsed playback as normalized position/event rows for the web viewer."""
    if request.headers.get("Origin", "") != _webapp_origin():
        return web.json_response({"error": "origin_not_allowed"}, status=403, headers=_replay_cors_headers())
    try:
        match_id = int(request.match_info.get("match_id", ""))
        if match_id <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return web.json_response({"error": "invalid_match_id"}, status=400, headers=_replay_cors_headers())

    token = os.getenv("STRATZ_API_TOKEN", "").strip()
    if not token:
        return web.json_response({
            "status": "not_configured",
            "message": "STRATZ API token is not configured on the server."
        }, status=503, headers=_replay_cors_headers())

    query = """
    query MatchPlayback($matchId: Long!, $steamAccountId: Long) {
      match(id: $matchId) {
        id
        parsedDateTime
        statsDateTime
        durationSeconds
        gameVersionId
        players(steamAccountId: $steamAccountId) {
          matchId
          steamAccountId
          playerSlot
          heroId
          position
          playbackData {
            playerUpdatePositionEvents { time x y }
            killEvents { time target byAbility byItem positionX positionY }
            deathEvents { time attacker target byAbility byItem positionX positionY }
            purchaseEvents { time itemId }
            abilityUsedEvents { time abilityId attacker target }
            abilityLearnEvents { time abilityId levelObtained level isUltimate isTalent isMaxLevel }
          }
        }
        playbackData {
          wardEvents { indexId time positionX positionY fromPlayer wardType action playerDestroyed }
        }
      }
    }
    """
    timeout = aiohttp.ClientTimeout(total=35, connect=8)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                "https://api.stratz.com/graphql",
                json={"query": query, "variables": {"matchId": str(match_id), "steamAccountId": None}},
                headers={"Authorization": "Bearer " + token, "Content-Type": "application/json", "User-Agent": "DotaStat/1.0"}
            ) as response:
                if response.status != 200:
                    logging.warning("STRATZ playback HTTP %s for match %s", response.status, match_id)
                    return web.json_response({"status": "provider_error", "message": "STRATZ API returned HTTP " + str(response.status)}, status=502, headers=_replay_cors_headers())

                # Bound the decompressed upstream payload before JSON decoding. A single
                # unusually large replay must not consume the Render instance's RAM.
                max_response_bytes = 32 * 1024 * 1024
                raw_body = await response.content.read(max_response_bytes + 1)
                if len(raw_body) > max_response_bytes:
                    logging.warning("STRATZ playback response exceeded %s bytes for match %s", max_response_bytes, match_id)
                    return web.json_response(
                        {"status": "provider_error", "message": "STRATZ вернул слишком большой объём данных для обработки."},
                        status=502,
                        headers=_replay_cors_headers(),
                    )
                try:
                    body = json.loads(raw_body)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    logging.warning("STRATZ playback returned invalid JSON for match %s", match_id)
                    return web.json_response(
                        {"status": "provider_error", "message": "STRATZ вернул некорректный ответ."},
                        status=502,
                        headers=_replay_cors_headers(),
                    )
                finally:
                    del raw_body
    except Exception:
        logging.exception("STRATZ playback request failed for match %s", match_id)
        return web.json_response({"status": "provider_error", "message": "STRATZ playback request failed."}, status=502, headers=_replay_cors_headers())

    if body.get("errors"):
        logging.warning("STRATZ GraphQL errors for match %s: %s", match_id, str(body["errors"])[:1200])
        return web.json_response({"status": "provider_error", "message": "STRATZ не вернул данные Playback для этого матча."}, status=502, headers=_replay_cors_headers())
    match = (body.get("data") or {}).get("match")
    if not match:
        return web.json_response({"status": "unavailable", "message": "STRATZ пока не располагает данными этого матча."}, status=404, headers=_replay_cors_headers())

    # Keep the normalized response bounded even when STRATZ returns dense playback.
    max_positions_per_player = 6000
    max_events = 12000
    positions, events, players = [], [], []
    positions_sampled = False
    events_truncated = False
    for player in match.get("players") or []:
        slot = player.get("playerSlot")
        hero_id = player.get("heroId")
        playback = player.get("playbackData") or {}
        player_info = {"player_slot": slot, "hero_id": hero_id, "steam_account_id": player.get("steamAccountId"),
                       "position": player.get("position")}
        players.append(player_info)

        points = playback.get("playerUpdatePositionEvents") or []
        step = max(1, (len(points) + max_positions_per_player - 1) // max_positions_per_player)
        if step > 1:
            positions_sampled = True
        for point_index, point in enumerate(points):
            if point_index % step != 0 and point_index != len(points) - 1:
                continue
            if point.get("time") is None or point.get("x") is None or point.get("y") is None:
                continue
            positions.append({"time": float(point["time"]), "x": float(point["x"]), "y": float(point["y"]),
                              "player_slot": slot, "hero_id": hero_id})

        for kind in ("killEvents", "deathEvents", "purchaseEvents", "abilityUsedEvents", "abilityLearnEvents"):
            for event in playback.get(kind) or []:
                if len(events) >= max_events:
                    events_truncated = True
                    break
                item = dict(event)
                item["event_type"] = kind
                item["player_slot"] = slot
                item["hero_id"] = hero_id
                events.append(item)
            if events_truncated:
                break

    if not events_truncated:
        for ward in ((match.get("playbackData") or {}).get("wardEvents") or []):
            if len(events) >= max_events:
                events_truncated = True
                break
            item = dict(ward)
            item["event_type"] = "wardEvents"
            events.append(item)

    if not positions:
        return web.json_response({"status": "unavailable", "message": "STRATZ вернул матч, но не вернул координаты игроков."}, status=404, headers=_replay_cors_headers())
    positions.sort(key=lambda row: row["time"])
    events.sort(key=lambda row: float(row.get("time") or 0))
    return web.json_response({
        "status": "ready",
        "source": "STRATZ Playback API",
        "match_id": match_id,
        "duration_seconds": match.get("durationSeconds"),
        "players": players,
        "tables": {"positions": positions},
        "events": events,
        "positions_sampled": positions_sampled,
        "events_truncated": events_truncated,
        "parsed_at": match.get("parsedDateTime"),
    }, headers=_replay_cors_headers())


async def handle_replay_parse(request: web.Request) -> web.Response:
    if request.headers.get("Origin", "") != _webapp_origin():
        return web.json_response({"error": "origin_not_allowed"}, status=403)
    try:
        match_id = int(request.match_info.get("match_id", ""))
        if match_id <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return web.json_response({"error": "invalid_match_id"}, status=400, headers=_replay_cors_headers())
    client_key = _request_client_ip(request)
    now = time.time()
    if now - REPLAY_LAST_REQUEST.get(client_key, 0) < 10:
        return web.json_response({"status": "rate_limited", "message": "Подожди несколько секунд перед следующим запросом."}, status=429, headers=_replay_cors_headers())
    REPLAY_LAST_REQUEST[client_key] = now
    if match_id in REPLAY_RESULTS:
        return web.json_response(REPLAY_JOBS.get(match_id, {"status": "ready"}), headers=_replay_cors_headers())
    if REPLAY_JOBS.get(match_id, {}).get("status") in {"queued", "processing"}:
        return web.json_response(REPLAY_JOBS[match_id], status=202, headers=_replay_cors_headers())
    if sum(1 for job in REPLAY_JOBS.values() if job.get("status") in {"queued", "processing"}) >= 2:
        return web.json_response({"status": "busy", "message": "Очередь разбора занята. Попробуй чуть позже."}, status=429, headers=_replay_cors_headers())
    REPLAY_JOBS[match_id] = {"status": "queued", "message": "Матч добавлен в очередь"}
    task = asyncio.create_task(_run_replay_parse(match_id))
    REPLAY_TASKS.add(task)
    task.add_done_callback(REPLAY_TASKS.discard)
    return web.json_response(REPLAY_JOBS[match_id], status=202, headers=_replay_cors_headers())


async def handle_replay_result(request: web.Request) -> web.Response:
    if request.headers.get("Origin", "") != _webapp_origin():
        return web.json_response({"error": "origin_not_allowed"}, status=403)
    try:
        match_id = int(request.match_info.get("match_id", ""))
        if match_id <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return web.json_response({"error": "invalid_match_id"}, status=400, headers=_replay_cors_headers())
    job = REPLAY_JOBS.get(match_id)
    if not job:
        # Render may restart between parse and the next browser poll. Recover from PostgreSQL.
        try:
            saved = await dbm.get_match_analysis(match_id)
        except Exception:
            logging.exception("Could not load persisted replay analysis for match %s", match_id)
            saved = None
        if saved:
            REPLAY_RESULTS[match_id] = saved
            job = {"status": "ready", "message": "Разбор восстановлен из PostgreSQL"}
            REPLAY_JOBS[match_id] = job
        else:
            return web.json_response({"status": "not_found", "message": "Для этого матча ещё не запускали полный разбор."}, status=404, headers=_replay_cors_headers())
    response = dict(job)
    if job.get("status") == "ready":
        response["data"] = REPLAY_RESULTS.get(match_id)
    return web.json_response(response, headers=_replay_cors_headers())


async def handle_replay_options(request: web.Request) -> web.Response:
    if request.headers.get("Origin", "") != _webapp_origin():
        return web.Response(status=403)
    return web.Response(status=204, headers={
        **_replay_cors_headers(),
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "600",
    })


# ================= ВЕБ-СЕРВЕР RENDER + STEAM OPENID АВТОРИЗАЦИЯ =================

async def handle_dota_patch(request: web.Request) -> web.Response:
    """Resolve the latest gameplay patch from Steam news, then Valve's patch feed."""
    if request.headers.get("Origin") and request.headers.get("Origin") != _webapp_origin():
        return web.json_response({"error": "origin_not_allowed"}, status=403)
    timeout = aiohttp.ClientTimeout(total=12, connect=5)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            # Steam's official Dota 2 news feed preserves suffixes such as 7.42a in announcement titles.
            steam_url = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?appid=570&count=100&maxlength=0"
            async with session.get(steam_url) as response:
                if response.status != 200:
                    raise RuntimeError(f"Steam news HTTP {response.status}")
                steam_payload = await response.json(content_type=None)
            news = steam_payload.get("appnews", {}).get("newsitems", [])
            announcements = []
            for item in news if isinstance(news, list) else []:
                title = str(item.get("title") or "")
                match = re.search(r"\b(7\.\d+[a-z]?)\b", title, re.IGNORECASE)
                if match and "patch" in title.lower():
                    announcements.append((int(item.get("date") or 0), match.group(1)))
            if announcements:
                stamp, version = max(announcements, key=lambda item: item[0])
                return web.json_response(
                    {"patch": version, "timestamp": stamp, "source": "Steam"},
                    headers={**_replay_cors_headers(), "Access-Control-Allow-Methods": "GET, OPTIONS"},
                )

            # Fallback to Valve's patch feed; prefer patch_name because it can carry a letter suffix.
            valve_url = "https://www.dota2.com/datafeed/patchnoteslist?language=english"
            async with session.get(valve_url, headers={"User-Agent": "DotaStat/1.0"}) as response:
                if response.status != 200:
                    raise RuntimeError(f"Valve HTTP {response.status}")
                payload = await response.json(content_type=None)
        patches = payload.get("patches", []) if isinstance(payload, dict) else []
        valid = []
        for patch in patches if isinstance(patches, list) else []:
            if not isinstance(patch, dict):
                continue
            version = str(patch.get("patch_name") or patch.get("patch_number") or "").strip()
            if re.fullmatch(r"\d+\.\d+[a-z]?", version, re.IGNORECASE):
                try:
                    stamp = int(patch.get("patch_timestamp") or 0)
                except (TypeError, ValueError):
                    stamp = 0
                valid.append((stamp, version))
        if not valid:
            raise RuntimeError("No valid gameplay patch versions found in official feeds")
        stamp, version = max(valid, key=lambda item: item[0])
        return web.json_response(
            {"patch": version, "timestamp": stamp, "source": "Valve"},
            headers={**_replay_cors_headers(), "Access-Control-Allow-Methods": "GET, OPTIONS"},
        )
    except Exception as exc:
        logging.exception("Could not fetch current Dota patch from official feeds")
        return web.json_response(
            {"error": "patch_source_unavailable", "message": str(exc)[:200]},
            status=502,
            headers={**_replay_cors_headers(), "Access-Control-Allow-Methods": "GET, OPTIONS"},
        )


async def handle_dota_patch_options(request: web.Request) -> web.Response:
    if not _support_origin_ok(request):
        return web.Response(status=403)
    return web.Response(status=204, headers={
        **_replay_cors_headers(),
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "600",
    })

async def handle_health(request: web.Request) -> web.Response:
    return web.Response(text="DotaStat bot & Steam Auth running")


def _clean_expired_auth_data() -> None:
    now = time.time()
    for store in (STEAM_PENDING, STEAM_CODES):
        for key, value in list(store.items()):
            expires = value if isinstance(value, (int, float)) else value.get("expires", 0)
            if expires < now:
                store.pop(key, None)


async def handle_steam_login(request: web.Request) -> web.Response:
    _clean_expired_auth_data()
    nonce = secrets.token_urlsafe(32)
    STEAM_PENDING[nonce] = time.time() + 600
    return_to = f"{AUTH_BASE_URL}/steam_callback?state={nonce}"
    params = {
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.mode": "checkid_setup",
        "openid.return_to": return_to,
        "openid.realm": AUTH_BASE_URL + "/",
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
    }
    response = web.HTTPFound(location=STEAM_OPENID_URL + "?" + urlencode(params))
    response.set_cookie("steam_login_state", nonce, max_age=600, httponly=True, secure=True, samesite="Lax", path="/steam_callback")
    return response


async def handle_steam_callback(request: web.Request) -> web.Response:
    _clean_expired_auth_data()
    state = request.query.get("state", "")
    expires = STEAM_PENDING.get(state)
    if (not state or not expires or expires < time.time()
            or request.cookies.get("steam_login_state") != state):
        return web.Response(text="Сессия входа истекла. Начните вход заново.", status=400)
    if any(len(request.query.getall(key, [])) != 1 for key in request.query):
        return web.Response(text="Ответ Steam содержит повторяющиеся параметры.", status=400)
    STEAM_PENDING.pop(state, None)
    params = dict(request.query)
    claimed_id = params.get("openid.claimed_id", "")
    identity = params.get("openid.identity", "")
    expected_return_to = f"{AUTH_BASE_URL}/steam_callback?state={state}"
    signed_fields = set(params.get("openid.signed", "").split(","))
    required_signed_fields = {"op_endpoint", "claimed_id", "identity", "return_to", "response_nonce", "assoc_handle"}
    if (not required_signed_fields.issubset(signed_fields)
            or params.get("openid.op_endpoint") != STEAM_OPENID_URL
            or params.get("openid.return_to") != expected_return_to
            or not params.get("openid.response_nonce")
            or not params.get("openid.assoc_handle")
            or claimed_id != identity):
        return web.Response(text="Ответ Steam не прошёл проверку.", status=400)

    match = re.fullmatch(r"https://steamcommunity\.com/openid/id/(\d+)", claimed_id)
    if not match:
        return web.Response(text="Steam не вернул корректный идентификатор.", status=400)

    verify_params = {key: value for key, value in params.items() if key != "state"}
    verify_params["openid.mode"] = "check_authentication"
    timeout = aiohttp.ClientTimeout(total=12)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(STEAM_OPENID_URL, data=verify_params) as response:
                verification = await response.text()
                if response.status != 200 or not re.search(r"^is_valid:true\s*$", verification, re.M):
                    return web.Response(text="Steam не подтвердил подлинность входа.", status=401)
    except aiohttp.ClientError:
        logging.exception("Steam OpenID verification request failed")
        return web.Response(text="Не удалось проверить ответ Steam. Попробуйте позже.", status=502)

    steam_id_64 = int(match.group(1))
    account_id_32 = steam_id_64 - 76561197960265728
    if account_id_32 <= 0 or account_id_32 > 0xFFFFFFFF:
        return web.Response(text="SteamID вне допустимого диапазона.", status=400)

    code = secrets.token_urlsafe(32)
    STEAM_CODES[code] = {"account_id": account_id_32, "expires": time.time() + 120}
    response = web.HTTPFound(location=f"{WEBAPP_URL}/#steam_code={code}")
    response.del_cookie("steam_login_state", path="/steam_callback")
    return response


async def handle_steam_exchange(request: web.Request) -> web.Response:
    allowed_origin = urlsplit(WEBAPP_URL).scheme + "://" + urlsplit(WEBAPP_URL).netloc
    origin = request.headers.get("Origin", "")
    headers = {"Vary": "Origin", "Cache-Control": "no-store"}
    if origin != allowed_origin:
        return web.json_response({"error": "origin_not_allowed"}, status=403, headers=headers)
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return web.json_response({"error": "invalid_request"}, status=400, headers=headers)
    code = body.get("code", "") if isinstance(body, dict) else ""
    if not isinstance(code, str) or not code or len(code) > 128:
        return web.json_response({"error": "invalid_code"}, status=400, headers=headers)
    _clean_expired_auth_data()
    record = STEAM_CODES.pop(code, None)  # одноразовый код: повторный обмен невозможен
    if not record or record["expires"] < time.time():
        return web.json_response({"error": "code_expired"}, status=401, headers=headers)
    headers["Access-Control-Allow-Origin"] = allowed_origin
    return web.json_response({"account_id": record["account_id"]}, headers=headers)


async def handle_steam_exchange_options(request: web.Request) -> web.Response:
    allowed_origin = urlsplit(WEBAPP_URL).scheme + "://" + urlsplit(WEBAPP_URL).netloc
    origin = request.headers.get("Origin", "")
    if origin != allowed_origin:
        return web.Response(status=403)
    return web.Response(status=204, headers={
        "Access-Control-Allow-Origin": allowed_origin,
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "600",
        "Vary": "Origin",
    })



# ================= ВЕБ-ПОДДЕРЖКА И АДМИН-ПАНЕЛЬ MINI APP =================
SUPPORT_SUBMIT_LIMIT: Dict[int, float] = {}


def _support_origin_ok(request: web.Request) -> bool:
    return request.headers.get("Origin", "") == _webapp_origin()

def _verify_telegram_webapp(request: web.Request) -> Optional[Dict[str, Any]]:
    if not BOT_TOKEN:
        return None
    raw = request.headers.get("X-Telegram-Init-Data", "")
    if not raw or len(raw) > 8192:
        return None
    from urllib.parse import parse_qsl
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True)
        values = dict(pairs)
        received_hash = values.pop("hash", "")
        if not received_hash or len(values) != len(pairs) - 1:
            return None
        check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
        secret_key = __import__("hmac").new(b"WebAppData", BOT_TOKEN.encode(), __import__("hashlib").sha256).digest()
        expected_hash = __import__("hmac").new(secret_key, check_string.encode(), __import__("hashlib").sha256).hexdigest()
        if not __import__("hmac").compare_digest(expected_hash, received_hash):
            return None
        auth_date = int(values.get("auth_date", "0"))
        if auth_date <= 0 or abs(time.time() - auth_date) > 86400:
            return None
        user = json.loads(values.get("user", "{}"))
        if not isinstance(user, dict) or not isinstance(user.get("id"), int):
            return None
        return user
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def _support_auth(request: web.Request, admin: bool = False):
    if not _support_origin_ok(request):
        return None, web.json_response({"error": "origin_not_allowed"}, status=403)
    user = _verify_telegram_webapp(request)
    if not user:
        return None, web.json_response({"error": "telegram_auth_required"}, status=401)
    if admin and user["id"] not in ADMIN_IDS:
        return None, web.json_response({"error": "admin_only"}, status=403)
    return user, None


def _db_down() -> web.Response:
    return web.json_response(
        {"error": "database_unavailable", "message": "База данных временно недоступна. Попробуй позже."},
        status=503, headers=_replay_cors_headers())


async def handle_support_create(request: web.Request) -> web.Response:
    user, error = _support_auth(request)
    if error:
        return error
    now = time.time()
    if now - SUPPORT_SUBMIT_LIMIT.get(user["id"], 0) < 30:
        return web.json_response({"error": "rate_limited", "message": "Подожди 30 секунд перед следующим обращением."}, status=429, headers=_replay_cors_headers())
    try:
        body = await request.json()
        question = str(body.get("question", "")).strip()
    except (ValueError, TypeError, AttributeError):
        return web.json_response({"error": "invalid_request"}, status=400, headers=_replay_cors_headers())
    if not question or len(question) > 3500:
        return web.json_response({"error": "invalid_question", "message": "Напиши вопрос до 3500 символов."}, status=400, headers=_replay_cors_headers())
    SUPPORT_SUBMIT_LIMIT[user["id"]] = now
    display_name = " ".join(x for x in [user.get("first_name", ""), user.get("last_name", "")] if x).strip()
    try:
        ticket_id = await dbm.create_ticket(user["id"], user.get("username", ""), display_name, question)
    except DatabaseUnavailable:
        SUPPORT_SUBMIT_LIMIT.pop(user["id"], None)
        return _db_down()
    bot = request.app["bot"]
    admin_text = (
        f"🆕 <b>Новое обращение #{ticket_id}</b>\n"
        f"От: {html.escape(display_name or 'Пользователь')} (@{html.escape(user.get('username') or 'нет username')})\n"
        f"Telegram ID: <code>{user['id']}</code>\n\n{html.escape(question)}"
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"✉️ Ответить на #{ticket_id}", callback_data=f"support_answer:{ticket_id}")]
    ])
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, admin_text, parse_mode="HTML", reply_markup=keyboard)
        except Exception:
            logging.exception("Could not notify support admin %s", admin_id)
    return web.json_response({"ok": True, "ticket_id": ticket_id}, status=201, headers=_replay_cors_headers())




async def handle_coach_history(request: web.Request) -> web.Response:
    user, error = _support_auth(request)
    if error:
        return error
    try:
        limit = min(50, max(1, int(request.query.get("limit", "30"))))
        reports = await dbm.get_user_match_reports(user["id"], limit)
    except ValueError:
        return web.json_response({"error": "invalid_limit"}, status=400, headers=_replay_cors_headers())
    except DatabaseUnavailable:
        return _db_down()
    return web.json_response({"reports": reports}, headers=_replay_cors_headers())


async def handle_support_my_tickets(request: web.Request) -> web.Response:
    user, error = _support_auth(request)
    if error:
        return error
    try:
        tickets = await dbm.user_tickets(user["id"], 50)
    except DatabaseUnavailable:
        return _db_down()
    return web.json_response({"tickets": tickets}, headers=_replay_cors_headers())


async def handle_support_admin_review(request: web.Request) -> web.Response:
    _, error = _support_auth(request, admin=True)
    if error:
        return error
    try:
        ticket_id = int(request.match_info.get("ticket_id", ""))
    except ValueError:
        return web.json_response({"error": "invalid_ticket"}, status=400, headers=_replay_cors_headers())
    try:
        ticket = await dbm.get_ticket(ticket_id)
        if not ticket:
            return web.json_response({"error": "not_found"}, status=404, headers=_replay_cors_headers())
        changed = await dbm.mark_reviewing(ticket_id)
    except DatabaseUnavailable:
        return _db_down()
    if changed:
        try:
            await request.app["bot"].send_message(
                ticket["user_id"],
                f"🔔 Уведомление! Ваш вопрос по обращению #{ticket_id} взят на рассмотрение.\n\nСледить за статусом и получить ответ можно в приложении DotaStat → «Поддержка» → «Мои обращения»."
            )
        except Exception:
            logging.exception("Could not notify user that support ticket %s is under review", ticket_id)
    return web.json_response({"ok": True, "ticket_id": ticket_id, "status": "reviewing"}, headers=_replay_cors_headers())

async def handle_support_admin(request: web.Request) -> web.Response:
    _, error = _support_auth(request, admin=True)
    if error:
        return error
    try:
        overview = await dbm.admin_overview(200)
    except DatabaseUnavailable:
        return _db_down()
    return web.json_response(overview, headers=_replay_cors_headers())


async def handle_support_admin_reply(request: web.Request) -> web.Response:
    _, error = _support_auth(request, admin=True)
    if error:
        return error
    try:
        ticket_id = int(request.match_info.get("ticket_id", ""))
        body = await request.json()
        answer = str(body.get("answer", "")).strip()
    except (ValueError, TypeError, AttributeError):
        return web.json_response({"error": "invalid_request"}, status=400, headers=_replay_cors_headers())
    if ticket_id <= 0 or not answer or len(answer) > 3500:
        return web.json_response({"error": "invalid_answer"}, status=400, headers=_replay_cors_headers())
    try:
        ticket = await dbm.get_ticket(ticket_id)
        if not ticket:
            return web.json_response({"error": "not_found"}, status=404, headers=_replay_cors_headers())
        await dbm.answer_ticket(ticket_id, answer)
    except DatabaseUnavailable:
        return _db_down()
    try:
        await request.app["bot"].send_message(
            ticket["user_id"],
            f"🔔 Уведомление! На ваше обращение #{ticket_id} поступил ответ специалиста.\n\n📩 Ответ доступен в приложении DotaStat → «Поддержка» → «Мои обращения». В этом сообщении сам ответ не отправляется."
        )
    except Exception:
        logging.exception("Could not notify user that support ticket %s has been answered", ticket_id)
    return web.json_response({"ok": True, "ticket_id": ticket_id, "delivery": "in_app_and_telegram_notice"}, headers=_replay_cors_headers())


async def handle_support_options(request: web.Request) -> web.Response:
    if not _support_origin_ok(request):
        return web.Response(status=403)
    return web.Response(status=204, headers={
        **_replay_cors_headers(),
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-Telegram-Init-Data",
        "Access-Control-Max-Age": "600",
    })


# ================= БАЗОВАЯ ЗАЩИТА HTTP API =================
# Ограничения действуют на каждый IP отдельно. На Render берём последний
# адрес из X-Forwarded-For: его добавляет входной прокси Render.
_RATE_BUCKETS = {}
_RATE_BUCKETS_LAST_CLEAN = 0
_ROUTE_RATE_POLICIES = (
    ("/replay/", "/upload", "POST", 2, 300),  # не более 2 загрузок за 5 минут на IP
    ("/replay/", "/parse", "POST", 6, 60),    # запуск разбора реплея
    ("/replay/", "", "GET", 90, 60),          # получение статуса/результата
    ("/support/", "", "ALL", 12, 60),         # обращения и админ API
    ("/steam_login", "", "GET", 8, 600),
    ("/steam_exchange", "", "POST", 12, 60),
)
_MAX_UPLOAD_BYTES = 512 * 1024 * 1024
_REPLAY_UPLOAD_SLOTS = asyncio.Semaphore(2)
_MAX_API_BODY_BYTES = 64 * 1024
SECURITY_LOG_TOKEN = os.getenv("SECURITY_LOG_TOKEN", "")
SECURITY_LOG_PATH = os.getenv(
    "SECURITY_LOG_PATH",
    "/var/data/security_events.jsonl" if os.path.isdir("/var/data") else "security_events.jsonl",
)
SECURITY_EVENTS = deque(maxlen=2000)


def _write_security_event(event: Dict[str, Any]) -> None:
    SECURITY_EVENTS.append(event)
    try:
        log_path = Path(SECURITY_LOG_PATH)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.exists() and log_path.stat().st_size > 5 * 1024 * 1024:
            backup = log_path.with_suffix(log_path.suffix + ".1")
            backup.unlink(missing_ok=True)
            log_path.replace(backup)
        with log_path.open("a", encoding="utf-8") as log_file:
            log_file.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        logging.exception("Could not persist security event")


def _security_token_ok(request: web.Request) -> bool:
    # Не принимаем секрет в URL: query string может попасть в историю браузера и access-логи.
    supplied = request.headers.get("X-Security-Log-Token", "")
    return bool(SECURITY_LOG_TOKEN) and secrets.compare_digest(supplied, SECURITY_LOG_TOKEN)


async def handle_security_logs(request: web.Request) -> web.Response:
    if not SECURITY_LOG_TOKEN:
        return web.json_response({"error": "security_log_token_not_configured"}, status=503)
    if not _security_token_ok(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    try:
        limit = min(500, max(1, int(request.query.get("limit", "200"))))
    except ValueError:
        limit = 200
    persisted_events = []
    try:
        log_path = Path(SECURITY_LOG_PATH)
        if log_path.exists():
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
            for line in lines:
                try:
                    persisted_events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        logging.exception("Could not read security log")
    events = persisted_events or list(SECURITY_EVENTS)[-limit:]
    return web.json_response({
        "service": "DotaStat security log",
        "events_count": len(events),
        "events_in_memory": len(SECURITY_EVENTS),
        "storage_path": SECURITY_LOG_PATH,
        "events": events,
    }, headers={"Cache-Control": "no-store"})


async def handle_security_check(request: web.Request) -> web.Response:
    if not SECURITY_LOG_TOKEN:
        return web.json_response({"error": "security_log_token_not_configured"}, status=503)
    if not _security_token_ok(request):
        return web.json_response({"error": "unauthorized"}, status=401)
    return web.json_response({
        "ok": True,
        "rate_limits_enabled": True,
        "request_body_limit_bytes": _MAX_API_BODY_BYTES,
        "replay_upload_limit_bytes": _MAX_UPLOAD_BYTES,
        "replay_upload_slots": 2,
        "logged_events": len(SECURITY_EVENTS),
        "timestamp": int(time.time()),
    }, headers={"Cache-Control": "no-store"})


def _request_client_ip(request: web.Request) -> str:
    if os.getenv("RENDER", "").lower() == "true":
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            # Render добавляет адрес клиента последним в цепочку прокси.
            candidate = forwarded.split(",")[-1].strip()
            if candidate and len(candidate) <= 64:
                return candidate
    return request.remote or "unknown"


def _rate_limit_exceeded(key: str, limit: int, window: int, now: float) -> bool:
    global _RATE_BUCKETS_LAST_CLEAN
    bucket = _RATE_BUCKETS.setdefault(key, deque())
    cutoff = now - window
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()
    if len(bucket) >= limit:
        return True
    bucket.append(now)

    # Ограничиваем память при большом числе уникальных IP/ключей.
    if now - _RATE_BUCKETS_LAST_CLEAN > 60:
        _RATE_BUCKETS_LAST_CLEAN = now
        for old_key, old_bucket in list(_RATE_BUCKETS.items()):
            while old_bucket and old_bucket[0] <= now - 600:
                old_bucket.popleft()
            if not old_bucket:
                _RATE_BUCKETS.pop(old_key, None)
        if len(_RATE_BUCKETS) > 20000:
            for old_key in list(_RATE_BUCKETS)[:len(_RATE_BUCKETS) - 20000]:
                _RATE_BUCKETS.pop(old_key, None)
    return False


@web.middleware
async def security_middleware(request: web.Request, handler):
    if request.method == "OPTIONS":
        return await handler(request)

    ip = _request_client_ip(request)
    now = time.monotonic()
    path = request.path
    upload_route = path.startswith("/replay/") and path.endswith("/upload")
    max_body = _MAX_UPLOAD_BYTES if upload_route else _MAX_API_BODY_BYTES
    if request.content_length is not None and request.content_length > max_body:
        return web.json_response(
            {"error": "request_too_large"},
            status=413,
            headers={"Connection": "close", "Cache-Control": "no-store"},
        )
    # Для API JSON-запросов требуем Content-Length, чтобы нельзя было обойти
    # ограничение размера тела через chunked transfer encoding.
    if not upload_route and request.method in {"POST", "PUT", "PATCH"} and request.can_read_body and request.content_length is None:
        return web.json_response(
            {"error": "content_length_required"},
            status=411,
            headers={"Connection": "close", "Cache-Control": "no-store"},
        )

    if _rate_limit_exceeded(f"{ip}:/", 300, 60, now) or _rate_limit_exceeded(f"{ip}:/burst", 40, 10, now):
        _write_security_event({
            "ts": int(time.time()), "event": "rate_limited", "ip": ip,
            "method": request.method, "path": path, "status": 429,
        })
        return web.json_response(
            {"error": "rate_limited", "message": "Слишком много запросов. Попробуйте позже."},
            status=429,
            headers={"Retry-After": "10", "Cache-Control": "no-store"},
        )

    for prefix, suffix, method, limit, window in _ROUTE_RATE_POLICIES:
        if path.startswith(prefix) and path.endswith(suffix) and (method == "ALL" or request.method == method):
            if _rate_limit_exceeded(f"{ip}:{prefix}:{suffix}:{method}", limit, window, now):
                _write_security_event({
                    "ts": int(time.time()), "event": "route_rate_limited", "ip": ip,
                    "method": request.method, "path": path, "status": 429,
                })
                return web.json_response(
                    {"error": "rate_limited", "message": "Лимит запросов для этого действия исчерпан."},
                    status=429,
                    headers={"Retry-After": str(window), "Cache-Control": "no-store"},
                )
            break

    upload_slot_acquired = False
    if upload_route:
        if _REPLAY_UPLOAD_SLOTS.locked():
            return web.json_response(
                {"error": "server_busy", "message": "Сервер уже принимает файлы реплеев. Попробуйте позже."},
                status=503,
                headers={"Retry-After": "30", "Cache-Control": "no-store"},
            )
        await _REPLAY_UPLOAD_SLOTS.acquire()
        upload_slot_acquired = True
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        _write_security_event({
            "ts": int(time.time()), "event": "http_exception", "ip": ip,
            "method": request.method, "path": path, "status": exc.status,
        })
        raise
    except Exception:
        _write_security_event({
            "ts": int(time.time()), "event": "server_error", "ip": ip,
            "method": request.method, "path": path, "status": 500,
        })
        raise
    finally:
        if upload_slot_acquired:
            _REPLAY_UPLOAD_SLOTS.release()
    _write_security_event({
        "ts": int(time.time()), "event": "request", "ip": ip,
        "method": request.method, "path": path, "status": response.status,
    })
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault("Cache-Control", "no-store")
    response.headers.pop("Server", None)
    return response




async def handle_account_me(request: web.Request) -> web.Response:
    user, error = _support_auth(request)
    if error:
        return error
    pool = get_pool(request.app)
    if pool is None:
        return web.json_response({"error": "database_unavailable"}, status=503, headers=_replay_cors_headers())
    first_name = str(user.get("first_name") or "")[:128]
    last_name = str(user.get("last_name") or "")[:128]
    username = str(user.get("username") or "")[:64]
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO users (telegram_id, username, first_name, last_name)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (telegram_id) DO UPDATE SET
                username = EXCLUDED.username,
                first_name = EXCLUDED.first_name,
                last_name = EXCLUDED.last_name,
                updated_at = NOW()
            RETURNING telegram_id, username, first_name, last_name, created_at
            """,
            int(user["id"]), username, first_name, last_name,
        )
        await conn.execute(
            "INSERT INTO user_profiles (telegram_id) VALUES ($1) ON CONFLICT (telegram_id) DO NOTHING",
            int(user["id"]),
        )
        steam_account_id = await conn.fetchval(
            "SELECT steam_account_id FROM user_profiles WHERE telegram_id = $1", int(user["id"]))
    return web.json_response({
        "user": {
            "telegram_id": row["telegram_id"],
            "username": row["username"],
            "first_name": row["first_name"],
            "last_name": row["last_name"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "steam_account_id": steam_account_id,
        }
    }, headers=_replay_cors_headers())


async def start_web_server(bot: Bot):
    app = web.Application(
        middlewares=[security_middleware],
        client_max_size=_MAX_UPLOAD_BYTES,
    )
    app["bot"] = bot
    app.on_startup.append(init_database)
    app.on_cleanup.append(close_database)
    app.router.add_get("/", handle_health)
    app.router.add_get("/account/me", handle_account_me)
    app.router.add_route("OPTIONS", "/account/me", handle_support_options)
    app.router.add_get("/dota/patch", handle_dota_patch)
    app.router.add_route("OPTIONS", "/dota/patch", handle_dota_patch_options)
    app.router.add_get("/security/logs", handle_security_logs)
    app.router.add_get("/security/check", handle_security_check)
    app.router.add_post("/support/ticket", handle_support_create)
    app.router.add_get("/support/my-tickets", handle_support_my_tickets)
    app.router.add_get("/coach/history", handle_coach_history)
    app.router.add_get("/support/admin", handle_support_admin)
    app.router.add_post("/support/admin/{ticket_id}/review", handle_support_admin_review)
    app.router.add_post("/support/admin/{ticket_id}/reply", handle_support_admin_reply)
    app.router.add_route("OPTIONS", "/support/ticket", handle_support_options)
    app.router.add_route("OPTIONS", "/support/my-tickets", handle_support_options)
    app.router.add_route("OPTIONS", "/coach/history", handle_support_options)
    app.router.add_route("OPTIONS", "/support/admin", handle_support_options)
    app.router.add_route("OPTIONS", "/support/admin/{ticket_id}/review", handle_support_options)
    app.router.add_route("OPTIONS", "/support/admin/{ticket_id}/reply", handle_support_options)
    app.router.add_get("/steam_login", handle_steam_login)
    app.router.add_get("/steam_callback", handle_steam_callback)
    app.router.add_get("/stratz/{match_id}/playback", handle_stratz_playback)
    app.router.add_post("/replay/{match_id}/parse", handle_replay_parse)
    app.router.add_post("/replay/{match_id}/upload", handle_replay_upload)
    app.router.add_get("/replay/{match_id}", handle_replay_result)
    app.router.add_route("OPTIONS", "/replay/{match_id}/parse", handle_replay_options)
    app.router.add_route("OPTIONS", "/replay/{match_id}/upload", handle_replay_options)
    app.router.add_route("OPTIONS", "/replay/{match_id}", handle_replay_options)
    app.router.add_post("/steam_exchange", handle_steam_exchange)
    app.router.add_route("OPTIONS", "/steam_exchange", handle_steam_exchange_options)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()




async def _send_automatic_match_report(bot: Bot, telegram_id: int, match_id: int, player: Dict[str, Any]) -> None:
    stats = player.get("stats") or {}
    hero = html.escape(str(player.get("hero") or "Твой герой"))
    lines = [
        f"🎯 <b>Новый разбор DotaStat · {hero}</b>",
        f"Матч <code>{match_id}</code>",
        f"⚔️ K/D/A: <b>{stats.get('kills', 0)}/{stats.get('deaths', 0)}/{stats.get('assists', 0)}</b>",
    ]
    for label, key in (("GPM", "gpm"), ("XPM", "xpm"), ("Добивания", "last_hits"), ("Net worth", "net_worth")):
        value = stats.get(key)
        if value is not None:
            try:
                lines.append(f"{label}: <b>{round(float(value))}</b>")
            except (TypeError, ValueError):
                continue
    insights = player.get("insights") or []
    if insights:
        lines.append("\n<b>Что заметил тренер</b>")
        for insight in insights[:4]:
            title = html.escape(str(insight.get("title") or "Наблюдение"))
            explanation = html.escape(str(insight.get("explanation") or ""))
            recommendation = html.escape(str(insight.get("recommendation") or ""))
            lines.append(f"\n<b>{title}</b>")
            if explanation:
                lines.append(explanation)
            if recommendation:
                lines.append("👉 " + recommendation)
    else:
        lines.append("\nПо доступным данным пока недостаточно подтверждённых сигналов для персональных советов.")
    lines.append("\n<i>Выводы основаны на обработанном реплее. История отчётов доступна в Mini App → «Мои игры» → «История разборов».</i>")
    await bot.send_message(telegram_id, "\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)


def _compact_coach_history_player(player: Dict[str, Any]) -> Dict[str, Any]:
    """Persist only the fields used by the Mini App history; keep JSON small and finite."""
    source_stats = player.get("stats") if isinstance(player.get("stats"), dict) else {}
    stats = {}
    for key in ("kills", "deaths", "assists", "gpm", "xpm", "last_hits", "net_worth"):
        value = source_stats.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if isinstance(value, float) and (value != value or abs(value) == float("inf")):
                value = None
        elif value is not None:
            value = str(value)[:40]
        stats[key] = value
    insights = []
    for item in (player.get("insights") or [])[:4]:
        if not isinstance(item, dict):
            continue
        insights.append({
            "type": str(item.get("type") or "")[:40],
            "severity": str(item.get("severity") or "")[:20],
            "title": str(item.get("title") or "")[:180],
            "explanation": str(item.get("explanation") or "")[:700],
            "recommendation": str(item.get("recommendation") or "")[:700],
        })
    return {
        "hero": str(player.get("hero") or "Неизвестный герой")[:100],
        "stats": stats,
        "insights": insights,
    }


async def _automatic_match_watcher(bot: Bot) -> None:
    """Bounded watcher: baseline existing games, then parse one new match per cycle."""
    await asyncio.sleep(20)
    while True:
        try:
            users = await dbm.list_linked_steam_users(AUTO_MATCH_SCAN_LIMIT)
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
                stop_cycle = False
                for linked in users:
                    telegram_id = int(linked["telegram_id"])
                    account_id = int(linked["steam_account_id"])
                    matches = await fetch_json(session, f"{OPENDOTA_API}/players/{account_id}/recentMatches")
                    try:
                        await dbm.mark_steam_user_scanned(telegram_id)
                    except Exception:
                        logging.exception("Could not advance automatic match scan cursor for %s", telegram_id)
                    if not isinstance(matches, list) or not matches:
                        await asyncio.sleep(0.25)
                        continue

                    last_seen = await dbm.get_auto_match_last_match_id(telegram_id)
                    if last_seen is None:
                        # First run is a baseline only: don't unexpectedly parse old matches
                        # or consume replay resources for a user's historical games.
                        existing_ids = []
                        for item in matches:
                            try:
                                candidate_id = int(item.get("match_id") or 0)
                                if candidate_id > 0:
                                    existing_ids.append(candidate_id)
                            except (AttributeError, TypeError, ValueError):
                                continue
                        if existing_ids:
                            await dbm.set_auto_match_baseline(telegram_id, max(existing_ids))
                            logging.info("Automatic coach baseline set: user=%s latest_match=%s",
                                         telegram_id, max(existing_ids))
                        await asyncio.sleep(0.25)
                        continue

                    # OpenDota returns newest-first. Process the oldest unseen match first,
                    # so advancing the watermark cannot skip games when several arrive at once.
                    unseen = []
                    for item in matches:
                        try:
                            candidate_id = int(item.get("match_id") or 0)
                        except (AttributeError, TypeError, ValueError):
                            continue
                        if candidate_id > last_seen:
                            unseen.append((candidate_id, item))
                    unseen.sort(key=lambda pair: pair[0])
                    if not unseen:
                        await asyncio.sleep(0.25)
                        continue

                    match_id, candidate = unseen[0]
                    try:
                        hero_id = int(candidate.get("hero_id") or 0)
                        duration = int(candidate.get("duration") or 0)
                        player_slot = int(candidate.get("player_slot"))
                    except (TypeError, ValueError):
                        # Malformed records are not analyzed; move past this record.
                        await dbm.advance_auto_match_last_match_id(telegram_id, match_id)
                        continue
                    if hero_id <= 0 or duration <= 0:
                        await dbm.advance_auto_match_last_match_id(telegram_id, match_id)
                        continue

                    if not await dbm.claim_user_match_report(telegram_id, account_id, match_id):
                        status = await dbm.get_user_match_report_status(telegram_id, match_id)
                        if status in {"sent", "skipped"}:
                            await dbm.advance_auto_match_last_match_id(telegram_id, match_id)
                            continue
                        # A fresh processing claim may belong to a previous live worker.
                        # Leave the watermark untouched; the next scan can retry safely.
                        stop_cycle = True
                        break

                    logging.info("Automatic Dota match detected: user=%s account=%s match=%s",
                                 telegram_id, account_id, match_id)
                    try:
                        await _run_replay_parse(match_id)
                        job = REPLAY_JOBS.get(match_id) or {}
                        if job.get("status") != "ready":
                            await dbm.finish_user_match_report(
                                telegram_id, match_id, "retry",
                                str(job.get("message") or "Replay is not available yet"),
                            )
                            stop_cycle = True
                            break

                        data = REPLAY_RESULTS.get(match_id) or {}
                        players = ((data.get("coach_report") or {}).get("players") or [])
                        player = next(
                            (p for p in players if str(p.get("account_id") or "") == str(account_id)),
                            None,
                        )
                        if player is None:
                            player = next(
                                (p for p in players if str(p.get("player_id") or "") == str(player_slot)),
                                None,
                            )
                        if player is None:
                            await dbm.finish_user_match_report(
                                telegram_id, match_id, "skipped",
                                "Не удалось однозначно сопоставить account_id или player_slot",
                            )
                            await dbm.advance_auto_match_last_match_id(telegram_id, match_id)
                            try:
                                await bot.send_message(
                                    telegram_id,
                                    f"Матч <code>{match_id}</code> разобран, но игрок не сопоставлен надёжно. Персональный отчёт не отправлен.",
                                    parse_mode="HTML",
                                )
                            except Exception:
                                logging.exception("Could not send automatic match mapping notice")
                        else:
                            await _send_automatic_match_report(bot, telegram_id, match_id, player)
                            await dbm.finish_user_match_report(
                                telegram_id, match_id, "sent",
                                report_payload=_compact_coach_history_player(player),
                            )
                            await dbm.advance_auto_match_last_match_id(telegram_id, match_id)
                    except Exception as exc:
                        logging.exception("Automatic match analysis failed for %s", match_id)
                        await dbm.finish_user_match_report(telegram_id, match_id, "retry", str(exc))
                    stop_cycle = True
                    break

                if stop_cycle:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Automatic match watcher cycle failed")
        await asyncio.sleep(AUTO_MATCH_POLL_SECONDS)


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN!")
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await start_web_server(bot)
    await bot.delete_webhook(drop_pending_updates=True)
    watcher_task = asyncio.create_task(_automatic_match_watcher(bot), name="automatic-match-watcher")
    try:
        await dp.start_polling(bot)
    finally:
        watcher_task.cancel()
        try:
            await watcher_task
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":
    asyncio.run(main())
