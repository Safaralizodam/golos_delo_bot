"""Проверка функции 1. Запуск: python test_fix.py  (Telegram, интернет и bot.db не нужны)"""
import os
os.environ["DB_PATH"] = ":memory:"  # пробная база в памяти, ваша bot.db не меняется
from datetime import datetime

import ai
import fix
import store as s

u = s.user(1, "Тест")


def do(batch, **action):
    s.execute(u, batch, [ai.Action(**action)])
    return s.db.execute("SELECT * FROM items ORDER BY id DESC").fetchone()


def check(name, ok):
    print("OK    " if ok else "ОШИБКА", name)
    assert ok, name


# 1. Понимание суммы и даты
check("«1 500,5 сомони» = 1500,50", fix.parse_amount("1 500,5 сомони") == 150050)
check("«много» это не сумма", fix.parse_amount("много") is None)
now = datetime(2026, 12, 30, 12, 0)
check("«завтра 15:00»", fix.parse_when("завтра 15:00", now, now) == datetime(2026, 12, 31, 15, 0))
check("«15.01» это уже 2027 год", fix.parse_when("15.01", now, now) == datetime(2027, 1, 15, 12, 0))
check("«31.02» не бывает", fix.parse_when("31.02", now, now) is None)

# 2. Исправление суммы долга: 300 -> 200, потом отмена
r = do("a1", op="add_debt", person="Фарход", amount=300, direction="owes_me")
batch, text = fix.apply(u, r, "amount", "200")
r = s.get(u, r["id"])
check("300 исправлено на 200", r["amount"] == 20000 and r["left_"] == 20000)
check("пока есть исправление, само действие не отменить", s.undo(u, "a1") is False)
check("отмена исправления", s.undo(u, batch) and s.get(u, r["id"])["amount"] == 30000)

# 3. Долг, который уже частично вернули
s.execute(u, "a2", [ai.Action(op="pay_debt", target_ids=[r["id"]], amount=100)])
check("нельзя сделать долг меньше возвращённого", fix.apply(u, s.get(u, r["id"]), "amount", "50")[0] is None)
fix.apply(u, s.get(u, r["id"]), "amount", "250")
check("250 минус 100 = осталось 150", s.get(u, r["id"])["left_"] == 15000)

# 4. Имя, категория, чужая запись
fix.apply(u, s.get(u, r["id"]), "person", "Фаррух")
check("имя исправлено", s.get(u, r["id"])["person"] == "Фаррух")
e = do("a3", op="add_expense", amount=40, category="еда", text="такси")
fix.apply(u, e, "category", "транспорт")
check("категория исправлена", s.get(u, e["id"])["category"] == "транспорт")
check("чужую запись не видно", s.get(s.user(2, "Другой"), e["id"]) is None)

# 5. История
for i in range(12):
    do(f"b{i}", op="add_note", text=f"заметка {i}")
check("в истории последние 10", len(s.history(u)) == 10 and "заметка 11" in s.history(u)[0][1])
print("\nВСЁ РАБОТАЕТ")