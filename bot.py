"""Бот «Голос -> дело»: всё, что связано с Telegram."""
import asyncio
import csv
import io
import json
import logging
import os
import time
import uuid
from collections import defaultdict
from datetime import datetime
from html import escape
from urllib.parse import quote
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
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
MAX_SECONDS = 180
HISTORY = {("owes_me", True): "взял(а)", ("owes_me", False): "вернул(а)",
           ("i_owe", True): "вы взяли", ("i_owe", False): "вы вернули"}
MONTH = 2_592_000  # Telegram принимает для подписки только 30 дней

dp = Dispatcher()
dp.message.filter(F.chat.type == "private")
locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
MENU = {"📅 Сегодня": "today", "📋 Все дела": "all", "🛒 Покупки": "shopping",
        "💰 Долги": "debts", "📊 Расходы": "expenses"}
HW_BUTTON = "📚 ДЗ"
HW_HINTS = 2  # после скольких подсказок можно открыть решение
# Цвет кнопок: "primary" синий, "success" зелёный, "danger" красный, None обычный.

MENU_COLORS = {"📅 Сегодня": "primary", "📋 Все дела": "primary", "🛒 Покупки": None,
               "💰 Долги": None, "📊 Расходы": None, HW_BUTTON: "success"}
COLORS = {"done:": "success", "fired:ok": "success", "payall:": "success", "join:": "success", "hw:more": "success",
          "hw:hint": "primary", "undo:": "danger", "fired:stop": "danger", "closefam": "danger", "leave": "danger"}


def key(text: str) -> KeyboardButton:
    return KeyboardButton(text=text, style=MENU_COLORS.get(text))


MENU_KB = ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
    [key(t) for t in list(MENU)[:2]], [key(t) for t in list(MENU)[2:]], [key(HW_BUTTON)]])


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


def view(u, name: str, person: str = ""):
    if name == "shopping":
        return checklist(u, name, "Покупки" + (" (общий список)" if family(u)[1] else ""), s.shopping(u))
    if name == "debts":
        return debts_view(u, person)
    if name == "expenses":
        return expenses_view(u)
    if name == "all":
        return checklist(u, name, "Все дела", s.tasks(u))
    if name == "tomorrow":
        return checklist(u, name, "Завтра", [r for r in s.tasks(u, s.day_end(u, 2)) if r["event_at"] >= s.day_end(u)])
    if name == "week":
        return checklist(u, name, "Ближайшие 7 дней", s.tasks(u, s.day_end(u, 7)))
    return checklist(u, "today", "Сегодня", s.tasks(u, s.day_end(u)))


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
        "📚 Отправьте фото задачи, и я помогу решить её подсказками\n\n"
        "/family общий список покупок\n/settings город и утренняя сводка\n/premium подписка\n\n"
        f"Бесплатно: сообщений в день до {FREE}. Сообщения обрабатывают внешние ИИ-сервисы.", reply_markup=MENU_KB)


@dp.message(F.text.in_(MENU))
async def menu(m: Message):
    text, markup = view(me(m), MENU[m.text])
    await m.answer(text, reply_markup=markup)


@dp.message(Command("today", "shop", "debts", "money"))
async def commands(m: Message, command: CommandObject):
    text, markup = view(me(m), {"shop": "shopping", "money": "expenses"}.get(command.command, command.command))
    await m.answer(text, reply_markup=markup)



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
        f"{HISTORY[h['direction'], h['delta'] > 0]} "
        f"{s.money(abs(h['delta']), h['currency'])}" for h in hist)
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
            "Нижний ряд: когда присылать утреннюю сводку."), kb(z[:2], z[2:], d)


@dp.message(Command("settings"))
async def settings(m: Message):
    text, markup = settings_view(me(m))
    await m.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith(("tz:", "digest:")))
async def on_setting(c: CallbackQuery):
    key, val = c.data.split(":", 1)
    uid = me(c)["id"]
    if key == "tz" and val in s.ZONES:
        s.db.execute("UPDATE users SET tz=? WHERE id=?", (val, uid))
    elif key == "digest":
        s.db.execute("UPDATE users SET digest=? WHERE id=?", (int(val), uid))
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
    await m.answer("Сфотографируйте задачу и отправьте мне. Готовый ответ сразу не дам, зато помогу решить самому.\n\n"
                   "Если на фото несколько задач, подпишите номер.")


@dp.message(F.photo | F.document)
async def hw_photo(m: Message, bot: Bot):
    if m.photo:
        photo = [m.photo[-1].file_id, "image/jpeg"]
    else:
        d = m.document
        if d.mime_type not in ("image/jpeg", "image/png", "image/webp") or (d.file_size or 0) > 3_500_000:
            return await m.answer("Отправьте задачу обычным фото, не файлом.")
        photo = [d.file_id, d.mime_type]
    await hw_turn(bot, me(m)["id"], "ПОДСКАЗКА", text=m.caption or "", photo=photo)


@dp.message(in_homework, F.voice | (F.text & ~F.text.startswith("/")))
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


# --- Главное: голос или текст -> действия ---

@dp.message(F.voice | F.audio | (F.text & ~F.text.startswith("/")))
async def handle(m: Message, bot: Bot):
    u, media = me(m), m.voice or m.audio
    if media and ((media.duration or 0) > MAX_SECONDS or (media.file_size or 0) > 14_000_000):
        return await m.answer(f"Слишком длинная запись. Максимум {MAX_SECONDS // 60} минуты.")
    async with locks[u["id"]]:  # сообщения одного человека идут строго по очереди
        u, day = s.user(u["id"]), s.now(u).date().isoformat()
        if not s.take_quota(u, day, FREE):
            return await m.answer(f"Бесплатные сообщения на сегодня закончились ({FREE}). Без лимита: /premium")
        status = await m.answer("🎧 Разбираю…")
        batch = new_batch()
        dialog = u["ask"] if u["ask"] and u["ask_until"] > time.time() else ""
        try:
            kw = {"items": s.ai_context(u), "currency": s.currency(u), "dialog": dialog}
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
        parts.append("\n".join(res["lines"]))
    if res["ask"]:
        parts.append("❓ " + escape(res["ask"]))
    markup = kb([btn("↩️ Отменить", f"undo:{batch}")]) if res["changed"] else None
    if not (res["lines"] or res["ask"] or res["queries"]):
        s.return_quota(u["id"], day)
        parts.append("Не нашёл здесь дел. Скажите, например: «Завтра в 9 позвонить маме».")
    if len(res["queries"]) == 1 and not (res["lines"] or res["ask"]):
        text, markup = view(u, *res["queries"][0])
        parts.append(text)
        res["queries"] = []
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
        for job in (send_due, send_digests):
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
        ("today", "Дела на сегодня"), ("shop", "Покупки"), ("debts", "Долги"), ("money", "Расходы"), ("dz", "Помощь с домашкой"),
        ("family", "Общий список покупок"), ("settings", "Город и сводка"), ("premium", "Подписка"),
        ("export", "Выгрузка в таблицу"), ("paysupport", "Вопросы об оплате")]])
    task = asyncio.create_task(background(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())