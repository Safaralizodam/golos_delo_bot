"""Бот «Голос -> дело»: всё, что связано с Telegram."""
import asyncio
import csv
import io
import json
import logging
import os
import re
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta
from html import escape, unescape
from urllib.parse import quote
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, LabeledPrice, Message,
                           PreCheckoutQuery, ReplyKeyboardMarkup)
from dotenv import load_dotenv

import ai
import speech
import store as s
import tutor

load_dotenv()
log = logging.getLogger("bot")
FREE = int(os.getenv("FREE_PER_DAY", "10"))
PRICES = {"plus": int(os.getenv("PRICE_PLUS", "150")), "shop": int(os.getenv("PRICE_SHOP", "500"))}
PLANS = {"plus": "Плюс", "shop": "Магазин"}
SUPPORT = os.getenv("SUPPORT", "")
MAX_SECONDS = 180       # ответы в режиме ДЗ
MAX_LONG = 900          # самое длинное голосовое, 15 минут
LONG_SECONDS = 90       # длиннее этого бот делает конспект
HISTORY = {("owes_me", True): "взял(а)", ("owes_me", False): "вернул(а)",
           ("i_owe", True): "вы взяли", ("i_owe", False): "вы вернули"}
MONTH = 2_592_000  # Telegram принимает для подписки только 30 дней

dp = Dispatcher()
dp.message.filter(F.chat.type == "private")
locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
MENU = {"📅 Сегодня": "today", "📋 Все дела": "all", "🛒 Покупки": "shopping",
        "💰 Долги": "debts", "📊 Расходы": "expenses", "🎯 Бюджет": "budget"}
WEEK_BUTTON = "📈 Неделя"
HW_BUTTON = "📚 ДЗ"
CAN_SPEAK = bool(os.getenv("ELEVENLABS_API_KEY"))
HW_HINTS = 2  # после скольких подсказок можно открыть решение
# Цвет кнопок: "primary" синий, "success" зелёный, "danger" красный, None обычный.
# Других цветов Telegram не даёт. Меняйте здесь.
MENU_COLORS = {"📅 Сегодня": "primary", "📋 Все дела": "primary", "🛒 Покупки": None,
               "💰 Долги": None, "📊 Расходы": None, "🎯 Бюджет": None, WEEK_BUTTON: None, HW_BUTTON: "success"}
COLORS = {"done:": "success", "fired:ok": "success", "payall:": "success", "join:": "success", "hw:more": "success",
          "hw:hint": "primary", "dok:": "success", "rok:": "success", "tipadd:": "success", "kind:": "primary",
          "dno:": "danger", "fix:": "primary", "undo:": "danger", "fired:stop": "danger", "closefam": "danger", "leave": "danger"}


def key(text: str) -> KeyboardButton:
    return KeyboardButton(text=text, style=MENU_COLORS.get(text))


MENU_KB = ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
    [key(t) for t in list(MENU)[:2]], [key(t) for t in list(MENU)[2:5]],
    [key("🎯 Бюджет"), key(WEEK_BUTTON), key(HW_BUTTON)]])


def me(x: Message | CallbackQuery):
    return s.user(x.from_user.id, x.from_user.full_name)


def btn(text: str, data: str) -> InlineKeyboardButton:
    style = next((c for prefix, c in COLORS.items() if data.startswith(prefix)), None)
    if text.startswith("• "):  # выбранный вариант в настройках
        style = "primary"
    return InlineKeyboardButton(text=text, callback_data=data, style=style)


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows if r])


def new_batch() -> str:
    return uuid.uuid4().hex[:12]


async def edit(c: CallbackQuery, text: str, markup=None) -> None:
    if c.message:
        try:
            await c.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:
            pass  # двойное нажатие: на экране уже то же самое


# --- Экраны ---

def checklist(u, view: str, title: str, rows):
    if not rows:
        return f"<b>{title}</b>\n\nПусто", None
    shown = rows[:30]
    text = f"<b>{title}</b>\n\n" + "\n".join(f"{i}. {s.describe(r, u['tz'])[:120]}" if len(shown) > 15
                                            else f"{i}. {s.describe(r, u['tz'])}" for i, r in enumerate(shown, 1))
    if len(rows) > 30:
        text += f"\n\nи ещё {len(rows) - 30}"
    b = [btn(f"✅ {i}", f"done:{view}:{r['id']}") for i, r in enumerate(shown, 1)]
    return text, kb(*[b[i:i + 5] for i in range(0, len(b), 5)])


def debts_view(u, person: str = ""):
    rows = [r for r in s.debts(u) if not person or r["person"].casefold() == person.casefold()]
    if not rows:
        return "<b>Долги</b>\n\nПусто", None
    people, totals = {}, defaultdict(int)
    for r in rows:
        p = people.setdefault(r["person"].casefold(), {"name": r["person"], "id": r["id"], "sum": defaultdict(int)})
        p["sum"][r["direction"], r["currency"]] += r["left_"]
        totals[r["direction"], r["currency"]] += r["left_"]
    top = sorted(people.values(), key=lambda p: -max(p["sum"].values()))
    lines = []
    for p in top[:40]:
        parts = [("должен(на) вам " if d == "owes_me" else "вы должны ") + s.money(v, c)
                 for (d, c), v in p["sum"].items()]
        lines.append(f"<b>{escape(p['name'])}</b>: " + "; ".join(parts))
    text = "<b>Долги</b>\n\n" + "\n".join(lines) + "\n"
    if len(top) > 40:
        text += f"и ещё {len(top) - 40}\n"
    for (d, c), v in totals.items():
        text += f"\n{'Всего вам должны' if d == 'owes_me' else 'Всего вы должны'}: <b>{s.money(v, c)}</b>"
    b = [btn(p["name"][:20], f"who:{p['id']}") for p in top[:40]]
    return text, kb(*[b[i:i + 2] for i in range(0, len(b), 2)])


def expenses_view(u):
    cur, prev = s.month_expenses(u), s.month_expenses(u, 1)
    if not cur:
        return "<b>Расходы за месяц</b>\n\nПусто. Скажите, например: «потратил 40 на такси».", None
    text = "<b>Расходы за месяц</b>\n"
    for c in dict.fromkeys(r["currency"] for r in cur):
        rows = [r for r in cur if r["currency"] == c]
        total, before = sum(r["s"] for r in rows), sum(r["s"] for r in prev if r["currency"] == c)
        text += "\n" + "\n".join(f"{'▰' * max(1, round(8 * r['s'] / total))} {escape(r['category'])}: "
                                 f"{s.money(r['s'], c)} ({r['s'] / total:.0%})" for r in rows)
        text += f"\n<b>Итого: {s.money(total, c)}</b>" + (f", весь прошлый месяц: {s.money(before, c)}" if before else "") + "\n"
    return text, None


def budget_view(u):
    rows = s.budgets(u)
    if not rows:
        return "<b>Бюджет на месяц</b>\n\nЛимитов нет. Скажите, например: «лимит на еду 1500, транспорт 400».", None
    n = s.now(u)
    left_days = round((datetime(n.year + n.month // 12, n.month % 12 + 1, 1) - datetime(n.year, n.month, n.day)).days)
    text = "<b>Бюджет на месяц</b>\n"
    for b in rows:
        used, limit, c = s.spent(u, b["category"], b["currency"]), b["amount"], b["currency"]
        pct = used * 100 // limit
        mark = "🔴" if used > limit else "🟡" if pct >= 80 else "🟢"
        rest = f"осталось {s.money(limit - used, c)}" if used <= limit else f"превышен на {s.money(used - limit, c)}"
        text += (f"\n{mark} <b>{b['category']}</b>: {s.money(used, c)} из {s.money(limit, c)} ({pct}%)\n"
                 f"{'▰' * min(10, pct // 10)}{'▱' * (10 - min(10, pct // 10))} {rest}\n")
    text += f"\nДней до конца месяца: {left_days}. Убрать лимит: «убери лимит на еду»."
    return text, None


def view(u, name: str, person: str = ""):
    if name == "shopping":
        return checklist(u, name, "Покупки" + (" (общий список)" if family(u)[1] else ""), s.shopping(u))
    if name == "debts":
        return debts_view(u, person)
    if name == "expenses":
        return expenses_view(u)
    if name == "budget":
        return budget_view(u)
    if name == "all":
        return checklist(u, name, "Все дела", s.tasks(u))
    if name == "tomorrow":
        return checklist(u, name, "Завтра", [r for r in s.tasks(u, s.day_end(u, 2)) if r["event_at"] >= s.day_end(u)])
    if name == "week":
        return checklist(u, name, "Ближайшие 7 дней", s.tasks(u, s.day_end(u, 7)))
    text, markup = checklist(u, "today", "Сегодня", s.tasks(u, s.day_end(u)))
    if markup and CAN_SPEAK:
        markup.inline_keyboard.append([btn("🔊 Прочитать вслух", "say:today")])
    return text, markup


@dp.message(CommandStart())
async def start(m: Message, command: CommandObject):
    u = me(m)
    if (command.args or "").startswith("fam_"):
        owner = s.db.execute("SELECT * FROM users WHERE code=?", (command.args[4:],)).fetchone()
        if not owner or owner["id"] == u["id"]:
            return await m.answer("Это ваша собственная ссылка." if owner else "Ссылка больше не действует.")
        return await m.answer(f"{escape(owner['name'] or 'Пользователь')} приглашает вас в общий список покупок. "
                              "Ваши дела, долги и расходы останутся только у вас.",
                              reply_markup=kb([btn("Присоединиться", f"join:{owner['code']}")]))
    await m.answer(
        "Говорите как обычно, на таджикском, русском или вперемешку. Я сам разложу всё по местам:\n\n"
        "⏰ «Каждый понедельник в 9 планёрка, напомни за 15 минут»\n"
        "🛒 «Купить хлеб и два литра молока»\n"
        "💰 «Фарход взял 200 сомони» … «Фарход вернул 50»\n"
        "💸 «Потратил 40 на такси»\n"
        "🔄 «Перенеси встречу на 12», «Хлеб купил»\n"
        "❓ «Кто мне должен?», «Что у меня завтра?»\n\n"
        "🎯 «Лимит на еду 1500, транспорт 400»\n"
        "🔎 «Что я говорил про ремонт машины?»\n"
        "🧩 «Помоги подготовиться к переезду»\n\n"
        "📷 Отправьте фото: чек запишу в расходы, а задачу помогу решить подсказками\n"
        "↪️ Перешлите сообщение из другого чата, и я найду в нём дела\n\n"
        "/budget бюджет\n/week обзор недели\n/find поиск\n/history история и отмена\n/words словарь\n/family общий список покупок\n/settings город и утренняя сводка\n/premium подписка\n\n"
        f"Бесплатно: сообщений в день до {FREE}. Сообщения обрабатывают внешние ИИ-сервисы.", reply_markup=MENU_KB)


@dp.message(F.text.in_(MENU))
async def menu(m: Message, state: FSMContext):
    await state.clear()  # нажал меню, значит, исправлять передумал
    text, markup = view(me(m), MENU[m.text])
    await m.answer(text, reply_markup=markup)


@dp.message(Command("today", "shop", "debts", "money", "budget"))
async def commands(m: Message, command: CommandObject):
    text, markup = view(me(m), {"shop": "shopping", "money": "expenses"}.get(command.command, command.command))
    await m.answer(text, reply_markup=markup)


# --- Кнопки записей ---

@dp.callback_query(F.data.startswith("done:"))
async def on_done(c: CallbackQuery):
    _, name, item_id = c.data.split(":")
    u = me(c)
    r = s.get(u, int(item_id))
    if r and not r["done"]:
        s.execute(u, new_batch(), [ai.Action(op="complete", target_ids=[r["id"]])])
    await c.answer("Готово")
    await edit(c, *view(u, name))


@dp.callback_query(F.data.startswith("fired:"))
async def on_fired(c: CallbackQuery):
    """Кнопки под самим напоминанием. Повтор при этом не прекращается."""
    _, what, item_id = c.data.split(":")
    u = me(c)
    r = s.get(u, int(item_id))
    note = "Готово"
    if r and not r["done"]:
        if what == "snooze":
            ts, note = int(time.time()) + 3600, "Напомню через час"
            if r["repeat"]:  # откладываем только этот раз, отдельной записью
                s.add(u, new_batch(), kind="reminder", text=r["text"], event_at=ts, remind_at=ts)
            elif r["kind"] == "debt":
                s.change(u, new_batch(), r, remind_at=ts)
            else:
                s.change(u, new_batch(), r, event_at=ts, remind_at=ts)
        elif what == "stop":
            s.change(u, new_batch(), r, done=2)
            note = "Больше не напомню"
        elif not r["repeat"]:
            s.execute(u, new_batch(), [ai.Action(op="complete", target_ids=[r["id"]])])
    await c.answer(note)
    if c.message:
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass


@dp.callback_query(F.data.startswith("undo:"))
async def on_undo(c: CallbackQuery):
    if s.undo(me(c), c.data.split(":")[1]):
        await c.answer("Отменено")
        await edit(c, "↩️ Отменено. Можете сказать ещё раз.")
    else:
        await c.answer("Отменить уже нельзя: эти записи потом менялись.", show_alert=True)


# --- Исправление записи (функция 1) ---

CATEGORIES = ["еда", "транспорт", "дом", "здоровье", "одежда", "связь", "дети", "подарки", "прочее"]
# Что можно исправить у каждого вида записи
FIELDS = {"debt": ["amount", "person", "when"], "expense": ["amount", "category", "text"],
          "reminder": ["text", "when"], "shopping": ["text"], "note": ["text"]}
NAMES = {"amount": "💵 Сумма", "person": "👤 Имя", "when": "📅 Дата", "category": "🏷 Категория", "text": "📝 Текст"}
ASK = {"amount": "Напишите правильную сумму, например: 300",
       "person": "Напишите правильное имя, например: Фарход",
       "when": "Напишите дату и время, например: завтра 15:00 или 15.01 10:00",
       "text": "Напишите правильный текст"}


class Fix(StatesGroup):
    value = State()  # бот ждёт новое значение


def result_kb(batch: str) -> InlineKeyboardMarkup:
    """Кнопки под ответом бота. «Исправить» есть, только если есть что исправлять."""
    row = [btn("↩️ Отменить", f"undo:{batch}")]
    if s.created_in(batch):
        row.append(btn("✏️ Исправить", f"fix:{batch}"))
    return kb(row)


# --- Понимаем новое значение (без ИИ) ---

def parse_amount(text: str) -> int | None:
    """«300», «1 500,50 сомони» -> сумма в дирамах."""
    m = re.fullmatch(r"(\d[\d ]{0,11})(?:[.,](\d{1,2}))?\s*[а-яёӣ.]*", text.strip().lower())
    if not m:
        return None
    return (int(m[1].replace(" ", "")) * 100 + int((m[2] or "0").ljust(2, "0"))) or None


def parse_when(text: str, old: datetime, now: datetime) -> datetime | None:
    """«завтра 15:00», «15.01», «18:30». Чего не назвали, то остаётся прежним."""
    text = text.strip().lower()
    clock = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    date = re.search(r"\b(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\b", text)
    word = next((d for w, d in (("послезавтра", 2), ("завтра", 1), ("пагоҳ", 1), ("сегодня", 0), ("имрӯз", 0))
                 if w in text), None)
    if not clock and not date and word is None:
        return None
    day = old
    if word is not None:
        day = now + timedelta(days=word)
    elif date:
        try:
            day = now.replace(day=1, year=int(date[3] or now.year), month=int(date[2])).replace(day=int(date[1]))
            if not date[3] and day.date() < now.date():
                day = day.replace(year=day.year + 1)
        except ValueError:  # например, 31.02
            return None
    hour, minute = (int(clock[1]), int(clock[2])) if clock else (old.hour, old.minute)
    return day.replace(hour=hour, minute=minute, second=0, microsecond=0)


# --- Меняем запись ---

def fix_item(u, r, field: str, text: str) -> tuple[str | None, str]:
    """Возвращает (номер действия, ответ). Номер None значит, что ничего не изменилось."""
    batch = uuid.uuid4().hex[:12]
    if not r or r["done"] or field not in FIELDS.get(r["kind"], []):
        return None, "Эту запись уже нельзя исправить."
    if field == "amount":
        new = parse_amount(text)
        if not new:
            return None, "Не понял сумму. " + ASK["amount"]
        if r["kind"] == "debt":
            paid = r["amount"] - r["left_"]  # сколько уже вернули
            if new <= paid:
                return None, f"Уже вернули {s.money(paid, r['currency'])}, сумма долга должна быть больше."
            r2 = s.change(u, batch, r, amount=new, left_=new - paid)
            s.add_ledger(u, batch, r["id"], new - r["amount"], fix=1)
        else:
            r2 = s.change(u, batch, r, amount=new)
    elif field == "when":
        zone, old = ZoneInfo(u["tz"]), r["event_at"] or r["remind_at"] or int(time.time())
        when = parse_when(text, datetime.fromtimestamp(old, zone), s.now(u))
        if not when:
            return None, "Не понял дату. " + ASK["when"]
        ts = int(when.timestamp())
        if ts <= time.time():
            return None, "Это время уже прошло. " + ASK["when"]
        if r["kind"] == "debt":
            r2 = s.change(u, batch, r, remind_at=ts)
            return batch, f"{s.describe(r2, u['tz'])}\nнапомню {s.fmt_time(ts, u['tz'])}"
        r2 = s.change(u, batch, r, event_at=ts, remind_at=s.first_remind(ts, r["before_min"]), month_day=when.day)
    elif field == "category":
        if text not in CATEGORIES:
            return None, "Нет такой категории."
        r2 = s.change(u, batch, r, category=text)
    else:  # person или text
        value = " ".join(text.split())[:60 if field == "person" else 500]
        if not value:
            return None, ASK[field]
        r2 = s.change(u, batch, r, **{field: value})
        s.learn(u, batch, r[field] or "", value)  # запоминаем в личный словарь
    return batch, s.describe(r2, u["tz"])


# --- Нажатия на кнопки ---

def choose_field(u, r):
    """Экран «Что исправить?»"""
    row = [btn(NAMES[f], f"ff:{r['id']}:{f}") for f in FIELDS[r["kind"]]]
    return s.describe(r, u["tz"]) + "\n\nЧто исправить?", kb(row, [btn("❌ Не надо", "fixno")])


@dp.callback_query(F.data.startswith("fix:"))
async def on_fix(c: CallbackQuery):
    u = me(c)
    rows = [r for i in s.created_in(c.data[4:]) if (r := s.get(u, i)) and not r["done"]]
    if not rows:
        return await c.answer("Исправлять уже нечего.", show_alert=True)
    await c.answer()
    if len(rows) == 1:
        return await edit(c, *choose_field(u, rows[0]))
    text = "\n".join(f"{n}. {s.describe(r, u['tz'])}" for n, r in enumerate(rows, 1))
    nums = [btn(f"✏️ {n}", f"fi:{r['id']}") for n, r in enumerate(rows, 1)]
    await edit(c, text + "\n\nКакую запись исправить?",
               kb(*[nums[i:i + 5] for i in range(0, len(nums), 5)], [btn("❌ Не надо", "fixno")]))


@dp.callback_query(F.data.startswith("fi:"))
async def on_item(c: CallbackQuery):
    u = me(c)
    r = s.get(u, int(c.data[3:]))
    await c.answer()
    await edit(c, *(choose_field(u, r) if r and not r["done"] else ("Этой записи уже нет.",)))


@dp.callback_query(F.data.startswith("ff:"))
async def on_field(c: CallbackQuery, state: FSMContext):
    _, item_id, field = c.data.split(":")
    await c.answer()
    if field == "category":
        b = [btn(x, f"fc:{item_id}:{i}") for i, x in enumerate(CATEGORIES)]
        return await edit(c, "Выберите категорию:", kb(b[:3], b[3:6], b[6:]))
    await state.set_state(Fix.value)                             # теперь ждём текст
    await state.update_data(item=int(item_id), field=field)      # запоминаем, что именно меняем
    await edit(c, ASK[field], kb([btn("❌ Не надо", "fixno")]))


@dp.callback_query(F.data.startswith("fc:"))
async def on_category(c: CallbackQuery):
    _, item_id, i = c.data.split(":")
    u = me(c)
    batch, text = fix_item(u, s.get(u, int(item_id)), "category", CATEGORIES[int(i)])
    await c.answer()
    await edit(c, ("Исправил:\n" if batch else "") + text, result_kb(batch) if batch else None)


@dp.callback_query(F.data == "fixno")
async def on_no(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    await edit(c, "Оставил как было. Изменить позже: /history")


@dp.message(Fix.value, F.text, ~F.text.startswith("/"))
async def on_value(m: Message, state: FSMContext):
    data, u = await state.get_data(), me(m)
    r = s.get(u, data["item"])
    batch, text = fix_item(u, r, data["field"], m.text)
    if batch or not r or r["done"]:
        await state.clear()  # при ошибке ввода не очищаем: пусть попробует ещё раз
    await m.answer(("Исправил:\n" if batch else "") + text, reply_markup=result_kb(batch) if batch else None)


@dp.message(Fix.value, F.voice)
async def on_voice(m: Message):
    await m.answer("Исправление напишите текстом, чтобы голос не ошибся второй раз.")


# --- История действий ---

def history_view(u):
    rows = s.history(u, 10)
    if not rows:
        return "<b>История</b>\n\nПусто", None
    b = [btn(f"↩️ {n}", f"hist:{batch}") for n, (batch, _) in enumerate(rows, 1)]
    text = "\n".join(f"{n}. {line}" for n, (_, line) in enumerate(rows, 1))
    return f"<b>Последние действия</b>\n\n{text}\n\nНажмите номер, чтобы отменить.", kb(b[:5], b[5:])


@dp.message(Command("history"))
async def on_history(m: Message, state: FSMContext):
    await state.clear()
    text, markup = history_view(me(m))
    await m.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("hist:"))
async def on_history_undo(c: CallbackQuery):
    u = me(c)
    if not s.undo(u, c.data[5:]):
        return await c.answer("Сначала отмените более новое действие с этой записью.", show_alert=True)
    await c.answer("Отменено")
    await edit(c, *history_view(u))


# --- Долги одного человека ---

@dp.callback_query(F.data.startswith("who:"))
async def on_person(c: CallbackQuery, bot: Bot):
    u = me(c)
    r = s.get(u, int(c.data.split(":")[1]))
    await c.answer()
    if not r:
        return await edit(c, *debts_view(u))
    name = r["person"]
    rows = [x for x in s.debts(u) if x["person"].casefold() == name.casefold()]
    ids = [x["id"] for x in s.db.execute("SELECT id, person FROM items WHERE user_id=? AND kind='debt' AND done!=2",
                                         (u["id"],)) if x["person"].casefold() == name.casefold()]
    hist = s.db.execute(f"SELECT l.*, i.currency, i.direction FROM ledger l JOIN items i ON i.id=l.item_id"
                        f" WHERE l.item_id IN ({','.join('?' * len(ids))}) ORDER BY l.id DESC LIMIT 15", ids).fetchall()
    text = f"<b>{escape(name)}</b>\n\n" + ("\n".join(s.describe(x, u["tz"]) for x in rows[:20]) or "Долгов нет")
    text += "\n\n<b>История</b>\n" + "\n".join(
        f"{datetime.fromtimestamp(h['at'], ZoneInfo(u['tz'])):%d.%m.%y} "
        f"{'исправлено на' if h['fix'] else HISTORY[h['direction'], h['delta'] > 0]} "
        f"{s.money(h['delta'] if h['fix'] else abs(h['delta']), h['currency'])}" for h in hist)
    buttons = []
    owed = defaultdict(int)
    for x in rows:
        if x["direction"] == "owes_me":
            owed[x["currency"]] += x["left_"]
    if owed:
        total = ", ".join(f"{v / 100:g} {k}" for k, v in owed.items())
        msg = f"Салом, {name}! Напоминаю про долг: {total}. Когда будет удобно вернуть?"
        link = f"https://t.me/{(await bot.me()).username}"
        buttons.append([InlineKeyboardButton(text="✉️ Отправить вежливое напоминание",
                                             url=f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(msg)}")])
    if rows:
        buttons.append([btn("✅ Всё вернули", f"payall:{r['id']}")])
    buttons.append([btn("← Все долги", "debts")])
    await edit(c, text, kb(*buttons))


@dp.callback_query(F.data.startswith("payall:"))
async def on_payall(c: CallbackQuery):
    u = me(c)
    r, batch = s.get(u, int(c.data.split(":")[1])), new_batch()
    rows = [x for x in s.debts(u) if r and x["person"].casefold() == r["person"].casefold()]
    await c.answer()
    if rows:
        res = s.execute(u, batch, [ai.Action(op="pay_debt", target_ids=[x["id"] for x in rows])])
        await edit(c, "\n".join(res["lines"])[:4000], kb([btn("↩️ Отменить", f"undo:{batch}"), btn("← Все долги", "debts")]))


@dp.callback_query(F.data == "debts")
async def on_debts(c: CallbackQuery):
    await c.answer()
    await edit(c, *debts_view(me(c)))


# --- Общий список покупок ---

def family(u):
    owner = s.db.execute("SELECT * FROM users WHERE id=?", (u["list_id"],)).fetchone()
    others = s.db.execute("SELECT * FROM users WHERE list_id=? AND id!=?", (u["list_id"], u["id"])).fetchall()
    return owner, others


async def notify(bot: Bot, uid: int, text: str) -> None:
    try:
        await bot.send_message(uid, text, disable_notification=True)
    except Exception:
        log.info("Не доставлено пользователю %s", uid)


@dp.message(Command("family"))
async def family_cmd(m: Message, bot: Bot):
    u = me(m)
    owner, others = family(u)
    text = "<b>Общий список покупок</b>\n\n" + (
        "Вместе с вами: " + ", ".join(escape(o["name"] or "?") for o in others) if others else "Пока вы один(одна).")
    if owner["id"] != u["id"]:
        return await m.answer(text, reply_markup=kb([btn("Выйти из списка", "leave")]))
    link = f"https://t.me/{(await bot.me()).username}?start=fam_{u['code']}"
    text += f"\n\nОтправьте ссылку семье. Дела и долги они не увидят, только покупки:\n{link}"
    await m.answer(text, reply_markup=kb([btn("Убрать всех и сменить ссылку", "closefam")]) if others else None)


@dp.callback_query(F.data.startswith("join:"))
async def on_join(c: CallbackQuery, bot: Bot):
    u = me(c)
    owner = s.db.execute("SELECT * FROM users WHERE code=?", (c.data[5:],)).fetchone()
    await c.answer()
    if not owner or owner["list_id"] != owner["id"] or owner["id"] == u["id"]:
        return await edit(c, "Ссылка больше не действует.")
    if s.db.execute("SELECT 1 FROM users WHERE list_id=? AND id!=?", (u["id"], u["id"])).fetchone():
        return await edit(c, "К вашему списку уже подключены люди. Сначала уберите их в /family.")
    s.db.execute("UPDATE users SET list_id=? WHERE id=?", (owner["id"], u["id"]))
    await edit(c, "Готово! Список покупок теперь общий. Свой прежний список вы вернёте, если выйдете через /family.")
    await notify(bot, owner["id"], f"👨‍👩‍👧 {escape(u['name'] or 'Кто-то')} теперь в вашем списке покупок. Управлять: /family")


@dp.callback_query(F.data == "leave")
async def on_leave(c: CallbackQuery):
    s.db.execute("UPDATE users SET list_id=id WHERE id=?", (me(c)["id"],))
    await c.answer()
    await edit(c, "Вы вышли. Теперь у вас снова свой список.")


@dp.callback_query(F.data == "closefam")
async def on_close(c: CallbackQuery):
    u = me(c)
    s.db.execute("UPDATE users SET list_id=id WHERE list_id=?", (u["id"],))
    s.db.execute("UPDATE users SET code=? WHERE id=?", (s.secrets.token_urlsafe(9), u["id"]))
    await c.answer()
    await edit(c, "Готово. Список снова только ваш, старая ссылка не работает.")




def settings_view(u):
    mark = lambda on, t: ("• " if on else "") + t
    z = [btn(mark(u["tz"] == k, v), f"tz:{k}") for k, v in s.ZONES.items()]
    d = [btn(mark(u["digest"] == h, f"{h}:00" if h >= 0 else "Выкл."), f"digest:{h}") for h in (6, 7, 8, 9, -1)]
    return ("<b>Настройки</b>\n\nГород задаёт время напоминаний и валюту по умолчанию.\n"
            "Ряд с часами: когда присылать утреннюю сводку.\nСоветы: не чаще одного в день."), kb(
        z[:2], z[2:], d, [btn(mark(u["tips"], "💡 Советы: вкл." if u["tips"] else "💡 Советы: выкл."), f"tips:{1 - u['tips']}")])


@dp.message(Command("settings"))
async def settings(m: Message):
    text, markup = settings_view(me(m))
    await m.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith(("tz:", "digest:", "tips:")))
async def on_setting(c: CallbackQuery):
    key, val = c.data.split(":", 1)
    uid = me(c)["id"]
    if key == "tz" and val in s.ZONES:
        s.db.execute("UPDATE users SET tz=? WHERE id=?", (val, uid))
    elif key == "digest":
        s.db.execute("UPDATE users SET digest=? WHERE id=?", (int(val), uid))
    elif key == "tips":
        s.db.execute("UPDATE users SET tips=? WHERE id=?", (int(val == "1"), uid))
    await c.answer("Сохранено")
    await edit(c, *settings_view(s.user(uid)))




@dp.message(Command("premium"))
async def premium(m: Message, bot: Bot):
    u = me(m)
    p = s.plan(u)
    text = ("<b>Плюс</b>: сообщения без дневного лимита.\n"
            "<b>Магазин</b>: то же и выгрузка долгов и расходов в таблицу, /export.")
    if p != "free":
        text = f"У вас «{PLANS[p]}», оплачено до {s.fmt_time(u[p + '_until'], u['tz'])}.\n\n" + text
        if p == "plus":
            text += "\n\nЕсли перейдёте на «Магазин», отключите «Плюс» в настройках Telegram, иначе спишутся оба."
    rows = []
    for k in {"free": ("plus", "shop"), "plus": ("shop",), "shop": ()}[p]:
        link = await bot.create_invoice_link(
            title=f"Голос → дело: {PLANS[k]}", description="Подписка на 30 дней, продлевается автоматически",
            payload=k, currency="XTR", prices=[LabeledPrice(label="30 дней", amount=PRICES[k])],
            subscription_period=MONTH)
        rows.append([InlineKeyboardButton(text=f"{PLANS[k]}: {PRICES[k]} ⭐ в месяц", url=link, style="success")])
    await m.answer(text, reply_markup=kb(*rows) if rows else None)


@dp.message(Command("paysupport"))
async def paysupport(m: Message):
    await m.answer(f"Вопросы об оплате: {escape(SUPPORT)}" if SUPPORT else "Контакт поддержки пока не указан.")


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await q.answer(ok=q.invoice_payload in PLANS, error_message="Счёт устарел, откройте /premium")


@dp.message(F.successful_payment)
async def paid(m: Message):
    p, u = m.successful_payment, me(m)
    k = p.invoice_payload if p.invoice_payload in PLANS else "plus"
    until = p.subscription_expiration_date or int(time.time()) + MONTH
    until = int(until.timestamp()) if isinstance(until, datetime) else int(until)
    s.db.execute("INSERT OR IGNORE INTO payments VALUES(?,?,?,?,?)",
                 (p.telegram_payment_charge_id, u["id"], k, p.total_amount, int(time.time())))
    s.db.execute(f"UPDATE users SET {k}_until=MAX({k}_until,?) WHERE id=?", (until, u["id"]))
    await m.answer(f"Спасибо! «{PLANS[k]}» работает до {s.fmt_time(until, u['tz'])}.")


@dp.message(Command("export"))
async def export(m: Message):
    u = me(m)
    if s.plan(u) != "shop":
        return await m.answer("Выгрузка есть в тарифе «Магазин»: /premium")
    safe = lambda v: "'" + v if v[:1] in ("=", "+", "-", "@") else v  # чтобы Excel не принял текст за формулу
    num = lambda v: f"{(v or 0) / 100:.2f}".replace(".", ",")
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Дата", "Тип", "Человек или категория", "Описание", "Сумма", "Осталось", "Валюта"])
    for r in s.db.execute("SELECT * FROM items WHERE user_id=? AND kind IN ('debt','expense') AND done!=2 ORDER BY id",
                          (u["id"],)):
        debt = r["kind"] == "debt"
        w.writerow([datetime.fromtimestamp(r["created_at"], ZoneInfo(u["tz"])).strftime("%d.%m.%Y"),
                    ("Должны мне" if r["direction"] == "owes_me" else "Должен я") if debt else "Расход",
                    safe((r["person"] if debt else r["category"]) or ""), safe(r["text"]), num(r["amount"]),
                    num(r["left_"]) if debt else "", safe(r["currency"] or "")])
    await m.answer_document(BufferedInputFile(buf.getvalue().encode("utf-8-sig"), "dolgi-i-rashody.csv"))




wants_hw: dict[int, float] = {}  # кто нажал «ДЗ» и сейчас пришлёт фото задачи


async def in_homework(m: Message) -> bool:
    return bool(m.from_user and s.homework(m.from_user.id))


def hw_kb(hw, solved: bool) -> InlineKeyboardMarkup:
    sid = hw["sid"]
    if solved:
        return kb([btn("🔁 Похожая задача", f"hw:more:{sid}")], [btn("🏁 Закончить", f"hw:end:{sid}")])
    show = [btn("📖 Показать решение", f"hw:show:{sid}")] if hw["hints"] >= HW_HINTS else []
    return kb([btn("💡 Подсказка", f"hw:hint:{sid}")], show, [btn("🏁 Закончить", f"hw:end:{sid}")])


async def fetch(bot: Bot, file_id: str) -> bytes:
    buf = io.BytesIO()
    await bot.download(file_id, destination=buf)
    return buf.getvalue()


async def hw_turn(bot: Bot, uid: int, mode: str, *, text: str = "", photo: list | None = None,
                  voice=None, sid: str | None = None) -> None:
    """Один ход репетитора. sid приходит от кнопки: кнопки прошлой задачи не должны менять новую."""
    async with locks[uid]:
        u, hw = s.user(uid), s.homework(uid)
        if not photo and (not hw or sid and hw["sid"] != sid):
            await bot.send_message(uid, "Эта задача уже закрыта. Отправьте фото новой.")
            return
        if mode == "РЕШЕНИЕ" and hw["hints"] < HW_HINTS:
            return
        day = s.now(u).date().isoformat()
        if not s.take_quota(u, day, FREE):
            await bot.send_message(uid, f"Бесплатные сообщения на сегодня закончились ({FREE}). Без лимита: /premium")
            return
        status = await bot.send_message(uid, "📚 Думаю…")
        try:
            if voice:
                text = await speech.transcribe(await fetch(bot, voice.file_id), voice.mime_type or "audio/ogg")
                if not text:
                    s.return_quota(uid, day)
                    await status.edit_text("Не расслышал. Повторите, пожалуйста.")
                    return
            photos = ((json.loads(hw["photos"]) if hw else []) + ([photo] if photo else []))[-4:]
            history = json.loads(hw["history"]) if hw else []
            images = [(await fetch(bot, f), mime) for f, mime in photos]
            said = text or {"РЕШЕНИЕ": "Покажи решение", "ПОХОЖАЯ": "Дай похожую задачу"}.get(mode, "")
            said = said or ("(прислал фото)" if photo else "Нужна подсказка")
            t = await tutor.turn(images, mode, said[:3000], hw["task"] if hw else "", hw["solution"] if hw else "", history)
        except Exception:
            log.exception("Ошибка в режиме ДЗ")
            s.return_quota(uid, day)
            await status.edit_text("Не получилось обработать. Попробуйте ещё раз, лимит не списан.")
            return
        if t.status in ("unreadable", "not_homework"):  # прежняя задача, если была, остаётся
            s.return_quota(uid, day)
            await status.edit_text(escape(t.reply)[:4000] or "Не смог прочитать задание. Сфотографируйте ближе и при хорошем свете.")
            return
        fresh = not hw or t.new_task and (photo or mode == "ПОХОЖАЯ")
        if fresh:
            history, photos = [], [] if mode == "ПОХОЖАЯ" else [photo]
        # выбор номера задания подсказкой не считается
        hints = (0 if fresh else hw["hints"]) + (t.status == "ok" and mode == "ПОДСКАЗКА")
        history += [["u", said[:1500]], ["b", t.reply[:3000]]]
        s.save_homework(uid, new_batch() if fresh else hw["sid"], photos, t.task[:4000], t.solution[:8000], history, hints)
        solved = t.solved or mode == "РЕШЕНИЕ"
        body = ("🎉 " if t.solved else "") + escape(t.reply)
        await status.edit_text(body if len(body) <= 4000 else escape(t.reply[:3000]) + "…",
                               reply_markup=hw_kb(s.homework(uid), solved))


@dp.message(F.text == HW_BUTTON)
@dp.message(Command("dz"))
async def hw_start(m: Message):
    hw = s.homework(me(m)["id"])
    if hw:
        return await m.answer("Задача открыта. Пишите или говорите свой ответ, могу дать подсказку.", reply_markup=hw_kb(hw, False))
    wants_hw[m.from_user.id] = time.time() + 900  # следующее фото точно задача
    await m.answer("Сфотографируйте задачу и отправьте мне. Готовый ответ сразу не дам, зато помогу решить самому.\n\n"
                   "Если на фото несколько задач, подпишите номер.")


@dp.message(F.photo | F.document)
async def hw_photo(m: Message, bot: Bot):
    if m.photo:
        photo = [m.photo[-1].file_id, "image/jpeg"]
    else:
        d = m.document
        if d.mime_type not in ("image/jpeg", "image/png", "image/webp") or (d.file_size or 0) > 3_500_000:
            return await m.answer("Отправьте обычным фото, не файлом.")
        photo = [d.file_id, d.mime_type]
    u, caption = me(m), m.caption or ""
    if re.search(r"\b(чек|расход|касса)", caption.lower()):
        return await read_receipt(bot, u["id"], photo)
    if caption or s.homework(u["id"]) or wants_hw.get(u["id"], 0) > time.time():
        return await hw_turn(bot, u["id"], "ПОДСКАЗКА", text=caption, photo=photo)
    did = s.save_draft(u, "photo", {"photo": photo})
    await m.answer("Что на фото?", reply_markup=kb([btn("🧾 Чек", f"kind:r:{did}"), btn("📚 Задача", f"kind:h:{did}")]))


@dp.message(StateFilter(None), in_homework, F.voice | (F.text & ~F.text.startswith("/")))
async def hw_answer(m: Message, bot: Bot):
    if m.voice and m.voice.duration > MAX_SECONDS:
        return await m.answer(f"Слишком длинная запись. Максимум {MAX_SECONDS // 60} минуты.")
    await hw_turn(bot, me(m)["id"], "ПОДСКАЗКА", text=m.text or "", voice=m.voice)


@dp.callback_query(F.data.startswith("hw:"))
async def on_hw(c: CallbackQuery, bot: Bot):
    _, what, sid = c.data.split(":")
    uid = me(c)["id"]
    await c.answer()
    if c.message:
        try:
            await c.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            return  # кнопку уже нажали
    if what == "end":
        hw = s.homework(uid)
        if hw and hw["sid"] == sid:
            s.end_homework(uid)
        await bot.send_message(uid, "🏁 Закончили. Сообщения снова записываю в дела.")
    elif what in ("hint", "show", "more"):
        await hw_turn(bot, uid, {"hint": "ПОДСКАЗКА", "show": "РЕШЕНИЕ", "more": "ПОХОЖАЯ"}[what], sid=sid)


# --- Черновики: пересланное, длинное голосовое, план по шагам ---

SAFE = {"add_reminder", "add_shopping", "add_note"}  # что можно взять из чужого сообщения


def draft_view(u, did: str):
    """Список предложений. Нажатие на номер убирает или возвращает пункт."""
    d = s.draft(u, did, "acts")
    if not d:
        return "Это предложение устарело. Отправьте ещё раз.", None
    lines, nums = [], []
    for i, a in enumerate(d["actions"]):
        off = i in d["off"]
        line = s.preview(u, ai.Action(**a)).split("\n")[0]
        lines.append(f"{i + 1}. " + (f"<s>{line}</s>" if off else line))
        nums.append(btn(f"{'⬜️' if off else '✅'} {i + 1}", f"dt:{did}:{i}"))
    text = f"<b>{escape(d['title'])}</b>\n\n" + "\n".join(lines) + "\n\nНажмите номер, чтобы убрать лишнее."
    return text[:4000], kb(*[nums[i:i + 5] for i in range(0, len(nums), 5)],
                           [btn("💾 Сохранить", f"dok:{did}"), btn("❌ Не надо", f"dno:{did}")])


@dp.callback_query(F.data.startswith("dt:"))
async def on_draft_toggle(c: CallbackQuery):
    _, did, i = c.data.split(":")
    u, i = me(c), int(i)
    await c.answer()
    if d := s.draft(u, did, "acts"):
        d["off"] = [x for x in d["off"] if x != i] if i in d["off"] else [*d["off"], i]
        s.update_draft(did, d)
    await edit(c, *draft_view(u, did))


@dp.callback_query(F.data.startswith("dok:"))
async def on_draft_ok(c: CallbackQuery):
    u, batch = me(c), new_batch()
    d = s.take_draft(u, c.data[4:], "acts")
    if not d:
        return await c.answer("Уже сохранено или устарело.", show_alert=True)
    await c.answer()
    res = s.execute(u, batch, [ai.Action(**a) for i, a in enumerate(d["actions"]) if i not in d["off"]])
    await edit(c, "Записал:\n" + "\n".join(res["lines"])[:3800] if res["lines"] else "Ничего не выбрано.",
               result_kb(batch) if res["changed"] else None)


@dp.callback_query(F.data.startswith("dno:"))
async def on_draft_no(c: CallbackQuery):
    s.db.execute("DELETE FROM drafts WHERE id=? AND user_id=?", (c.data[4:], me(c)["id"]))
    await c.answer()
    await edit(c, "Хорошо, ничего не записал.")


async def propose(m: Message, bot: Bot, media) -> None:
    """Пересланное или длинное сообщение: конспект и дела, которые человек подтверждает сам."""
    u, fwd = me(m), bool(m.forward_origin)
    async with locks[u["id"]]:
        day = s.now(u).date().isoformat()
        if not s.take_quota(u, day, FREE):
            await m.answer(f"Бесплатные сообщения на сегодня закончились ({FREE}). Без лимита: /premium")
            return
        status = await m.answer("🎧 Слушаю и делаю конспект…" if media else "🔎 Ищу дела в сообщении…")
        try:
            text = m.text or ""
            if media:
                text = await speech.transcribe(await fetch(bot, media.file_id), media.mime_type or "audio/ogg")
            if not text:
                s.return_quota(u["id"], day)
                await status.edit_text("Не расслышал. Повторите, пожалуйста.")
                return
            parts = []
            if media and (media.duration or 0) >= LONG_SECONDS:
                d = await ai.digest(text)
                parts.append("📝 <b>Коротко</b>\n" + "\n".join("• " + escape(x) for x in d.points[:6]))
                if d.facts:
                    parts.append("📌 <b>Даты и суммы</b>\n" + "\n".join("• " + escape(x) for x in d.facts[:12]))
            parsed = await ai.parse(s.now(u), text=text, currency=s.currency(u), forwarded=fwd,
                                    words=[[w["wrong"], w["right_"]] for w in s.words(u)])
        except Exception:
            log.exception("Не удалось разобрать длинное или пересланное сообщение")
            s.return_quota(u["id"], day)
            await status.edit_text("Не получилось обработать. Попробуйте ещё раз, лимит не списан.")
            return
    ok = SAFE if fwd else SAFE | {"add_expense", "add_debt"}
    acts = [a for a in parsed.actions if a.op in ok and s.preview(u, a)][:15]
    if parts:
        await status.edit_text("\n\n".join(parts)[:4000])
    if acts:
        did = s.save_draft(u, "acts", {"title": "Нашёл дела. Сохранить?", "off": [], "actions": [a.model_dump() for a in acts]})
        text, markup = draft_view(u, did)
    else:
        text, markup = "Дел в этом сообщении не нашёл.", None
    if parts:
        await m.answer(text, reply_markup=markup)
    else:
        await status.edit_text(text, reply_markup=markup)


# --- Чек по фотографии ---

@dp.callback_query(F.data.startswith("kind:"))
async def on_photo_kind(c: CallbackQuery, bot: Bot):
    _, what, did = c.data.split(":")
    u = me(c)
    d = s.take_draft(u, did, "photo")
    await c.answer()
    if not d:
        return await edit(c, "Это фото уже обработано. Отправьте ещё раз.")
    await edit(c, "🧾 Читаю чек" if what == "r" else "📚 Это задача")
    if what == "r":
        await read_receipt(bot, u["id"], d["photo"])
    else:
        await hw_turn(bot, u["id"], "ПОДСКАЗКА", photo=d["photo"])


async def read_receipt(bot: Bot, uid: int, photo: list) -> None:
    u = s.user(uid)
    day = s.now(u).date().isoformat()
    if not s.take_quota(u, day, FREE):
        await bot.send_message(uid, f"Бесплатные сообщения на сегодня закончились ({FREE}). Без лимита: /premium")
        return
    status = await bot.send_message(uid, "🧾 Читаю чек…")
    try:
        d = s.check_receipt(await ai.receipt(await fetch(bot, photo[0]), photo[1]))
    except Exception:
        log.exception("Не удалось прочитать чек")
        s.return_quota(uid, day)
        await status.edit_text("Не получилось обработать. Попробуйте ещё раз, лимит не списан.")
        return
    if not d:
        s.return_quota(uid, day)
        await status.edit_text("Не вижу итог чека. Сфотографируйте его целиком, ближе и при хорошем свете.")
        return
    cur = d["currency"] or s.currency(u)
    text = f"🧾 <b>{escape(d['shop'] or 'Чек')}</b>" + (f", {escape(d['date'])}" if d["date"] else "") + "\n\n"
    text += "\n".join(f"{escape(n)}: {s.money(a, cur)}" for n, a in d["items"][:30])
    text += f"\n\n<b>Итого: {s.money(d['total'], cur)}</b>\nКатегория: {d['category']}"
    if d["items"] and d["sum"] != d["total"]:  # сложил код, а не ИИ
        text += f"\n\n⚠️ Товары в сумме дают {s.money(d['sum'], cur)}, а в чеке другой итог. Проверьте перед записью."
    did = s.save_draft(u, "receipt", d)
    await status.edit_text(text[:4000], reply_markup=kb([btn("💾 Записать расход", f"rok:{did}"), btn("❌ Не надо", f"dno:{did}")]))


@dp.callback_query(F.data.startswith("rok:"))
async def on_receipt_ok(c: CallbackQuery):
    u, batch = me(c), new_batch()
    d = s.take_draft(u, c.data[4:], "receipt")
    if not d:
        return await c.answer("Уже записано или устарело.", show_alert=True)
    await c.answer("Записал")
    await edit(c, "Записал:\n" + "\n".join(s.save_receipt(u, batch, d)), result_kb(batch))


# --- Обзор недели ---

@dp.message(F.text == WEEK_BUTTON)
@dp.message(Command("week"))
async def week(m: Message, state: FSMContext):
    await state.clear()
    u = me(m)
    facts = s.week_facts(u)
    if not facts:
        return await m.answer("За неделю пока нечего показать. Скажите боту о делах и расходах.")
    text, day = "", s.now(u).date().isoformat()
    if s.take_quota(u, day, FREE):
        try:
            text = escape(await ai.review(re.sub(r"<[^>]+>", "", facts)))[:1500] + "\n\n"
        except Exception:  # без ИИ обзор всё равно полезен: числа посчитал код
            log.exception("Обзор без текста")
            s.return_quota(u["id"], day)
    await m.answer(f"📈 <b>Обзор недели</b>\n\n{text}{facts}"[:4000],
                   reply_markup=kb([btn("🔊 Прочитать вслух", "say:week")]) if CAN_SPEAK else None)


# --- Поиск ---

def found_view(u, query: str, rows) -> str:
    if not rows:
        return f"🔎 По запросу «{escape(query[:100])}» ничего не нашёл."
    lines = [f"{'✔️ ' if r['done'] else ''}{s.describe(r, u['tz'])[:300]}"
             f" ({datetime.fromtimestamp(r['created_at'], ZoneInfo(u['tz'])):%d.%m.%y})" for r in rows[:15]]
    return f"🔎 <b>{escape(query[:100])}</b>\n\n" + "\n".join(lines) + (f"\n\nи ещё {len(rows) - 15}" if len(rows) > 15 else "")


async def search_view(u, query: str) -> str:
    """Сначала ИИ ищет по смыслу. Его номера проверяем: показываем только записи этого человека."""
    rows = {r["id"]: r for r in s.archive(u)}
    ids = await ai.search(query, s.for_search(rows.values())) if rows else []
    return found_view(u, query, [rows[i] for i in dict.fromkeys(ids) if i in rows])


@dp.message(Command("find"))
async def find(m: Message, command: CommandObject):
    query = (command.args or "").strip()
    if not query:
        return await m.answer("Напишите, что искать: /find Фарход\nИли спросите: «что я говорил про ремонт машины?»")
    u = me(m)
    await m.answer(found_view(u, query, s.find_words(u, query)))


# --- Словарь ---

def words_view(u):
    rows = s.words(u)
    text = "<b>Мой словарь</b>\n\n" + ("\n".join(f"{n}. {escape(w['wrong'])} → <b>{escape(w['right_'])}</b>"
                                                for n, w in enumerate(rows, 1)) or "Пусто")
    text += "\n\nСлова попадают сюда, когда вы исправляете имя или текст. Добавить самому: /words фарук = Фарход"
    b = [btn(f"🗑 {n}", f"wdel:{w['id']}") for n, w in enumerate(rows, 1)]
    return text, kb(*[b[i:i + 5] for i in range(0, len(b), 5)]) if b else None


@dp.message(Command("words"))
async def words_cmd(m: Message, command: CommandObject):
    u, pair = me(m), (command.args or "").split("=")
    if len(pair) == 2:
        s.learn(u, None, pair[0], pair[1])
    text, markup = words_view(u)
    await m.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("wdel:"))
async def on_word_delete(c: CallbackQuery):
    u = me(c)
    s.db.execute("DELETE FROM words WHERE id=? AND user_id=?", (int(c.data[5:]), u["id"]))
    await c.answer("Удалено")
    await edit(c, *words_view(u))


# --- Голосовой ответ ---

def spoken(html: str) -> str:
    """Убираем разметку и значки, чтобы их не читали вслух."""
    text = unescape(re.sub(r"<[^>]+>", "", html))
    return re.sub(r"[^\w\s.,:;!?()%«»-]", "", text).strip()[:900]


@dp.callback_query(F.data.startswith("say:"))
async def on_say(c: CallbackQuery, bot: Bot):
    u = me(c)
    day = s.now(u).date().isoformat()
    text = spoken(s.week_facts(u) if c.data == "say:week" else view(u, "today")[0])
    if not s.take_quota(u, day, FREE):
        return await c.answer("Бесплатные сообщения на сегодня закончились.", show_alert=True)
    await c.answer("Записываю голос…")
    try:
        audio = await speech.say(text)
    except Exception:
        log.exception("Озвучка не сработала")
        s.return_quota(u["id"], day)
        await bot.send_message(u["id"], "Не получилось озвучить. Проверьте, что у ключа ElevenLabs включён Text to Speech.")
        return
    await bot.send_voice(u["id"], BufferedInputFile(audio, "otvet.mp3"))


# --- Советы ---

@dp.callback_query(F.data.startswith("tipadd:"))
async def on_tip_add(c: CallbackQuery):
    u, batch = me(c), new_batch()
    r = s.get(u, int(c.data[7:]))
    await c.answer()
    if r and r["kind"] == "shopping":
        res = s.execute(u, batch, [ai.Action(op="add_shopping", text=r["text"])])
        await edit(c, "Записал:\n" + "\n".join(res["lines"]), result_kb(batch))


async def send_tips(bot: Bot) -> None:
    """Не чаще одного совета в день, только днём и только тем, кто включил их в /settings."""
    for u in s.db.execute("SELECT * FROM users WHERE tips=1").fetchall():
        n = s.now(u)
        if not 12 <= n.hour < 18 or s.db.execute("SELECT 1 FROM tips WHERE user_id=? AND at>?", (
                u["id"], int(n.replace(hour=0, minute=0, second=0).timestamp()))).fetchone():
            continue
        if found := s.tip(u):
            kind, text, item_id = found
            button = {"debt": btn("✉️ Подготовить", f"who:{item_id}"), "buy": btn("🛒 Добавить", f"tipadd:{item_id}"),
                      "task": btn("✅ Сделано", f"fired:ok:{item_id}")}[kind]
            try:
                await bot.send_message(u["id"], text, disable_notification=True, reply_markup=kb([button]))
            except Exception:
                log.info("Совет не доставлен %s", u["id"])


# --- Главное: голос или текст -> действия ---

@dp.message(StateFilter(None), F.voice | F.audio | (F.text & ~F.text.startswith("/")))
async def handle(m: Message, bot: Bot):
    u, media = me(m), m.voice or m.audio
    if media and ((media.duration or 0) > MAX_LONG or (media.file_size or 0) > 14_000_000):
        return await m.answer(f"Слишком длинная запись. Максимум {MAX_LONG // 60} минут.")
    if m.forward_origin or media and (media.duration or 0) >= LONG_SECONDS:
        return await propose(m, bot, media)  # чужое или длинное: сначала показать, потом сохранять
    async with locks[u["id"]]:  # сообщения одного человека идут строго по очереди
        u, day = s.user(u["id"]), s.now(u).date().isoformat()
        if not s.take_quota(u, day, FREE):
            return await m.answer(f"Бесплатные сообщения на сегодня закончились ({FREE}). Без лимита: /premium")
        status = await m.answer("🎧 Разбираю…")
        batch = new_batch()
        dialog = u["ask"] if u["ask"] and u["ask_until"] > time.time() else ""
        try:
            kw = {"items": s.ai_context(u), "currency": s.currency(u), "dialog": dialog,
                  "words": [[w["wrong"], w["right_"]] for w in s.words(u)]}
            if media:
                buf = io.BytesIO()
                await bot.download(media, destination=buf)
                parsed = await ai.parse(s.now(u), audio=buf.getvalue(), mime=media.mime_type or "audio/ogg", **kw)
            else:
                parsed = await ai.parse(s.now(u), text=m.text, **kw)
            res = s.execute(u, batch, parsed.actions)
        except Exception:
            log.exception("Не удалось разобрать сообщение")
            s.return_quota(u["id"], day)
            return await status.edit_text("Не получилось обработать. Попробуйте ещё раз, лимит не списан.")
        said = parsed.transcript or m.text or ""
        ask = (f"\nПРОДОЛЖЕНИЕ РАЗГОВОРА. Раньше человек сказал: «{said[:600]}». Ты спросил: «{res['ask'][:300]}». "
               "Новое сообщение, скорее всего, ответ: собери из них недостающее действие. "
               "Остальное из прошлого сообщения уже выполнено, не повторяй.") if res["ask"] else None
        s.db.execute("UPDATE users SET ask=?, ask_until=? WHERE id=?", (ask, int(time.time()) + 600, u["id"]))

    parts = [f"<i>«{escape(said[:600])}»</i>"] if media and said else []
    if res["lines"]:
        parts.append(("Записал:\n" if res["changed"] else "") + "\n".join(res["lines"]))
    if res["ask"]:
        parts.append("❓ " + escape(res["ask"]))
    markup = result_kb(batch) if res["changed"] else None
    if not (res["lines"] or res["ask"] or res["queries"] or res["search"] or res["plan"]):
        s.return_quota(u["id"], day)
        parts.append("Не нашёл здесь дел. Скажите, например: «Завтра в 9 позвонить маме».")
    if len(res["queries"]) == 1 and not (res["lines"] or res["ask"]):
        text, markup = view(u, *res["queries"][0])
        parts.append(text)
        res["queries"] = []
    extra = None
    try:
        if res["plan"]:
            extra = draft_view(u, s.save_draft(u, "acts", {"title": f"🧩 План: {res['plan'][:200]}", "off": [], "actions": [
                a.model_dump() for a in await ai.plan(res["plan"], s.now(u))]}))
        elif res["search"]:
            extra = await search_view(u, res["search"]), None
    except Exception:
        log.exception("Не удалось выполнить поиск или план")
        extra = "Не получилось обработать запрос. Попробуйте ещё раз.", None
    if extra and not parts:
        parts, markup = [extra[0]], extra[1]
    elif extra:
        await m.answer(extra[0], reply_markup=extra[1])
    text = "\n\n".join(parts) or "Вот что нашёл:"
    if len(text) > 4000:
        text = f"Готово, записей: {len(res['lines'])}. Они в меню внизу."
    await status.edit_text(text, reply_markup=markup)
    for q in res["queries"][:3]:
        text, markup = view(u, *q)
        await m.answer(text, reply_markup=markup)
    if res["shopping"]:
        for o in family(u)[1]:
            await notify(bot, o["id"], f"🛒 {escape(u['name'] or 'Семья')}: " + escape(", ".join(res["shopping"]))[:1000])


# --- Фоновые задачи: всё лежит в базе, поэтому переживает перезапуск ---

async def send_due(bot: Bot) -> None:
    rows = s.db.execute("SELECT i.*, u.tz FROM items i JOIN users u ON u.id=i.user_id WHERE i.done=0"
                        " AND i.remind_at<=? ORDER BY i.remind_at LIMIT 200", (int(time.time()),)).fetchall()
    for r in rows:
        if r["kind"] == "debt":
            text = "Напоминаю о долге\n" + s.describe(r, r["tz"])
        elif r["event_at"] > time.time() + 30:
            text = f"🔔 Скоро, {s.fmt_time(r['event_at'], r['tz'])}: {escape(r['text'])}"
        else:
            text = f"⏰ {escape(r['text'])}"
        row = [btn("✅ Вернули" if r["kind"] == "debt" else "✅ Сделано", f"fired:ok:{r['id']}"),
               btn("🕐 Через час", f"fired:snooze:{r['id']}")]
        try:
            await bot.send_message(r["user_id"], text, reply_markup=kb(
                row, [btn("🔕 Больше не повторять", f"fired:stop:{r['id']}")] if r["repeat"] else []))
        except (TelegramForbiddenError, TelegramBadRequest):
            log.warning("Пользователь %s недоступен", r["user_id"])
        except Exception:
            log.exception("Повторю напоминание %s позже", r["id"])
            continue
        s.after_fire(r, r["tz"])
        await asyncio.sleep(0.05)


async def send_digests(bot: Bot) -> None:
    for u in s.db.execute("SELECT * FROM users WHERE digest>=0").fetchall():
        n = s.now(u)
        today = n.date().isoformat()
        if u["last_digest"] == today or not u["digest"] <= n.hour < u["digest"] + 2:
            continue
        s.db.execute("UPDATE users SET last_digest=? WHERE id=?", (today, u["id"]))
        rows, shop = s.tasks(u, s.day_end(u)), s.shopping(u)
        if not rows and not shop:
            continue
        text = "☀️ <b>Доброе утро!</b>\n\n" + ("\n".join(s.describe(r, u["tz"]) for r in rows[:20]) or "Дел со временем нет.")
        if shop:
            text += "\n\n🛒 Купить: " + escape(", ".join(r["text"] for r in shop[:15]))
        await notify(bot, u["id"], text[:4000] if len(text) <= 4000 else "☀️ Доброе утро! Дел много, откройте «📅 Сегодня».")
        await asyncio.sleep(0.05)


async def background(bot: Bot) -> None:
    while True:
        for job in (send_due, send_digests, send_tips):
            try:
                await job(bot)
            except Exception:
                log.exception("Ошибка в фоновой задаче")
        await asyncio.sleep(15)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    for key in ("BOT_TOKEN", "ANTHROPIC_API_KEY", speech.ENGINES[speech.ENGINE][1]):
        if key and not os.getenv(key):
            raise SystemExit(f"Заполните {key} в файле .env")
    bot = Bot(os.environ["BOT_TOKEN"], default=DefaultBotProperties(parse_mode="HTML"))
    await bot.set_my_commands([BotCommand(command=a, description=b) for a, b in [
        ("today", "Дела на сегодня"), ("shop", "Покупки"), ("debts", "Долги"), ("money", "Расходы"), ("dz", "Помощь с домашкой"), ("history", "История и отмена"),
        ("budget", "Бюджет на месяц"), ("week", "Обзор недели"), ("find", "Поиск"), ("words", "Мой словарь"),
        ("family", "Общий список покупок"), ("settings", "Город и сводка"), ("premium", "Подписка"),
        ("export", "Выгрузка в таблицу"), ("paysupport", "Вопросы об оплате")]])
    task = asyncio.create_task(background(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())