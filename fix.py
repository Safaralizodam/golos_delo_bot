"""Функция 1: исправление записи и история действий."""
import re
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import store as s

router = Router()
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


# --- 1. Кнопки ---

def button(text: str, data: str, style: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data, style=style)


def keyboard(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows if r])


def buttons(batch: str) -> InlineKeyboardMarkup:
    """Кнопки под ответом бота. «Исправить» есть, только если есть что исправлять."""
    row = [button("↩️ Отменить", f"undo:{batch}", "danger")]
    if s.created_in(batch):
        row.append(button("✏️ Исправить", f"fix:{batch}", "primary"))
    return keyboard(row)


# --- 2. Понимаем новое значение (без ИИ) ---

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


# --- 3. Меняем запись ---

def apply(u, r, field: str, text: str) -> tuple[str | None, str]:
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
    return batch, s.describe(r2, u["tz"])


# --- 4. Нажатия на кнопки ---

async def show(c: CallbackQuery, text: str, markup=None) -> None:
    if c.message:
        try:
            await c.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest:
            pass  # на экране уже этот текст


def choose_field(u, r):
    """Экран «Что исправить?»"""
    row = [button(NAMES[f], f"ff:{r['id']}:{f}") for f in FIELDS[r["kind"]]]
    return s.describe(r, u["tz"]) + "\n\nЧто исправить?", keyboard(row, [button("❌ Не надо", "fixno")])


@router.callback_query(F.data.startswith("fix:"))
async def on_fix(c: CallbackQuery):
    u = s.user(c.from_user.id)
    rows = [r for i in s.created_in(c.data[4:]) if (r := s.get(u, i)) and not r["done"]]
    if not rows:
        return await c.answer("Исправлять уже нечего.", show_alert=True)
    await c.answer()
    if len(rows) == 1:
        return await show(c, *choose_field(u, rows[0]))
    text = "\n".join(f"{n}. {s.describe(r, u['tz'])}" for n, r in enumerate(rows, 1))
    nums = [button(f"✏️ {n}", f"fi:{r['id']}") for n, r in enumerate(rows, 1)]
    await show(c, text + "\n\nКакую запись исправить?",
               keyboard(*[nums[i:i + 5] for i in range(0, len(nums), 5)], [button("❌ Не надо", "fixno")]))


@router.callback_query(F.data.startswith("fi:"))
async def on_item(c: CallbackQuery):
    u = s.user(c.from_user.id)
    r = s.get(u, int(c.data[3:]))
    await c.answer()
    await show(c, *(choose_field(u, r) if r and not r["done"] else ("Этой записи уже нет.",)))


@router.callback_query(F.data.startswith("ff:"))
async def on_field(c: CallbackQuery, state: FSMContext):
    _, item_id, field = c.data.split(":")
    await c.answer()
    if field == "category":
        b = [button(x, f"fc:{item_id}:{i}") for i, x in enumerate(CATEGORIES)]
        return await show(c, "Выберите категорию:", keyboard(b[:3], b[3:6], b[6:]))
    await state.set_state(Fix.value)                             # теперь ждём текст
    await state.update_data(item=int(item_id), field=field)      # запоминаем, что именно меняем
    await show(c, ASK[field], keyboard([button("❌ Не надо", "fixno")]))


@router.callback_query(F.data.startswith("fc:"))
async def on_category(c: CallbackQuery):
    _, item_id, i = c.data.split(":")
    u = s.user(c.from_user.id)
    batch, text = apply(u, s.get(u, int(item_id)), "category", CATEGORIES[int(i)])
    await c.answer()
    await show(c, ("Исправил:\n" if batch else "") + text, buttons(batch) if batch else None)


@router.callback_query(F.data == "fixno")
async def on_no(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    await show(c, "Оставил как было. Изменить позже: /history")


@router.message(Fix.value, F.text, ~F.text.startswith("/"))
async def on_value(m: Message, state: FSMContext):
    data, u = await state.get_data(), s.user(m.from_user.id)
    r = s.get(u, data["item"])
    batch, text = apply(u, r, data["field"], m.text)
    if batch or not r or r["done"]:
        await state.clear()  # при ошибке ввода не очищаем: пусть попробует ещё раз
    await m.answer(("Исправил:\n" if batch else "") + text, reply_markup=buttons(batch) if batch else None)


@router.message(Fix.value, F.voice)
async def on_voice(m: Message):
    await m.answer("Исправление напишите текстом, чтобы голос не ошибся второй раз.")


# --- 5. История ---

def history_view(u):
    rows = s.history(u, 10)
    if not rows:
        return "<b>История</b>\n\nПусто", None
    b = [button(f"↩️ {n}", f"hist:{batch}") for n, (batch, _) in enumerate(rows, 1)]
    text = "\n".join(f"{n}. {line}" for n, (_, line) in enumerate(rows, 1))
    return f"<b>Последние действия</b>\n\n{text}\n\nНажмите номер, чтобы отменить.", keyboard(b[:5], b[5:])


@router.message(Command("history"))
async def on_history(m: Message, state: FSMContext):
    await state.clear()
    text, markup = history_view(s.user(m.from_user.id, m.from_user.full_name))
    await m.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("hist:"))
async def on_history_undo(c: CallbackQuery):
    u = s.user(c.from_user.id)
    if not s.undo(u, c.data[5:]):
        return await c.answer("Сначала отмените более новое действие с этой записью.", show_alert=True)
    await c.answer("Отменено")
    await show(c, *history_view(u))