"""Голос -> текст. Claude не слушает аудио, поэтому речь по умолчанию распознаёт Whisper на этом компьютере."""
import asyncio
import io
import os

import aiohttp
from dotenv import load_dotenv

load_dotenv()
ELEVEN_URL = os.getenv("ELEVENLABS_URL", "https://api.elevenlabs.io/v1/speech-to-text")
PROMPT = ("Дословно запиши речь. Язык: таджикский, русский или их смесь. Не переводи и не исправляй. "
          "Таджикский пиши кириллицей с буквами ғ ӣ қ ӯ ҳ ҷ. Верни только текст. Если речи нет, верни слово ПУСТО.")
_gemini = None
_whisper = None
_one_at_a_time = asyncio.Semaphore(1)  # Whisper занимает весь процессор


def _run_whisper(audio: bytes) -> str:
    global _whisper
    if _whisper is None:
        from faster_whisper import WhisperModel
        _whisper = WhisperModel(os.getenv("WHISPER_MODEL") or "small", device="auto", compute_type="int8")
    parts, _ = _whisper.transcribe(io.BytesIO(audio), language=os.getenv("WHISPER_LANGUAGE") or None, vad_filter=True)
    return " ".join(p.text.strip() for p in parts).strip()


async def whisper(audio: bytes, mime: str) -> str:
    async with _one_at_a_time:
        return await asyncio.to_thread(_run_whisper, audio)


async def gemini(audio: bytes, mime: str) -> str:
    global _gemini
    from google import genai
    from google.genai import types
    if _gemini is None:
        _gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options=types.HttpOptions(timeout=60_000))
    r = await _gemini.aio.models.generate_content(
        model=os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
        contents=[types.Part.from_bytes(data=audio, mime_type=mime), PROMPT])
    text = (r.text or "").strip()
    return "" if text.strip(".!").upper() == "ПУСТО" else text


async def elevenlabs(audio: bytes, mime: str) -> str:
    form = aiohttp.FormData()
    form.add_field("model_id", os.getenv("ELEVENLABS_MODEL", "scribe_v3"))
    form.add_field("language_code", "tg")
    form.add_field("secondary_language_codes", "ru")
    form.add_field("tag_audio_events", "false")
    form.add_field("file", audio, filename="voice.ogg", content_type=mime)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300), trust_env=True) as http:
        async with http.post(ELEVEN_URL, data=form, headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"]}) as r:
            if r.status != 200:
                raise RuntimeError(f"ElevenLabs {r.status}: {(await r.text())[:300]}")
            return ((await r.json()).get("text") or "").strip()


ENGINES = {"whisper": (whisper, None), "gemini": (gemini, "GEMINI_API_KEY"), "elevenlabs": (elevenlabs, "ELEVENLABS_API_KEY")}
ENGINE = os.getenv("SPEECH") or "whisper"
if ENGINE not in ENGINES:
    raise SystemExit("SPEECH в .env должен быть whisper, gemini или elevenlabs")


async def transcribe(audio: bytes, mime: str = "audio/ogg", engine: str = ENGINE) -> str:
    return await ENGINES[engine][0](audio, mime)


async def say(text: str) -> bytes:
    """Текст -> голос (mp3). Нужен ключ ElevenLabs с правом Text to Speech."""
    voice = os.getenv("ELEVENLABS_VOICE") or "JBFqnCBsd6RMkjVDRZzb"
    url = os.getenv("ELEVENLABS_TTS_URL", "https://api.elevenlabs.io/v1/text-to-speech")
    body = {"text": text, "model_id": os.getenv("ELEVENLABS_TTS_MODEL") or "eleven_v4"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90), trust_env=True) as http:
        async with http.post(f"{url}/{voice}", json=body,
                             headers={"xi-api-key": os.environ["ELEVENLABS_API_KEY"]}) as r:
            if r.status != 200:
                raise RuntimeError(f"ElevenLabs TTS {r.status}: {(await r.text())[:300]}")
            return await r.read()