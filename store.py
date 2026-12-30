"""База и вся логика: записи, долги, повторы, отмена. О Telegram этот файл не знает."""
import calendar
import json
import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from html import escape, unescape
from zoneinfo import ZoneInfo

ZONES = {"Asia/Dushanbe": "Душанбе", "Europe/Moscow": "Москва",
         "Asia/Yekaterinburg": "Екатеринбург", "Asia/Novosibirsk": "Новосибирск"}
DEBT_EVERY_DAYS = 7
REPEAT = {"daily": "каждый день", "weekdays": "по будням", "weekly": "каждую неделю",
          "monthly": "каждый месяц"}

db = sqlite3.connect(os.getenv("DB_PATH", "bot.db"), isolation_level=None)
db.row_factory = sqlite3.Row
db.executescript("""
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, name TEXT, tz TEXT NOT NULL DEFAULT 'Asia/Dushanbe',
  digest INTEGER NOT NULL DEFAULT 8, last_digest TEXT, list_id INTEGER NOT NULL, code TEXT NOT NULL UNIQUE,
  plus_until INTEGER NOT NULL DEFAULT 0, shop_until INTEGER NOT NULL DEFAULT 0,
  ask TEXT, ask_until INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS usage(user_id INTEGER, day TEXT, n INTEGER, PRIMARY KEY(user_id, day));
-- amount и left_ хранятся в сотых долях, чтобы не терять дирамы на округлении
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, list_id INTEGER, kind TEXT NOT NULL,
  text TEXT NOT NULL, person TEXT, amount INTEGER, left_ INTEGER, currency TEXT, direction TEXT,
  category TEXT, event_at INTEGER, remind_at INTEGER, before_min INTEGER NOT NULL DEFAULT 0,
  repeat TEXT, month_day INTEGER, done INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS due ON items(done, remind_at);
CREATE INDEX IF NOT EXISTS mine ON items(user_id, done, kind);
CREATE TABLE IF NOT EXISTS ledger(  -- история долгов: выдал / вернули
  id INTEGER PRIMARY KEY, batch TEXT, item_id INTEGER, user_id INTEGER, delta INTEGER, at INTEGER);
CREATE TABLE IF NOT EXISTS journal( -- снимки до изменения, нужны для «Отменить»
  id INTEGER PRIMARY KEY, batch TEXT, user_id INTEGER, item_id INTEGER, before TEXT);
CREATE TABLE IF NOT EXISTS homework( -- текущая задача ученика, одна на человека
  user_id INTEGER PRIMARY KEY, sid TEXT NOT NULL, photos TEXT NOT NULL, task TEXT NOT NULL,
  solution TEXT NOT NULL, history TEXT NOT NULL, hints INTEGER NOT NULL, until INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS payments(charge_id TEXT PRIMARY KEY, user_id INTEGER, plan TEXT, stars INTEGER, at INTEGER);
CREATE TABLE IF NOT EXISTS budgets(  -- лимиты на месяц
  user_id INTEGER, category TEXT, currency TEXT, amount INTEGER NOT NULL, PRIMARY KEY(user_id, category, currency));
CREATE TABLE IF NOT EXISTS words(    -- личный словарь: как услышано -> как правильно
  id INTEGER PRIMARY KEY, user_id INTEGER, wrong TEXT, right_ TEXT, batch TEXT, UNIQUE(user_id, wrong));
CREATE TABLE IF NOT EXISTS drafts(   -- предложения, которые ждут кнопку «Сохранить»
  id TEXT PRIMARY KEY, user_id INTEGER, kind TEXT, data TEXT, until INTEGER);
CREATE TABLE IF NOT EXISTS tips(user_id INTEGER, key TEXT, at INTEGER, PRIMARY KEY(user_id, key));
""")

# Старая база не знает о столбце fix: добавляем его, записи не теряются
if "fix" not in [c["name"] for c in db.execute("PRAGMA table_info(ledger)")]:
    db.execute("ALTER TABLE ledger ADD COLUMN fix INTEGER NOT NULL DEFAULT 0")
if "tips" not in [c["name"] for c in db.execute("PRAGMA table_info(users)")]:
    db.execute("ALTER TABLE users ADD COLUMN tips INTEGER NOT NULL DEFAULT 0")  # советы: 0 выключены


# --- Пользователь ---

def user(uid: int, name: str | None = None) -> sqlite3.Row:
    row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        db.execute("INSERT INTO users(id,name,list_id,code,last_digest) VALUES(?,?,?,?,?)",
                   (uid, name, uid, secrets.token_urlsafe(9),
                    datetime.now(ZoneInfo("Asia/Dushanbe")).date().isoformat()))
    elif name and name != row["name"]:
        db.execute("UPDATE users SET name=? WHERE id=?", (name, uid))
    else:
        return row
    return db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()


def now(u) -> datetime:
    return datetime.now(ZoneInfo(u["tz"]))


def currency(u) -> str:
    return "сомони" if u["tz"] == "Asia/Dushanbe" else "рублей"


def plan(u) -> str:
    t = time.time()
    return "shop" if u["shop_until"] > t else "plus" if u["plus_until"] > t else "free"


def take_quota(u, day: str, limit: int) -> bool:
    if plan(u) != "free":
        return True
    db.execute("INSERT OR IGNORE INTO usage VALUES(?,?,0)", (u["id"], day))
    return db.execute("UPDATE usage SET n=n+1 WHERE user_id=? AND day=? AND n<?",
                      (u["id"], day, limit)).rowcount == 1


def return_quota(uid: int, day: str) -> None:
    db.execute("UPDATE usage SET n=n-1 WHERE user_id=? AND day=? AND n>0", (uid, day))


# --- ДЗ ---

def homework(uid: int):
    return db.execute("SELECT * FROM homework WHERE user_id=? AND until>?", (uid, int(time.time()))).fetchone()


def save_homework(uid: int, sid: str, photos: list, task: str, solution: str, history: list, hints: int) -> None:
    db.execute("INSERT OR REPLACE INTO homework VALUES(?,?,?,?,?,?,?,?)",
               (uid, sid, json.dumps(photos), task, solution, json.dumps(history[-16:], ensure_ascii=False),
                hints, int(time.time()) + 3 * 3600))


def end_homework(uid: int) -> None:
    db.execute("DELETE FROM homework WHERE user_id=?", (uid,))


# --- Записи: любое изменение проходит через add/change, поэтому его можно отменить ---

def get(u, item_id: int):
    """Запись, только если она принадлежит человеку или его общему списку покупок."""
    return db.execute("SELECT * FROM items WHERE id=? AND ((kind!='shopping' AND user_id=?)"
                      " OR (kind='shopping' AND list_id=?))", (item_id, u["id"], u["list_id"])).fetchone()


def add(u, batch: str, **f):
    f = {"user_id": u["id"], "created_at": int(time.time()), "text": "", **f}
    cur = db.execute(f"INSERT INTO items({','.join(f)}) VALUES({','.join('?' * len(f))})", tuple(f.values()))
    db.execute("INSERT INTO journal(batch,user_id,item_id) VALUES(?,?,?)", (batch, u["id"], cur.lastrowid))
    return db.execute("SELECT * FROM items WHERE id=?", (cur.lastrowid,)).fetchone()


def change(u, batch: str, row, **f):
    db.execute("INSERT INTO journal(batch,user_id,item_id,before) VALUES(?,?,?,?)",
               (batch, u["id"], row["id"], json.dumps(dict(row), ensure_ascii=False)))
    db.execute(f"UPDATE items SET {','.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), row["id"]))
    return db.execute("SELECT * FROM items WHERE id=?", (row["id"],)).fetchone()


def undo(u, batch: str) -> bool:
    """Отменяет сообщение целиком. Отказ, если его записи потом меняли ещё раз."""
    rows = db.execute("SELECT * FROM journal WHERE batch=? AND user_id=? ORDER BY id DESC",
                      (batch, u["id"])).fetchall()
    if not rows:
        return False
    if db.execute("SELECT 1 FROM journal a JOIN journal b ON a.item_id=b.item_id AND b.id>a.id"
                  " AND b.batch!=a.batch WHERE a.batch=?", (batch,)).fetchone():
        return False
    db.execute("BEGIN")
    try:
        for r in rows:
            if r["before"] is None:
                db.execute("DELETE FROM items WHERE id=?", (r["item_id"],))
                continue
            old = json.loads(r["before"])
            if old["remind_at"] and old["remind_at"] <= time.time() and not old["repeat"]:
                old["remind_at"] = None  # не присылать сразу давно прошедшее напоминание
            db.execute(f"UPDATE items SET {','.join(k + '=?' for k in old)} WHERE id=?",
                       (*old.values(), r["item_id"]))
        db.execute("DELETE FROM ledger WHERE batch=?", (batch,))
        db.execute("DELETE FROM words WHERE batch=?", (batch,))
        db.execute("DELETE FROM journal WHERE batch=?", (batch,))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return True


def add_ledger(u, batch: str, item_id: int, delta: int, fix: int = 0) -> None:
    db.execute("INSERT INTO ledger(batch,item_id,user_id,delta,at,fix) VALUES(?,?,?,?,?,?)",
               (batch, item_id, u["id"], delta, int(time.time()), fix))


def created_in(batch: str) -> list[int]:
    """Записи этого действия, которые можно исправить: новые или изменённые, но не возврат долга."""
    return [r["item_id"] for r in db.execute(
        "SELECT DISTINCT j.item_id FROM journal j JOIN items i ON i.id=j.item_id WHERE j.batch=? AND i.done=0"
        " AND (j.before IS NULL OR NOT EXISTS(SELECT 1 FROM ledger l WHERE l.batch=j.batch"
        " AND l.item_id=j.item_id AND l.fix=0)) ORDER BY j.item_id", (batch,))]


def history(u, limit: int = 10) -> list[tuple[str, str]]:
    """Последние действия: (номер действия, описание)."""
    out = []
    for b in db.execute("SELECT batch, MAX(id) m FROM journal WHERE user_id=? GROUP BY batch"
                        " ORDER BY m DESC LIMIT ?", (u["id"], limit)).fetchall():
        lines = []
        for j in db.execute("SELECT * FROM journal WHERE batch=? ORDER BY id", (b["batch"],)).fetchall():
            r = db.execute("SELECT * FROM items WHERE id=?", (j["item_id"],)).fetchone()
            if not r:
                continue
            name = describe(r, u["tz"])
            if j["before"] is None:
                lines.append(name)
                continue
            paid = db.execute("SELECT delta FROM ledger WHERE batch=? AND item_id=? AND fix=0",
                              (b["batch"], r["id"])).fetchone()
            if paid:
                lines.append(f"↩ {escape(r['person'])}: возврат {money(abs(paid['delta']), r['currency'])}")
            elif r["done"] and not json.loads(j["before"])["done"]:
                lines.append(("✅ Сделано: " if r["done"] == 1 else "🗑 Удалено: ") + escape(r["text"] or r["person"] or ""))
            else:
                lines.append("✏️ Изменено: " + name)
        if lines:
            line = unescape("; ".join(lines))  # режем до экранирования, чтобы не разрезать &lt;
            out.append((b["batch"], escape(line if len(line) <= 300 else line[:300] + "…")))
    return out


# --- Время и повторы ---

def _step(d: datetime, repeat: str, month_day: int | None) -> int:
    """Один шаг повтора. Для «31 числа» в коротком месяце берётся последний день."""
    if repeat == "monthly":
        y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
        return int(d.replace(year=y, month=m, day=min(month_day or d.day, calendar.monthrange(y, m)[1])).timestamp())
    d += timedelta(days=7 if repeat == "weekly" else 1)
    while repeat == "weekdays" and d.weekday() > 4:
        d += timedelta(days=1)
    return int(d.timestamp())


def next_event(ts: int, repeat: str, tz: str, month_day: int | None, after: float | None = None) -> int:
    """Первый повтор позже after (по умолчанию позже текущего момента)."""
    after = time.time() if after is None else after
    while ts <= after:
        ts = _step(datetime.fromtimestamp(ts, ZoneInfo(tz)), repeat, month_day)
    return ts


def first_remind(event: int, before_min: int) -> int:
    early = event - before_min * 60
    return early if early > time.time() else event


def after_fire(r, tz: str) -> None:
    """Что делать с записью, когда напоминание отправлено."""
    t = int(time.time())
    if r["kind"] == "debt":
        f = {"remind_at": t + DEBT_EVERY_DAYS * 86400}
    elif r["event_at"] and r["remind_at"] < r["event_at"] and r["event_at"] > t:
        f = {"remind_at": r["event_at"]}  # предупредили заранее, теперь само событие
    elif r["repeat"]:
        ev = next_event(r["event_at"], r["repeat"], tz, r["month_day"])
        f = {"event_at": ev, "remind_at": first_remind(ev, r["before_min"])}
    else:
        f = {"remind_at": None}  # остаётся в списке как просроченное, пока не отметят
    db.execute(f"UPDATE items SET {','.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), r["id"]))


# --- Текст записей ---

def money(c: int, cur: str | None) -> str:
    s = f"{c / 100:,.2f}".replace(",", " ")
    return f"{s.removesuffix('.00')} {escape(cur or 'сомони')}"


def fmt_time(ts: int, tz: str) -> str:
    d = datetime.fromtimestamp(ts, ZoneInfo(tz))
    days = (d.date() - datetime.now(ZoneInfo(tz)).date()).days
    day = {0: "сегодня", 1: "завтра", -1: "вчера"}.get(days, d.strftime("%d.%m"))
    return f"{day} в {d:%H:%M}"


def describe(r, tz: str) -> str:
    text = escape(r["text"])
    if r["kind"] == "debt":
        who, m = escape(r["person"]), money(r["left_"], r["currency"])
        line = f"{who} → вам {m}" if r["direction"] == "owes_me" else f"Вы → {who} {m}"
        if r["left_"] != r["amount"]:
            line += f" (было {money(r['amount'], r['currency'])})"
        return f"💰 {line}" + (f", {text}" if text else "")
    if r["kind"] == "expense":
        return f"💸 {money(r['amount'], r['currency'])}, {escape(r['category'] or 'прочее')}" + (f": {text}" if text else "")
    if r["kind"] == "reminder":
        late = "❗️" if r["event_at"] <= time.time() else "⏰"
        s = f"{late} {fmt_time(r['event_at'], tz)}: {text}"
        if r["repeat"]:
            s += f" 🔁 {REPEAT[r['repeat']]}"
        if r["before_min"]:
            s += f" (предупрежу за {r['before_min']} мин)"
        return s
    return ("🛒 " if r["kind"] == "shopping" else "📝 ") + text


# --- Выборки ---

def shopping(u):
    return db.execute("SELECT * FROM items WHERE kind='shopping' AND done=0 AND list_id=? ORDER BY id",
                      (u["list_id"],)).fetchall()


def tasks(u, until: int | None = None):
    if until:
        return db.execute("SELECT * FROM items WHERE user_id=? AND done=0 AND kind='reminder' AND event_at<?"
                          " ORDER BY event_at", (u["id"], until)).fetchall()
    return db.execute("SELECT * FROM items WHERE user_id=? AND done=0 AND kind IN ('reminder','note')"
                      " ORDER BY event_at IS NULL, event_at, id", (u["id"],)).fetchall()


def debts(u):
    return db.execute("SELECT * FROM items WHERE user_id=? AND done=0 AND kind='debt' ORDER BY id",
                      (u["id"],)).fetchall()


def day_end(u, days: int = 1) -> int:
    d = now(u).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=days)
    return int(d.timestamp())


def month_expenses(u, back: int = 0):
    n = now(u)
    m = n.year * 12 + n.month - 1 - back
    tz = ZoneInfo(u["tz"])
    a, b = (int(datetime(x // 12, x % 12 + 1, 1, tzinfo=tz).timestamp()) for x in (m, m + 1))
    return db.execute("SELECT currency, category, SUM(amount) s FROM items WHERE user_id=? AND kind='expense'"
                      " AND done=0 AND created_at>=? AND created_at<? GROUP BY currency, category"
                      " ORDER BY currency, s DESC", (u["id"], a, b)).fetchall()


def ai_context(u) -> list[dict]:
    """Открытые записи для ИИ: по ним он понимает «перенеси встречу» или «Фарход вернул»."""
    out = []
    for r in [*tasks(u)[:50], *shopping(u)[:50], *debts(u)[-100:]]:
        d = {"id": r["id"], "kind": r["kind"], "text": r["text"]}
        if r["event_at"] and r["kind"] == "reminder":
            d["when"] = datetime.fromtimestamp(r["event_at"], ZoneInfo(u["tz"])).strftime("%Y-%m-%dT%H:%M")
        if r["kind"] == "debt":
            d |= {"person": r["person"], "left": r["left_"] / 100, "currency": r["currency"],
                  "direction": r["direction"]}
        out.append(d)
    return out


# --- Выполнение действий ---

def pay(u, batch: str, rows: list, amount: int | None) -> tuple[list[str], int]:
    """Гасит долги от старых к новым. Возвращает строки ответа и лишний остаток."""
    out, rest = [], amount
    for r in sorted(rows, key=lambda x: x["id"]):
        if rest == 0:
            break
        part = r["left_"] if rest is None else min(rest, r["left_"])
        left = r["left_"] - part
        new = change(u, batch, r, left_=left, done=int(left == 0))
        add_ledger(u, batch, r["id"], -part)
        if rest is not None:
            rest -= part
        who = escape(r["person"])
        out.append(f"✅ {who}: долг {money(r['left_'], r['currency'])} закрыт" if not left
                   else f"💰 {who}: возврат {money(part, r['currency'])}, осталось {money(new['left_'], r['currency'])}")
    return out, rest or 0


def parse_when(u, s: str | None) -> int | None:
    try:
        return int(datetime.fromisoformat(s).replace(tzinfo=ZoneInfo(u["tz"])).timestamp()) if s else None
    except ValueError:
        return None


def execute(u, batch: str, actions: list) -> dict:
    """Выполняет действия ИИ. Всё, что он прислал, здесь проверяется заново."""
    res = {"lines": [], "queries": [], "ask": None, "shopping": [], "changed": False, "search": None, "plan": None}
    say = res["lines"].append
    db.execute("BEGIN")
    try:
        for a in actions[:40]:
            _one(u, batch, a, res, say)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    res["changed"] = bool(db.execute("SELECT 1 FROM journal WHERE batch=?", (batch,)).fetchone())
    return res


def _one(u, batch, a, res, say) -> None:
    tz, t, text = u["tz"], time.time(), a.text.strip()[:500]
    ts = parse_when(u, a.when)
    cents = round(a.amount * 100) if a.amount and 0 < a.amount < 1e12 else None
    cur = (a.currency or currency(u)).strip().lower()[:20]
    person = (a.person or "").strip()[:60]
    rows = [r for i in dict.fromkeys(a.target_ids or []) if (r := get(u, i)) and not r["done"]]

    if a.op == "add_reminder":
        if ts and ts <= t and a.repeat:
            ts = next_event(ts, a.repeat, tz, None)
        if not ts or ts <= t:
            r = add(u, batch, kind="note", text=text)
            say(describe(r, tz) + (" (время уже прошло, напоминания не будет)" if ts else " (без времени)"))
            return
        before = max(0, min(a.before_minutes or 0, 10080))
        r = add(u, batch, kind="reminder", text=text, event_at=ts, before_min=before, repeat=a.repeat,
                month_day=datetime.fromtimestamp(ts, ZoneInfo(tz)).day, remind_at=first_remind(ts, before))
        say(describe(r, tz))
    elif a.op == "add_shopping" and text:
        r = add(u, batch, kind="shopping", text=text, list_id=u["list_id"])
        res["shopping"].append(text)
        say(describe(r, tz))
    elif a.op == "add_note" and text:
        say(describe(add(u, batch, kind="note", text=text), tz))
    elif a.op == "add_expense" and cents:
        category = a.category or "прочее"
        say(describe(add(u, batch, kind="expense", text=text, amount=cents, currency=cur, category=category), tz))
        for line in budget_warnings(u, category, cur, cents):
            say(line)
    elif a.op == "set_budget":
        name = a.category or ALL
        if cents:
            db.execute("INSERT OR REPLACE INTO budgets VALUES(?,?,?,?)", (u["id"], name, cur, cents))
            say(f"🎯 Лимит на месяц, {name}: {money(cents, cur)}. Уже потрачено {money(spent(u, name, cur), cur)}")
        elif a.amount == 0:
            db.execute("DELETE FROM budgets WHERE user_id=? AND category=?", (u["id"], name))
            say(f"🎯 Лимит «{name}» убран")
        else:
            res["ask"] = res["ask"] or "Какой лимит на месяц поставить?"
    elif a.op in ("search", "plan") and text:
        res[a.op] = text  # для этого нужен ещё один запрос к ИИ, его сделает bot.py
    elif a.op == "add_debt":
        if not (person and cents and a.direction):
            res["ask"] = res["ask"] or "Не понял долг. Кто кому должен и сколько?"
            return
        if not ts or ts <= t:
            ts = int((now(u).replace(hour=10, minute=0, second=0, microsecond=0)
                      + timedelta(days=DEBT_EVERY_DAYS)).timestamp())
        r = add(u, batch, kind="debt", text=text, person=person, amount=cents, left_=cents,
                currency=cur, direction=a.direction, remind_at=ts)
        add_ledger(u, batch, r["id"], cents)
        total = sum(d["left_"] for d in debts(u) if d["person"].casefold() == person.casefold()
                    and d["currency"] == cur and d["direction"] == a.direction)
        say(describe(r, tz) + (f"\n     всего: <b>{money(total, cur)}</b>" if total != cents else "")
            + f"\n     напомню {fmt_time(ts, tz)}")
    elif a.op in ("complete", "delete"):
        for r in rows:
            if r["kind"] == "debt" and a.op == "complete":
                for line in pay(u, batch, [r], None)[0]:
                    say(line)
                continue
            if r["kind"] == "reminder" and r["repeat"] and a.op == "complete":
                # «сделал» относится к одному разу, сам повтор продолжается
                ev = r["event_at"]
                if ev < day_end(u):
                    ev = next_event(ev, r["repeat"], tz, r["month_day"], max(ev, t))
                    change(u, batch, r, event_at=ev, remind_at=first_remind(ev, r["before_min"]))
                say(f"✅ {escape(r['text'])}. Следующий раз {fmt_time(ev, tz)}")
                continue
            change(u, batch, r, done=1 if a.op == "complete" else 2)
            say(("✅ " if a.op == "complete" else "🗑 ") + escape(r["text"] or r["person"] or "запись"))
        if not rows:
            say("🤷 Не нашёл такую запись")
    elif a.op == "reschedule":
        rows = [r for r in rows if r["kind"] in ("reminder", "note", "debt")]
        if not rows:
            say("🤷 Не нашёл, что перенести")
        elif not ts or ts <= t:
            res["ask"] = res["ask"] or "На какое время перенести?"
        else:
            for r in rows:
                if r["kind"] == "debt":
                    r = change(u, batch, r, remind_at=ts)
                    say(describe(r, tz) + f"\n     напомню {fmt_time(ts, tz)}")
                else:
                    r = change(u, batch, r, kind="reminder", event_at=ts, remind_at=first_remind(ts, r["before_min"]),
                               month_day=datetime.fromtimestamp(ts, ZoneInfo(tz)).day)
                    say("🔄 " + describe(r, tz))
    elif a.op == "pay_debt":
        rows = [r for r in rows if r["kind"] == "debt"]
        groups = {(r["person"].casefold(), r["direction"], r["currency"]) for r in rows}
        if a.amount is not None and not cents:
            res["ask"] = res["ask"] or "Какую сумму вернули?"
        elif not rows:
            say("🤷 Не нашёл такой долг")
        elif cents and len(groups) > 1:
            res["ask"] = res["ask"] or "Какой именно долг вернули? Назовите имя и валюту."
        else:
            lines, extra = pay(u, batch, rows, cents)
            for line in lines:
                say(line)
            if extra:
                say(f"ℹ️ Лишние {money(extra, rows[0]['currency'])} никуда не записал")
    elif a.op == "query" and a.query:
        res["queries"].append((a.query, person))
    elif a.op == "ask" and text:
        res["ask"] = text


# --- 2.2. Бюджет ---

ALL = "всего"


def spent(u, category: str, cur: str, back: int = 0) -> int:
    return sum(r["s"] for r in month_expenses(u, back) if r["currency"] == cur and category in (ALL, r["category"]))


def budgets(u):
    return db.execute("SELECT * FROM budgets WHERE user_id=? ORDER BY category=?, amount DESC", (u["id"], ALL)).fetchall()


def budget_warnings(u, category: str, cur: str, added: int) -> list[str]:
    """Предупреждает, когда новая трата перешла 80% лимита или лимит превышен."""
    out = []
    for b in budgets(u):
        if b["currency"] != cur or b["category"] not in (category, ALL):
            continue
        now_, limit = spent(u, b["category"], cur), b["amount"]
        if now_ > limit:
            out.append(f"🔴 Лимит «{b['category']}» превышен на {money(now_ - limit, cur)}")
        elif now_ * 100 >= limit * 80 > (now_ - added) * 100:
            out.append(f"🟡 Лимит «{b['category']}»: потрачено {now_ * 100 // limit}%, осталось {money(limit - now_, cur)}")
    return out


# --- 3.3, 3.5, 3.6. Черновики: сначала показать, потом сохранить ---

def preview(u, action) -> str:
    """Как запись будет выглядеть. Выполняем и сразу отменяем, в базе ничего не остаётся."""
    res = {"lines": [], "queries": [], "ask": None, "shopping": [], "search": None, "plan": None}
    db.execute("BEGIN")
    try:
        _one(u, "preview", action, res, res["lines"].append)
    finally:
        db.execute("ROLLBACK")
    return "\n".join(res["lines"])


def save_draft(u, kind: str, data: dict) -> str:
    db.execute("DELETE FROM drafts WHERE until<?", (int(time.time()),))
    did = secrets.token_hex(6)
    db.execute("INSERT INTO drafts VALUES(?,?,?,?,?)",
               (did, u["id"], kind, json.dumps(data, ensure_ascii=False), int(time.time()) + 86400))
    return did


def draft(u, did: str, kind: str) -> dict | None:
    r = db.execute("SELECT data FROM drafts WHERE id=? AND user_id=? AND kind=? AND until>?",
                   (did, u["id"], kind, int(time.time()))).fetchone()
    return json.loads(r["data"]) if r else None


def update_draft(did: str, data: dict) -> None:
    db.execute("UPDATE drafts SET data=? WHERE id=?", (json.dumps(data, ensure_ascii=False), did))


def take_draft(u, did: str, kind: str) -> dict | None:
    """Забирает черновик. Второе нажатие уже ничего не получит, поэтому расход не запишется дважды."""
    data = draft(u, did, kind)
    return data if data and db.execute("DELETE FROM drafts WHERE id=?", (did,)).rowcount else None


def check_receipt(r) -> dict | None:
    """Складывает товары кодом и сравнивает с итогом чека. Суммы в дирамах."""
    total = round(r.total * 100)
    if not r.is_receipt or not 0 < total < 10 ** 11:
        return None
    items = [(p.name.strip()[:60], round(p.amount * 100)) for p in r.items[:60]]
    return {"shop": r.shop.strip()[:60], "date": r.date, "items": items, "total": total,
            "sum": sum(a for _, a in items) - round(abs(r.discount) * 100), "category": r.category,
            "currency": (r.currency or "").strip().lower()[:20]}


def save_receipt(u, batch: str, d: dict) -> list[str]:
    cur = d["currency"] or currency(u)
    f = {}
    try:  # расход попадает в день покупки, если дата похожа на правду
        day = datetime.fromisoformat(d["date"]).replace(hour=12, tzinfo=ZoneInfo(u["tz"]))
        if timedelta(0) < now(u) - day < timedelta(days=366):
            f["created_at"] = int(day.timestamp())
    except (TypeError, ValueError):
        pass
    text = (d["shop"] or "чек") + (": " + ", ".join(n for n, _ in d["items"][:8]) if d["items"] else "")
    r = add(u, batch, kind="expense", text=text[:300], amount=d["total"], currency=cur, category=d["category"], **f)
    return [describe(r, u["tz"]), *budget_warnings(u, d["category"], cur, d["total"])]


# --- 3.4. Недельный обзор: все числа считает код ---

def week_facts(u) -> str:
    t = int(time.time())

    def by_cat(a, b):
        return db.execute("SELECT currency, category, SUM(amount) s FROM items WHERE user_id=? AND kind='expense'"
                          " AND done=0 AND created_at>? AND created_at<=? GROUP BY currency, category ORDER BY s DESC",
                          (u["id"], a, b)).fetchall()
    week, day = 7 * 86400, 86400
    cur, prev = by_cat(t - week, t), by_cat(t - 2 * week, t - week)
    out = []
    for c in dict.fromkeys(r["currency"] for r in [*cur, *prev]):
        a, b = sum(r["s"] for r in cur if r["currency"] == c), sum(r["s"] for r in prev if r["currency"] == c)
        diff = f"на {money(abs(a - b), c)} {'больше' if a > b else 'меньше'}" if a != b else "столько же"
        out.append(f"💸 Потрачено за 7 дней: {money(a, c)}" + (f", {diff}, чем за прошлые 7" if b else ""))
        old = {r["category"]: r["s"] for r in prev if r["currency"] == c}
        for r in [r for r in cur if r["currency"] == c][:4]:
            d = r["s"] - old.get(r["category"], 0)
            out.append(f"   {r['category']}: {money(r['s'], c)}" + (f" ({'+' if d > 0 else '−'}{money(abs(d), c)})" if b and d else ""))
    open_ = tasks(u)
    if open_:
        oldest = min(open_, key=lambda r: r["created_at"])
        out.append(f"📋 Открытых дел: {len(open_)}, самое старое ждёт дней: {(t - oldest['created_at']) // day} "
                   f"({escape(oldest['text'][:60])})")
    for d, title in (("owes_me", "Тебе должны"), ("i_owe", "Ты должен")):
        for c in dict.fromkeys(r["currency"] for r in debts(u) if r["direction"] == d):
            s_ = sum(r["left_"] for r in debts(u) if r["direction"] == d and r["currency"] == c)
            out.append(f"💰 {title}: {money(s_, c)}")
    for b in budgets(u):
        out.append(f"🎯 Лимит {b['category']}: {spent(u, b['category'], b['currency']) * 100 // b['amount']}% за месяц")
    return "\n".join(out)


# --- 3.8. Поиск ---

def archive(u, limit: int = 300):
    """Последние записи человека, и открытые, и сделанные."""
    return db.execute("SELECT * FROM items WHERE done!=2 AND ((kind!='shopping' AND user_id=?) OR"
                      " (kind='shopping' AND list_id=?)) ORDER BY id DESC LIMIT ?", (u["id"], u["list_id"], limit)).fetchall()


def find_words(u, query: str):
    """Поиск по словам, без ИИ. Регистр не важен."""
    words = query.casefold().split()
    return [r for r in archive(u, 3000) if all(
        w in " ".join(filter(None, (r["text"], r["person"], r["category"]))).casefold() for w in words)]


def for_search(rows) -> list[dict]:
    return [{k: v for k, v in (("id", r["id"]), ("вид", r["kind"]), ("текст", r["text"]), ("кто", r["person"]),
                               ("категория", r["category"])) if v} for r in rows]


# --- 3.9. Словарь ---

def learn(u, batch: str | None, wrong: str, right: str) -> None:
    wrong, right = " ".join(wrong.split()), " ".join(right.split())
    if wrong and right and wrong.casefold() != right.casefold() and max(len(wrong), len(right)) <= 40:
        db.execute("INSERT OR REPLACE INTO words(user_id,wrong,right_,batch) VALUES(?,?,?,?)",
                   (u["id"], wrong.casefold(), right, batch))


def words(u):
    return db.execute("SELECT * FROM words WHERE user_id=? ORDER BY id DESC LIMIT 50", (u["id"],)).fetchall()


# --- 3.12. Советы ---

def tip(u) -> tuple[str, str, int] | None:
    """Один совет: (вид, текст, номер записи). Одно и то же не чаще раза в две недели."""
    t, day = int(time.time()), 86400
    found = []
    for r in debts(u):
        age = (t - r["created_at"]) // day
        if r["direction"] == "owes_me" and age >= 14:
            found.append(("debt", f"💡 {escape(r['person'])} должен тебе {money(r['left_'], r['currency'])}, "
                          f"прошло дней: {age}. Подготовить сообщение?", r["id"]))
    zone, today = ZoneInfo(u["tz"]), now(u).date()
    have = {r["text"].casefold() for r in shopping(u)}
    days: dict[str, dict] = {}
    for r in db.execute("SELECT * FROM items WHERE kind='shopping' AND done=1 AND user_id=? AND created_at>?",
                        (u["id"], t - 23 * day)).fetchall():
        ago = (today - datetime.fromtimestamp(r["created_at"], zone).date()).days
        days.setdefault(r["text"].casefold(), {})[ago] = r
    for name, d in days.items():
        if {7, 14, 21} <= d.keys() and name not in have:
            found.append(("buy", f"💡 Три недели подряд ты покупаешь в этот день: {escape(d[7]['text'])}. "
                          "Добавить в список?", d[7]["id"]))
    for r in tasks(u):
        if r["event_at"] and t - r["event_at"] > 3 * day:
            found.append(("task", f"💡 Дело просрочено: {escape(r['text'])}. Сделано или больше не нужно?", r["id"]))
    for kind, text, item_id in found:
        key = f"{kind}:{item_id if kind != 'buy' else text}"
        if not db.execute("SELECT 1 FROM tips WHERE user_id=? AND key=? AND at>?", (u["id"], key, t - 14 * day)).fetchone():
            db.execute("INSERT OR REPLACE INTO tips VALUES(?,?,?)", (u["id"], key, t))
            return kind, text, item_id
    return None