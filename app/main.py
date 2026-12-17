import json
import io
import os
import sqlite3
import threading
import uuid
import wave
from xml.sax.saxutils import escape
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import httpx
from fastapi import Depends, FastAPI, File, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
AUDIO_DIR = DATA_DIR / "audio"
AUDIO_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "practice.db"
BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
CHAT_BASE_URL = os.getenv("CHAT_BASE_URL", "https://api.deepseek.com").rstrip("/")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8090").rstrip("/")
API_KEY = os.getenv("OPENAI_API_KEY", "")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
CHAT_PROVIDER = os.getenv("CHAT_PROVIDER", "deepseek").lower()
STT_PROVIDER = os.getenv("STT_PROVIDER", "openai").lower()
APP_API_KEY = os.getenv("APP_API_KEY", "")
CHAT_MODEL = os.getenv("CHAT_MODEL", "") or ("deepseek-flash" if CHAT_PROVIDER == "deepseek" else "gpt-5.4-mini")
STT_MODEL = os.getenv("STT_MODEL", "gpt-transcribe")
AZURE_SPEECH_KEY = os.getenv("AZURE_SPEECH_KEY", "")
AZURE_SPEECH_REGION = os.getenv("AZURE_SPEECH_REGION", "")
LANGUAGES = {"en": "English", "de": "German", "fr": "French", "es": "Spanish"}
VOICES = {"en": ("en-US", "en-US-JennyNeural"), "de": ("de-DE", "de-DE-KatjaNeural"),
          "fr": ("fr-FR", "fr-FR-DeniseNeural"), "es": ("es-ES", "es-ES-ElviraNeural")}
LEVELS = {"beginner", "elementary", "intermediate"}
lock = threading.Lock()
app = FastAPI(title="Language Practice Robot", version="0.1.0")


def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


with db() as con:
    con.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, language TEXT NOT NULL, level TEXT NOT NULL, topic TEXT NOT NULL, created_at TEXT NOT NULL)")
    con.execute("CREATE TABLE IF NOT EXISTS turns (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, learner TEXT NOT NULL, reply TEXT NOT NULL, feedback TEXT NOT NULL, created_at TEXT NOT NULL)")


def auth(x_api_key: str | None = Header(default=None)):
    if not APP_API_KEY or x_api_key != APP_API_KEY:
        raise HTTPException(401, "Set APP_API_KEY and send it as X-API-Key")


class SessionRequest(BaseModel):
    language: Literal["en", "de", "fr", "es"]
    level: Literal["beginner", "elementary", "intermediate"] = "beginner"
    topic: str = Field(default="daily life", min_length=1, max_length=100)


class TurnRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


def get_session(session_id: str):
    with db() as con:
        row = con.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Session not found")
    return dict(row)


def history(session_id: str):
    with db() as con:
        rows = con.execute("SELECT learner, reply FROM turns WHERE session_id=? ORDER BY id DESC LIMIT 8", (session_id,)).fetchall()
    result = []
    for row in reversed(rows):
        if row["learner"]:
            result.append({"role": "user", "content": row["learner"]})
        result.append({"role": "assistant", "content": row["reply"]})
    return result


def client():
    if not API_KEY or API_KEY == "replace-me":
        raise HTTPException(503, "OPENAI_API_KEY is not configured")
    return httpx.Client(timeout=60, headers={"Authorization": f"Bearer {API_KEY}"})


def api_post(path: str, *, payload=None, files=None, data=None):
    try:
        with client() as c:
            response = c.post(f"{BASE_URL}/{path}", json=payload, files=files, data=data)
            response.raise_for_status()
            return response
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"AI service returned HTTP {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        raise HTTPException(502, f"AI service unavailable: {type(exc).__name__}") from exc


def chat_post(payload):
    if CHAT_PROVIDER not in {"deepseek", "openai"}:
        raise HTTPException(503, "CHAT_PROVIDER must be deepseek or openai")
    key = DEEPSEEK_API_KEY if CHAT_PROVIDER == "deepseek" else API_KEY
    url = CHAT_BASE_URL if CHAT_PROVIDER == "deepseek" else BASE_URL
    if not key or key == "replace-me":
        raise HTTPException(503, f"{CHAT_PROVIDER} chat API key is not configured")
    try:
        with httpx.Client(timeout=60, headers={"Authorization": f"Bearer {key}"}) as c:
            response = c.post(f"{url}/chat/completions", json=payload)
            response.raise_for_status()
            return response
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"Chat service returned HTTP {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        raise HTTPException(502, f"Chat service unavailable: {type(exc).__name__}") from exc


def coach(session, learner_text):
    language = LANGUAGES[session["language"]]
    prompt = (
        f"You are a patient {language} conversation tutor. Learner level: {session['level']}. "
        f"Scenario: {session['topic']}. Keep the conversation practical and supportive. "
        "Use short, natural sentences at the learner's level. Ask exactly one follow-up question per reply. "
        "For a beginner, offer a short example answer or two choices when useful. "
        "Correct at most one important grammar or vocabulary mistake. Never claim to assess pronunciation from a transcript. "
        "Return ONLY a JSON object with keys reply and feedback. reply is spoken entirely in the target language, "
        "at most 45 words. feedback is a brief explanation in Chinese, or an empty string if no correction is needed."
    )
    messages = [{"role": "system", "content": prompt}, *history(session["id"]), {"role": "user", "content": learner_text}]
    payload = {"model": CHAT_MODEL, "messages": messages,
               "response_format": {"type": "json_object"}}
    if CHAT_PROVIDER == "deepseek":
        payload["max_tokens"] = 300
        payload["thinking"] = {"type": "disabled"}
    else:
        payload["max_completion_tokens"] = 300
    response = chat_post(payload)
    try:
        result = json.loads(response.json()["choices"][0]["message"]["content"])
        reply = str(result["reply"]).strip()
        feedback = str(result.get("feedback", "")).strip()
        if not reply:
            raise ValueError("Empty reply")
        return reply, feedback
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise HTTPException(502, "AI service returned an invalid coach response") from exc


def synthesize(text, language, level):
    if not AZURE_SPEECH_KEY or not AZURE_SPEECH_REGION:
        raise HTTPException(503, "AZURE_SPEECH_KEY and AZURE_SPEECH_REGION are required")
    locale, voice = VOICES[language]
    rate = "-15%" if level == "beginner" else "0%"
    ssml = f'<speak version="1.0" xml:lang="{locale}"><voice name="{voice}"><prosody rate="{rate}">{escape(text)}</prosody></voice></speak>'
    try:
        with httpx.Client(timeout=60) as c:
            response = c.post(
                f"https://{AZURE_SPEECH_REGION}.tts.speech.microsoft.com/cognitiveservices/v1",
                headers={"Ocp-Apim-Subscription-Key": AZURE_SPEECH_KEY,
                         "Content-Type": "application/ssml+xml",
                         "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3",
                         "User-Agent": "LanguagePracticeRobot"},
                content=ssml.encode("utf-8"),
            )
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"Speech service returned HTTP {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        raise HTTPException(502, f"Speech service unavailable: {type(exc).__name__}") from exc
    audio_id = uuid.uuid4().hex
    (AUDIO_DIR / f"{audio_id}.mp3").write_bytes(response.content)
    return f"{PUBLIC_BASE_URL}/audio/{audio_id}.mp3"


def process_turn(session_id, learner_text):
    session = get_session(session_id)
    reply, feedback = coach(session, learner_text)
    audio_url = synthesize(reply, session["language"], session["level"])
    with lock, db() as con:
        con.execute("INSERT INTO turns (session_id, learner, reply, feedback, created_at) VALUES (?, ?, ?, ?, ?)",
                    (session_id, learner_text, reply, feedback, datetime.now(timezone.utc).isoformat()))
    return {"transcript": learner_text, "reply": reply, "feedback": feedback, "audio_url": audio_url}


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/sessions", dependencies=[Depends(auth)])
def create_session(request: SessionRequest):
    session_id = uuid.uuid4().hex
    with lock, db() as con:
        con.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
                    (session_id, request.language, request.level, request.topic, datetime.now(timezone.utc).isoformat()))
    return {"session_id": session_id, "language": request.language, "level": request.level, "topic": request.topic}


@app.get("/sessions/{session_id}", dependencies=[Depends(auth)])
def read_session(session_id: str):
    session = get_session(session_id)
    with db() as con:
        turns = [dict(row) for row in con.execute("SELECT learner, reply, feedback, created_at FROM turns WHERE session_id=? ORDER BY id", (session_id,))]
    return {**session, "turns": turns}


@app.post("/sessions/{session_id}/text", dependencies=[Depends(auth)])
def text_turn(session_id: str, request: TurnRequest):
    learner_text = request.text.strip()
    if not learner_text:
        raise HTTPException(422, "Text cannot be blank")
    return process_turn(session_id, learner_text)


@app.post("/sessions/{session_id}/start", dependencies=[Depends(auth)])
def start_session(session_id: str):
    session = get_session(session_id)
    with db() as con:
        count = con.execute("SELECT COUNT(*) FROM turns WHERE session_id=?", (session_id,)).fetchone()[0]
    if count:
        raise HTTPException(409, "Session already started")
    reply, feedback = coach(session, "Start the scenario. Greet me and ask your first simple question.")
    audio_url = synthesize(reply, session["language"], session["level"])
    with lock, db() as con:
        con.execute("INSERT INTO turns (session_id, learner, reply, feedback, created_at) VALUES (?, ?, ?, ?, ?)",
                    (session_id, "", reply, feedback, datetime.now(timezone.utc).isoformat()))
    return {"reply": reply, "feedback": feedback, "audio_url": audio_url}


@app.post("/sessions/{session_id}/audio", dependencies=[Depends(auth)])
async def audio_turn(session_id: str, file: UploadFile = File(...)):
    session = get_session(session_id)
    content = await file.read(10 * 1024 * 1024 + 1)
    if not content or len(content) > 10 * 1024 * 1024:
        raise HTTPException(413, "Audio must be between 1 byte and 10 MB")
    name = Path(file.filename or "speech.webm").name
    if Path(name).suffix.lower() not in {".webm", ".wav", ".mp3", ".m4a", ".mp4", ".ogg"}:
        raise HTTPException(415, "Unsupported audio format")
    if STT_PROVIDER == "openai":
        response = await run_in_threadpool(
            api_post, "audio/transcriptions",
            files={"file": (name, content, file.content_type or "application/octet-stream")},
            data={"model": STT_MODEL, "languages": session["language"]},
        )
    elif STT_PROVIDER == "deepseek":
        if not DEEPSEEK_API_KEY or DEEPSEEK_API_KEY == "replace-me":
            raise HTTPException(503, "DEEPSEEK_API_KEY is not configured")
        if len(content) > 8 * 1024 * 1024 or Path(name).suffix.lower() not in {".wav", ".ogg"}:
            raise HTTPException(415, "DeepSeek STT requires WAV PCM16 or Ogg Opus, at most 8 MiB")
        if name.lower().endswith(".wav"):
            try:
                with wave.open(io.BytesIO(content)) as wav:
                    if wav.getsampwidth() != 2 or wav.getcomptype() != "NONE" or wav.getframerate() not in {8000, 16000, 22050, 24000, 32000, 44100, 48000} or wav.getnframes() / wav.getframerate() > 120:
                        raise HTTPException(415, "DeepSeek STT requires PCM16 WAV of at most 120 seconds")
            except (wave.Error, EOFError) as exc:
                raise HTTPException(415, "Invalid WAV file") from exc
        response = await run_in_threadpool(
            deepseek_transcribe, name, content, file.content_type or "application/octet-stream"
        )
    else:
        raise HTTPException(503, "STT_PROVIDER must be openai or deepseek")
    transcript = response.json().get("text", "").strip()
    if not transcript:
        raise HTTPException(422, "No speech recognized")
    return await run_in_threadpool(process_turn, session_id, transcript)


def deepseek_transcribe(name, content, content_type):
    try:
        with httpx.Client(timeout=60, headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}"}) as c:
            response = c.post("https://api.deepseek.com/v1/tools/asr", files={"file": (name, content, content_type)})
            response.raise_for_status()
            return response
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"DeepSeek STT returned HTTP {exc.response.status_code}") from exc
    except httpx.RequestError as exc:
        raise HTTPException(502, f"DeepSeek STT unavailable: {type(exc).__name__}") from exc


@app.get("/audio/{audio_id}.mp3")
def get_audio(audio_id: str):
    if len(audio_id) != 32 or any(c not in "0123456789abcdef" for c in audio_id):
        raise HTTPException(404)
    path = AUDIO_DIR / f"{audio_id}.mp3"
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type="audio/mpeg")
