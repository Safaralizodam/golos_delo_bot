"""Проверка точности распознавания.

В папку samples положите пары: 01.ogg (голосовое) и 01.txt (что сказано на самом деле).
Запуск: python check_tajik.py
Проверяет Whisper и те сервисы, чьи ключи есть в .env.
"""
import asyncio
import os
import re
from datetime import datetime
from pathlib import Path

import ai
import speech

SIMPLE = str.maketrans("ғӣқӯҳҷё", "гикухче")


def words(s: str, simple: bool = False) -> list[str]:
    s = s.lower()
    return re.findall(r"\w+", s.translate(SIMPLE) if simple else s)


def errors(ref: list[str], hyp: list[str]) -> int:
    row = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        prev, row[0] = row[0], i
        for j, h in enumerate(hyp, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (r != h))
    return row[-1]


async def main():
    engines = [n for n, (_, key) in speech.ENGINES.items() if not key or os.getenv(key)]
    stat = {n: [0, 0, 0] for n in engines}
    for audio in sorted(Path("samples").glob("*.ogg")):
        ref_file = audio.with_suffix(".txt")
        if not ref_file.exists():
            print(f"{audio.name}: нет файла {ref_file.name}, пропускаю")
            continue
        ref = ref_file.read_text(encoding="utf-8-sig")
        print(f"\n=== {audio.name}\nсказано: {ref.strip()}")
        for n in engines:
            try:
                heard = await speech.transcribe(audio.read_bytes(), engine=n)
                got = await ai.parse(datetime.now(), text=heard)
            except Exception as e:
                print(f"{n}: ошибка, запись не учтена: {e}")
                continue
            e1, e2 = errors(words(ref), words(heard)), errors(words(ref, True), words(heard, True))
            for i, v in enumerate((len(words(ref)), e1, e2)):
                stat[n][i] += v
            print(f"{n}: ошибок {e1} из {len(words(ref))}: {heard}")
            for a in got.actions:
                print("   ->", a.model_dump(exclude_defaults=True))
    for n, (total, strict, soft) in stat.items():
        if total:
            print(f"\n{n}: ошибок в словах {strict / total:.1%}; без учёта ғ/г, қ/к, ҳ/х и т. п. {soft / total:.1%}")
    if not any(v[0] for v in stat.values()):
        print("Нет результатов. Проверьте ключи в .env и пары .ogg + .txt в папке samples.")


if __name__ == "__main__":
    asyncio.run(main())
