import os
import re
import io
import json
import time
import wave
import base64
import shutil
import hashlib
import asyncio
import tempfile
import subprocess
import unicodedata
from pathlib import Path
from typing import Optional

import aiohttp
import pymupdf
import edge_tts
from fastapi import FastAPI, HTTPException, Request, UploadFile, File, Query, Header, Form
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from pydantic import BaseModel

HAS_FFMPEG = bool(shutil.which("ffmpeg"))
HAS_TESSERACT = bool(shutil.which("tesseract"))

try:
    import numpy as np
    import miniaudio
    HAS_TAPE_DSP = True
except Exception:
    HAS_TAPE_DSP = False

try:
    import parselmouth
    from parselmouth.praat import call as praat_call
    HAS_ANIME_DSP = HAS_TAPE_DSP
except Exception:
    HAS_ANIME_DSP = False

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public"
DATA_DIR = BASE_DIR / "data"
PDF_DIR = DATA_DIR / "pdfs"
BOOKS_DIR = DATA_DIR / "books"
USERS_DIR = DATA_DIR / "users"
TTS_CACHE_DIR = BASE_DIR / "cache" / "tts"
PAGE_CACHE_DIR = BASE_DIR / "cache" / "pages"

for d in (PDF_DIR, BOOKS_DIR, USERS_DIR, TTS_CACHE_DIR, PAGE_CACHE_DIR):
    d.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Hana · Lectrice Anime 3D")

ALLOWED_VOICES = {
    "fr-BE-CharlineNeural",
    "fr-CH-ArianeNeural",
    "fr-CA-SylvieNeural",
    "fr-FR-EloiseNeural",
    "fr-FR-YvetteNeural",
    "fr-FR-VivienneMultilingualNeural",
    "fr-FR-DeniseNeural",
    "en-US-AvaMultilingualNeural",
    "en-US-EmmaMultilingualNeural",
    "fr-FR-YvesNeural",
    "fr-BE-GerardNeural",
    "fr-FR-HenriNeural",
    "fr-FR-RemyMultilingualNeural",
}

_BOOK_CACHE: dict[tuple[str, str], dict] = {}


def sanitize_client_id(raw: Optional[str]) -> str:
    if not raw:
        return ""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", str(raw).strip())
    if len(cleaned) < 8:
        return ""
    return cleaned[:64]


def get_user_dirs(client_id: str) -> tuple[Path, Path, Path]:
    safe_cid = sanitize_client_id(client_id)
    if not safe_cid:
        raise HTTPException(status_code=400, detail="Identifiant personnel manquant.")
    base = USERS_DIR / safe_cid
    books_d = base / "books"
    pdfs_d = base / "pdfs"
    pages_d = base / "pages"
    for d in (books_d, pdfs_d, pages_d):
        d.mkdir(parents=True, exist_ok=True)
    return books_d, pdfs_d, pages_d


_TTS_WRITES = 0


def cache_writes_left() -> bool:
    """False once every 200 new clips, to trigger a cache clean-up."""
    global _TTS_WRITES
    _TTS_WRITES = (_TTS_WRITES + 1) % 200
    return _TTS_WRITES != 0


def prune_tts_cache(max_bytes: int = 300 * 1024 * 1024) -> None:
    """Keep the voice cache bounded: drop the oldest clips once it exceeds max_bytes."""
    entries = []
    for p in TTS_CACHE_DIR.iterdir():
        try:
            st = p.stat()
            entries.append((st.st_mtime, st.st_size, p))
        except OSError:
            continue
    total = sum(size for _, size, _ in entries)
    if total <= max_bytes:
        return
    for _, size, p in sorted(entries, key=lambda e: e[0]):
        p.unlink(missing_ok=True)
        total -= size
        if total <= max_bytes * 0.8:
            break


def load_book_with_scope(book_id: str, client_id: Optional[str] = None) -> tuple[dict, str]:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", book_id)
    safe_cid = sanitize_client_id(client_id)

    # 1. Check THIS user's private library first (strictly isolated per user!)
    if safe_cid:
        u_key = (f"u:{safe_cid}", safe_id)
        if u_key in _BOOK_CACHE:
            return _BOOK_CACHE[u_key], safe_cid
        u_path = USERS_DIR / safe_cid / "books" / f"{safe_id}.json"
        if u_path.exists():
            data = json.loads(u_path.read_text(encoding="utf-8"))
            data["is_private"] = True
            _BOOK_CACHE[u_key] = data
            return data, safe_cid

    # 2. Fallback to built-in shared library (e.g. Le Dieu du carnage)
    s_key = ("shared", safe_id)
    if s_key in _BOOK_CACHE:
        return _BOOK_CACHE[s_key], ""
    path = BOOKS_DIR / f"{safe_id}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Livre introuvable")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["is_private"] = False
    _BOOK_CACHE[s_key] = data
    return data, ""


def load_book(book_id: str, client_id: Optional[str] = None) -> dict:
    book, _ = load_book_with_scope(book_id, client_id)
    return book


# ===== TTS Endpoint (Gen-3 HD Neural Voices + Smart French Context + Optional ElevenLabs/OpenAI Studio) =====
import urllib.request
import urllib.error


class TTSRequest(BaseModel):
    text: str
    voice: str = "fr-BE-CharlineNeural"
    rate: str = "+2%"
    pitch: str = "+0Hz"
    tape_factor: float = 1.20       # Pure analog tape pitch+formant shift (1.0 = raw, 1.18-1.24 = Itsuki Nakano native French anime!)
    anime_fx: bool = False
    formant_ratio: float = 1.0
    pitch_median: float = 240.0
    pitch_range: float = 1.0
    provider: str = "edge"          # "edge" | "elevenlabs" | "openai"
    api_key: Optional[str] = None
    custom_voice_id: Optional[str] = None
    inline_audio: bool = True       # Return compressed MP3 inline in base64 (eliminates 2nd HTTP round-trip!)


def parse_rate_pct(rate: str) -> int:
    m = re.match(r"^([+-]?\d{1,2})%$", (rate or "").strip())
    if not m:
        return 2
    return max(-45, min(80, int(m.group(1))))


def format_rate_pct(v: int) -> str:
    v = max(-45, min(75, int(v)))
    return f"{'+' if v >= 0 else ''}{v}%"


def sanitize_rate(rate: str) -> str:
    return format_rate_pct(parse_rate_pct(rate))


def sanitize_pitch(pitch: str) -> str:
    m = re.match(r"^([+-]?\d{1,2})Hz$", (pitch or "").strip(), re.IGNORECASE)
    if not m:
        return "+0Hz"
    v = max(-20, min(20, int(m.group(1))))
    return f"{'+' if v >= 0 else ''}{v}Hz"


def prep_multilingual_french(text: str) -> str:
    """Ensure Gen-3 Multilingual voices detect 100% French on opening 1-word exclamations/questions like 'Armé ? Vous...' or 'Coucou ! Je...'."""
    t = re.sub(
        r"^([A-ZÀÂÄÉÈÊËÎÏÔÖÙÛÜÇ][a-zàâäéèêëîïôöùûüç'’-]{1,14})\s*[?!]\s+([A-ZÀÂÄÉÈÊËÎÏÔÖÙÛÜÇ])",
        lambda m: f"{m.group(1)}, {m.group(2).lower()}",
        text,
    )
    t = re.sub(r"^Oh\s*[!,]?\s+", "Oh, ", t)
    return t


def estimate_word_timings(text: str, total_duration: float) -> list:
    tokens = [w for w in re.split(r"\s+", text.strip()) if w]
    if not tokens:
        return []
    weights = [max(2, len(re.sub(r"[^a-zA-ZÀ-ÿ0-9]", "", w))) + (3 if re.search(r"[.!?,;:]$", w) else 0) for w in tokens]
    total_w = sum(weights) or 1
    dur = max(0.4, total_duration)
    cursor = 0.05
    usable = max(0.3, dur - 0.1)
    out = []
    for tok, wt in zip(tokens, weights):
        d = usable * (wt / total_w)
        out.append({"text": tok, "start": round(cursor, 3), "duration": round(d, 3)})
        cursor += d
    return out


def synth_elevenlabs_sync(text: str, api_key: str, voice_id: str) -> tuple[bytes, float]:
    vid = (voice_id or "").strip() or "EXAVITQu4vr4xnSDxMaL"  # Sarah (expressive warm female, multilingual v2.5)
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{vid}"
    payload = json.dumps({
        "text": text,
        "model_id": "eleven_flash_v2_5",
        "language_code": "fr",
        "voice_settings": {
            "stability": 0.42,
            "similarity_boost": 0.78,
            "style": 0.55,
            "use_speaker_boost": True,
        },
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "xi-api-key": api_key.strip(),
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        mp3_bytes = resp.read()
    dur = max(0.8, len(text) / 14.5)
    if HAS_TAPE_DSP:
        try:
            dec = miniaudio.decode(mp3_bytes, output_format=miniaudio.SampleFormat.FLOAT32, nchannels=1, sample_rate=24000)
            dur = len(dec.samples) / 24000.0
        except Exception:
            pass
    return mp3_bytes, dur


def synth_openai_sync(text: str, api_key: str, voice_name: str, speed: float) -> tuple[bytes, float]:
    vname = (voice_name or "").strip() or "coral"
    url = "https://api.openai.com/v1/audio/speech"
    payload = json.dumps({
        "model": "gpt-4o-mini-tts",
        "voice": vname,
        "input": text,
        "speed": max(0.65, min(1.65, speed)),
        "instructions": "Parle en français comme une jeune héroïne d'anime mignonne (style Itsuki Nakano en VF) : voix douce, aiguë, pétillante, très fluide, expressive et 100 % naturelle, jamais robotique.",
        "response_format": "mp3",
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        mp3_bytes = resp.read()
    dur = max(0.8, len(text) / 14.5)
    if HAS_TAPE_DSP:
        try:
            dec = miniaudio.decode(mp3_bytes, output_format=miniaudio.SampleFormat.FLOAT32, nchannels=1, sample_rate=24000)
            dur = len(dec.samples) / 24000.0
        except Exception:
            pass
    return mp3_bytes, dur


def transform_tape_anime_wav(mp3_bytes: bytes, tape_factor: float) -> bytes:
    """Zero-buzz analog tape bandlimited FFT resampler: raises both pitch and vocal-tract formants with 100% phase coherence and ZERO robotic artifacts."""
    sr = 24000
    dec = miniaudio.decode(
        mp3_bytes,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=sr,
    )
    pcm = np.frombuffer(dec.samples, dtype=np.int16).astype(np.float64) / 32768.0
    if pcm.size < 256:
        raise ValueError("Audio trop court")

    factor = max(0.85, min(1.45, float(tape_factor)))
    pad = min(512, pcm.size // 4)
    padded = np.pad(pcm, (pad, pad), mode="reflect")
    n_in = len(padded)
    n_out = max(4, int(round(n_in / factor)))
    if n_out % 2 == 1:
        n_out += 1

    spec = np.fft.rfft(padded)
    k_out = n_out // 2 + 1
    if k_out <= len(spec):
        spec_out = spec[:k_out].copy()
        taper_n = max(4, int(k_out * 0.02))
        taper = 0.5 * (1.0 + np.cos(np.linspace(0.0, np.pi, taper_n)))
        spec_out[-taper_n:] *= taper
    else:
        spec_out = np.zeros(k_out, dtype=np.complex128)
        spec_out[: len(spec)] = spec

    y_pad = np.fft.irfft(spec_out, n=n_out) * (n_out / n_in)
    pad_out = int(round(pad / factor))
    y = y_pad[pad_out : len(y_pad) - pad_out] if pad_out > 0 else y_pad

    peak = float(np.max(np.abs(y))) if y.size else 1.0
    if peak > 1e-6:
        y = y * min(1.0, 0.92 / peak)

    fade = min(140, y.size // 6)
    if fade > 0:
        ramp = np.linspace(0.0, 1.0, fade)
        y[:fade] *= ramp
        y[-fade:] *= ramp[::-1]

    pcm16 = np.clip(y * 32767.0, -32768.0, 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def transform_tape_anime_mp3(mp3_bytes: bytes, tape_factor: float) -> bytes:
    """Ultra-fast single-pass C-optimized FFmpeg analog tape resampler -> 64kbps mono MP3 (~10x smaller than WAV, zero robotic buzz!)."""
    factor = max(0.85, min(1.45, float(tape_factor)))
    af = (
        f"asetrate=24000*{factor:.4f},"
        f"aresample=24000:resampler=soxr,"
        f"highpass=f=85,"
        f"equalizer=f=3200:t=q:w=1.2:g=1.8,"
        f"equalizer=f=7600:t=q:w=1.0:g=2.0,"
        f"alimiter=limit=0.95"
    )
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "mp3", "-i", "pipe:0",
            "-af", af,
            "-ac", "1", "-ar", "24000",
            "-c:a", "libmp3lame", "-b:a", "64k",
            "-f", "mp3", "pipe:1",
        ],
        input=mp3_bytes,
        capture_output=True,
        check=True,
        timeout=15,
    )
    if len(proc.stdout) < 256:
        raise ValueError("FFmpeg MP3 output vide")
    return proc.stdout


_EDGE_CONNECTOR: Optional[aiohttp.TCPConnector] = None


def get_edge_connector() -> aiohttp.TCPConnector:
    global _EDGE_CONNECTOR
    if _EDGE_CONNECTOR is None or _EDGE_CONNECTOR.closed:
        _EDGE_CONNECTOR = aiohttp.TCPConnector(limit=16, keepalive_timeout=120, ttl_dns_cache=300)
    return _EDGE_CONNECTOR


async def synthesize_with_retry(text: str, voice: str, rate: str, pitch: str):
    voices_to_try = [voice, voice, "fr-BE-CharlineNeural", "fr-FR-DeniseNeural"]
    last_err = None
    connector = get_edge_connector()
    for idx, v in enumerate(voices_to_try):
        try:
            comm = edge_tts.Communicate(
                text=text,
                voice=v,
                rate=rate,
                pitch=pitch,
                boundary="WordBoundary",
                connector=connector,
            )
            audio = bytearray()
            words = []
            async for chunk in comm.stream():
                ctype = chunk.get("type")
                if ctype == "audio":
                    audio.extend(chunk["data"])
                elif ctype == "WordBoundary":
                    words.append({
                        "text": chunk["text"],
                        "start": round(chunk["offset"] / 1e7, 3),
                        "duration": round(chunk["duration"] / 1e7, 3),
                    })
            if len(audio) > 100:
                duration = round(words[-1]["start"] + words[-1]["duration"], 3) if words else 0.0
                return bytes(audio), words, duration
        except Exception as e:
            last_err = e
            await asyncio.sleep(0.18 * (idx + 1))
    raise RuntimeError(f"Échec de synthèse vocale : {last_err}")


async def _generate_edge_tts_cached(
    text: str,
    voice: str,
    rate: str,
    pitch: str,
    tape_factor: float,
    inline_audio: bool = True,
) -> dict:
    voice = voice if voice in ALLOWED_VOICES else "fr-BE-CharlineNeural"
    synth_text = text
    if voice.startswith("en-US-"):
        if len(text.split()) <= 3:
            voice = "fr-BE-CharlineNeural"
        else:
            synth_text = prep_multilingual_french(text)

    tape_factor = round(max(0.85, min(1.45, float(tape_factor))), 3)
    can_tape = HAS_FFMPEG or HAS_TAPE_DSP
    use_tape = bool(can_tape and abs(tape_factor - 1.0) > 0.012)

    target_speed = max(0.60, min(1.75, 1.0 + parse_rate_pct(rate) / 100.0))
    if use_tape:
        edge_rate = format_rate_pct(round((target_speed / tape_factor - 1.0) * 100))
        edge_pitch = "+0Hz"
    else:
        edge_rate = sanitize_rate(rate)
        edge_pitch = sanitize_pitch(pitch)

    use_mp3_tape = bool(use_tape and HAS_FFMPEG)
    ext = "mp3" if (not use_tape or use_mp3_tape) else "wav"
    mime = "audio/mpeg" if ext == "mp3" else "audio/wav"

    cache_sig = (
        f"v5_tape_{ext}|{voice}|{edge_rate}|{tape_factor}|{synth_text}"
        if use_tape
        else f"v5_raw|{voice}|{edge_rate}|{edge_pitch}|{synth_text}"
    )
    key = hashlib.sha256(cache_sig.encode("utf-8")).hexdigest()[:24]
    audio_path = TTS_CACHE_DIR / f"{key}.{ext}"
    meta_path = TTS_CACHE_DIR / f"{key}.json"

    if audio_path.exists() and meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        resp = {
            "audio_url": f"/cache/tts/{key}.{ext}",
            "audio_mime": mime,
            "words": meta.get("words", []),
            "duration": meta.get("duration", 0),
            "anime_dsp": use_tape,
            "cached": True,
        }
        if inline_audio:
            raw = audio_path.read_bytes()
            if len(raw) <= 320_000:
                resp["audio_b64"] = base64.b64encode(raw).decode("ascii")
        return resp

    mp3_bytes, words, duration = await synthesize_with_retry(synth_text, voice, edge_rate, edge_pitch)

    out_bytes = mp3_bytes
    if use_tape:
        try:
            if use_mp3_tape:
                out_bytes = await asyncio.to_thread(transform_tape_anime_mp3, mp3_bytes, tape_factor)
            else:
                out_bytes = await asyncio.to_thread(transform_tape_anime_wav, mp3_bytes, tape_factor)
            words = [
                {
                    "text": w["text"],
                    "start": round(w["start"] / tape_factor, 3),
                    "duration": round(w["duration"] / tape_factor, 3),
                }
                for w in words
            ]
            duration = round(duration / tape_factor, 3)
        except Exception:
            ext = "mp3"
            mime = "audio/mpeg"
            audio_path = TTS_CACHE_DIR / f"{key}.mp3"
            out_bytes = mp3_bytes
            use_tape = False

    if not cache_writes_left():
        await asyncio.to_thread(prune_tts_cache)
    audio_path.write_bytes(out_bytes)
    meta_path.write_text(json.dumps({"words": words, "duration": duration}, ensure_ascii=False), encoding="utf-8")

    resp = {
        "audio_url": f"/cache/tts/{key}.{ext}",
        "audio_mime": mime,
        "words": words,
        "duration": duration,
        "anime_dsp": use_tape,
        "cached": False,
    }
    if inline_audio and len(out_bytes) <= 320_000:
        resp["audio_b64"] = base64.b64encode(out_bytes).decode("ascii")
    return resp


@app.post("/api/tts")
async def api_tts(req: TTSRequest):
    text = re.sub(r"\s+", " ", (req.text or "").strip())
    if not text:
        raise HTTPException(status_code=400, detail="Texte vide")
    if len(text) > 2200:
        text = text[:2200]

    # Optional Ultra-Anime Studio providers (ElevenLabs / OpenAI gpt-4o-mini-tts)
    if req.provider in ("elevenlabs", "openai") and req.api_key and req.api_key.strip():
        vid = (req.custom_voice_id or "").strip() or ("EXAVITQu4vr4xnSDxMaL" if req.provider == "elevenlabs" else "coral")
        speed_val = 1.0 + parse_rate_pct(req.rate) / 100.0
        cache_sig = f"pro|{req.provider}|{vid}|{round(speed_val, 2)}|{text}"
        key = hashlib.sha256(cache_sig.encode("utf-8")).hexdigest()[:24]
        mp3_path = TTS_CACHE_DIR / f"{key}.mp3"
        meta_path = TTS_CACHE_DIR / f"{key}.json"
        if mp3_path.exists() and meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            raw = mp3_path.read_bytes()
            resp = {"audio_url": f"/cache/tts/{key}.mp3", "audio_mime": "audio/mpeg", "words": meta.get("words", []), "duration": meta.get("duration", 0), "cached": True}
            if req.inline_audio and len(raw) <= 320_000:
                resp["audio_b64"] = base64.b64encode(raw).decode("ascii")
            return resp
        try:
            if req.provider == "elevenlabs":
                mp3_bytes, dur = await asyncio.to_thread(synth_elevenlabs_sync, text, req.api_key, vid)
            else:
                mp3_bytes, dur = await asyncio.to_thread(synth_openai_sync, text, req.api_key, vid, speed_val)
            words = estimate_word_timings(text, dur)
            mp3_path.write_bytes(mp3_bytes)
            meta_path.write_text(json.dumps({"words": words, "duration": round(dur, 3)}, ensure_ascii=False), encoding="utf-8")
            resp = {"audio_url": f"/cache/tts/{key}.mp3", "audio_mime": "audio/mpeg", "words": words, "duration": round(dur, 3), "cached": False}
            if req.inline_audio and len(mp3_bytes) <= 320_000:
                resp["audio_b64"] = base64.b64encode(mp3_bytes).decode("ascii")
            return resp
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Erreur {req.provider} : {e}")

    try:
        return await _generate_edge_tts_cached(
            text=text,
            voice=req.voice,
            rate=req.rate,
            pitch=req.pitch,
            tape_factor=req.tape_factor,
            inline_audio=req.inline_audio,
        )
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))


async def _prewarm_core_audio():
    """Silently pre-synthesize opening book lines, poke scold reactions, and summary intro on boot for 0ms instant playback!"""
    await asyncio.sleep(0.35)
    sem = asyncio.Semaphore(4)
    # (text, is_narration) pairs matching tts-player.js _computeProsody exactly for 100% cache hits!
    items: list[tuple[str, bool]] = [
        ("Eh ! Arrête et concentre-toi !", True),
        ("Oh ! J’ai dit arrête ! Concentre-toi sur ton examen !", True),
        ("Mais tu le fais exprès ? Arrête de me toucher et révise un peu !", True),
        ("Hmph ! Concentre-toi un peu, sinon je t’interroge tout de suite !", True),
    ]
    try:
        book = load_book("le-dieu-du-carnage")
        for seg in book.get("segments", [])[:8]:
            txt = (seg.get("tts_text") or seg.get("text") or "").strip()
            if txt:
                items.append((txt, seg.get("type") == "stage_direction"))
        for step in book.get("study", {}).get("audio_summary_script", [])[:3]:
            txt = (step.get("text") or "").strip()
            if txt:
                first_sent = re.split(r"(?<=[.!?…])\s+", txt)[0]
                items.append((first_sent, True))
        # Also pre-warm opening sentence of the top quick-chat replies for instant voice chat!
        for sample_q in (
            "salut",
            "Résume en 30s",
            "Pourquoi Annette vomit ?",
            "Symbole du hamster",
            "Tous les personnages",
            "Plan d'examen",
        ):
            _, spoken, _ = answer_le_dieu_du_carnage(sample_q, book, 8, "", "Hana", [])
            if spoken:
                first_chunk = re.split(r"(?<=[.!?…])\s+", spoken.strip())[0]
                if first_chunk:
                    items.append((first_chunk, True))
    except Exception:
        pass

    def match_client_rate(txt: str, is_narr: bool) -> str:
        low = txt.lower()
        delta = 0
        if is_narr and re.search(r"silence|flottement|temps|long", low):
            delta = -6
        elif is_narr:
            delta = -2
        elif "!" in txt and re.search(r"merde|conne|abruti|furieu|hurle|tais-toi|carnage|vomi", low):
            delta = 6
        elif "!" in txt:
            delta = 4
        elif "?" in txt:
            delta = 2
        elif re.search(r"pleure|triste|pauvre|désolé|malheur", low):
            delta = -5
        return format_rate_pct(2 + delta)

    async def warm_one(t: str, is_narr: bool):
        async with sem:
            try:
                await _generate_edge_tts_cached(
                    text=t,
                    voice="fr-BE-CharlineNeural",
                    rate=match_client_rate(t, is_narr),
                    pitch="+0Hz",
                    tape_factor=1.20,
                    inline_audio=False,
                )
            except Exception:
                pass

    await asyncio.gather(*(warm_one(t, n) for t, n in items))


@app.on_event("startup")
async def on_startup():
    await asyncio.to_thread(prune_tts_cache)
    asyncio.create_task(_prewarm_core_audio())


# ===== Books API (Built-In Shared + Per-User Private Library!) =====
@app.get("/api/books")
def api_list_books(x_client_id: Optional[str] = Header(default=None)):
    books = []
    seen_ids = set()

    # 1. Built-in shared classics (always visible to everyone)
    for path in sorted(BOOKS_DIR.glob("*.json")):
        try:
            b = load_book(path.stem, None)
            # Study-only books (text_included: false) have no segments on purpose
            has_text = len(b.get("segments", [])) > 0
            if b.get("pending_ocr") or not (has_text or b.get("text_included") is False):
                continue
            seen_ids.add(b["id"])
            books.append({
                "id": b["id"],
                "title": b["title"],
                "author": b.get("author", ""),
                "num_pages": b.get("num_pages", 1),
                "num_segments": len(b.get("segments", [])),
                "has_pdf": b.get("has_pdf", False),
                "is_private": False,
            })
        except Exception:
            continue

    # 2. ONLY THIS user's private uploaded PDFs (strictly hidden from all other users!)
    safe_cid = sanitize_client_id(x_client_id)
    if safe_cid:
        u_books_dir = USERS_DIR / safe_cid / "books"
        if u_books_dir.exists():
            for path in sorted(u_books_dir.glob("*.json")):
                try:
                    b = load_book(path.stem, safe_cid)
                    if b.get("pending_ocr") or len(b.get("segments", [])) == 0:
                        continue
                    if b["id"] in seen_ids:
                        continue
                    seen_ids.add(b["id"])
                    books.append({
                        "id": b["id"],
                        "title": b["title"],
                        "author": b.get("author", "Mon PDF privé"),
                        "num_pages": b.get("num_pages", 1),
                        "num_segments": len(b.get("segments", [])),
                        "has_pdf": b.get("has_pdf", False),
                        "is_private": True,
                    })
                except Exception:
                    continue

    # Prioritize Le Dieu du carnage first, then user's private books alphabetically
    books.sort(key=lambda x: (0 if x["id"] == "le-dieu-du-carnage" else 1, x["title"].lower()))
    return {"books": books}


@app.get("/api/books/{book_id}")
def api_get_book(
    book_id: str,
    include_corpus: bool = Query(False),
    x_client_id: Optional[str] = Header(default=None),
):
    b = load_book(book_id, x_client_id)
    if include_corpus:
        return b
    # Exclude raw reference_corpus from normal payload to keep load super snappy
    return {k: v for k, v in b.items() if k != "reference_corpus"}


# ===== Synchronized Original PDF Page Renderer (Per-User Scoped!) =====
@app.get("/api/pdf/{book_id}/page/{sheet}")
def api_pdf_page(
    book_id: str,
    sheet: int,
    side: str = Query("full"),
    cid: Optional[str] = Query(default=None),
    x_client_id: Optional[str] = Header(default=None),
):
    eff_cid = sanitize_client_id(x_client_id or cid)
    book, scope_cid = load_book_with_scope(book_id, eff_cid)
    pdf_file = book.get("pdf_file")
    if not pdf_file:
        raise HTTPException(status_code=404, detail="PDF non disponible")

    if scope_cid:
        _, pdf_dir, pages_dir = get_user_dirs(scope_cid)
    else:
        pdf_dir, pages_dir = PDF_DIR, PAGE_CACHE_DIR

    # Only a bare file name inside this library's own folder is ever opened
    pdf_path = pdf_dir / Path(str(pdf_file)).name
    if pdf_path.suffix.lower() != ".pdf" or not pdf_path.is_file():
        raise HTTPException(status_code=404, detail="Fichier PDF manquant")

    side_clean = side if side in ("L", "R", "full") else "full"
    cache_file = pages_dir / f"{book['id']}_{sheet}_{side_clean}.png"
    if cache_file.exists():
        return Response(
            content=cache_file.read_bytes(),
            media_type="image/png",
            headers={"Cache-Control": "private, max-age=86400" if scope_cid else "public, max-age=86400"},
        )

    try:
        doc = pymupdf.open(str(pdf_path))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Impossible d'ouvrir ce PDF : {e}")
    try:
        if doc.needs_pass:
            doc.authenticate("")
        if len(doc) == 0:
            raise HTTPException(status_code=400, detail="Ce PDF ne contient aucune page")
        idx = max(0, min(len(doc) - 1, sheet))
        cache_file = pages_dir / f"{book['id']}_{idx}_{side_clean}.png"
        page = doc[idx]
        r = page.rect
        if side_clean == "L":
            clip = pymupdf.Rect(0, 0, r.width * 0.505, r.height)
        elif side_clean == "R":
            clip = pymupdf.Rect(r.width * 0.495, 0, r.width, r.height)
        else:
            clip = r
        pix = page.get_pixmap(dpi=150, clip=clip)
        png_bytes = pix.tobytes("png")
        try:
            cache_file.write_bytes(png_bytes)
        except Exception:
            pass
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Cache-Control": "private, max-age=86400" if scope_cid else "public, max-age=86400"},
        )
    finally:
        doc.close()


# ===== Upload Any New PDF Book (Zero-Crash + Automatic Server/Browser OCR!) =====
def _build_book_data_from_pages(
    pages_text: list[tuple[int, str]],
    title: str,
    book_id: str,
    pdf_filename: str,
    num_pages: int,
) -> dict:
    segments = []
    seg_id = 0
    all_text_blocks = []

    for pno, raw_txt in pages_text:
        txt = (raw_txt or "").strip()
        if not txt:
            continue
        all_text_blocks.append({"source": f"Page {pno + 1}", "text": txt})
        raw_paras = re.split(r"\n\s*\n+", txt)
        for para in raw_paras:
            clean = re.sub(r"-\s*\n\s*", "", para)
            clean = re.sub(r"\s+", " ", clean).strip()
            if len(clean) < 3:
                continue
            if len(clean) > 340:
                sents = re.split(r"(?<=[.!?…])\s+", clean)
                buf = ""
                for s in sents:
                    # Hard-split mega run-on sentences without punctuation so TTS stays fast
                    while len(s) > 340:
                        cut = s.rfind(" ", 0, 310)
                        if cut < 120:
                            cut = 310
                        piece, s = s[:cut].strip(), s[cut:].strip()
                        if buf:
                            segments.append({
                                "id": seg_id,
                                "page": pno + 1,
                                "sheet": pno,
                                "side": "full",
                                "phase": f"Page {pno + 1}",
                                "speaker": None,
                                "type": "dialogue",
                                "text": buf.strip(),
                                "tts_text": buf.strip(),
                                "footnotes": [],
                            })
                            seg_id += 1
                            buf = ""
                        segments.append({
                            "id": seg_id,
                            "page": pno + 1,
                            "sheet": pno,
                            "side": "full",
                            "phase": f"Page {pno + 1}",
                            "speaker": None,
                            "type": "dialogue",
                            "text": piece,
                            "tts_text": piece,
                            "footnotes": [],
                        })
                        seg_id += 1
                    if len(buf) + len(s) > 320 and buf:
                        segments.append({
                            "id": seg_id,
                            "page": pno + 1,
                            "sheet": pno,
                            "side": "full",
                            "phase": f"Page {pno + 1}",
                            "speaker": None,
                            "type": "dialogue",
                            "text": buf.strip(),
                            "tts_text": buf.strip(),
                            "footnotes": [],
                        })
                        seg_id += 1
                        buf = s
                    else:
                        buf = (buf + " " + s).strip()
                if buf:
                    segments.append({
                        "id": seg_id,
                        "page": pno + 1,
                        "sheet": pno,
                        "side": "full",
                        "phase": f"Page {pno + 1}",
                        "speaker": None,
                        "type": "dialogue",
                        "text": buf.strip(),
                        "tts_text": buf.strip(),
                        "footnotes": [],
                    })
                    seg_id += 1
            else:
                segments.append({
                    "id": seg_id,
                    "page": pno + 1,
                    "sheet": pno,
                    "side": "full",
                    "phase": f"Page {pno + 1}",
                    "speaker": None,
                    "type": "dialogue",
                    "text": clean,
                    "tts_text": clean,
                    "footnotes": [],
                })
                seg_id += 1

    # Auto-generate rich exam study pack (summary, key themes, figures, quotes, dissertation plans & quiz) for ANY uploaded PDF!
    sample_bullets = []
    if segments:
        step = max(1, len(segments) // 6)
        for i in range(0, len(segments), step):
            s = segments[i]
            snippet = s["text"][:210] + ("…" if len(s["text"]) > 210 else "")
            sample_bullets.append(f"Page {s['page']} : {snippet}")
            if len(sample_bullets) >= 6:
                break

    chapters = []
    seen_pages = set()
    step_p = max(1, num_pages // 8)
    for s in segments:
        if s["page"] not in seen_pages and (s["page"] == 1 or (s["page"] - 1) % step_p == 0):
            seen_pages.add(s["page"])
            chapters.append({
                "title": f"Page {s['page']} — {s['text'][:42]}…",
                "page": s["page"],
                "start_index": s["id"],
            })

    # Extract meaningful keywords/themes & proper figures from the real text
    fr_stop = {
        "dans", "pour", "avec", "sans", "mais", "donc", "alors", "comme", "quand", "cette", "cest",
        "etre", "avoir", "faire", "dire", "tout", "tous", "toute", "toutes", "plus", "moins", "tres",
        "bien", "aussi", "elle", "elles", "nous", "vous", "leur", "leurs", "sont", "etait", "etaient",
        "avait", "avaient", "apres", "avant", "entre", "encore", "toujours", "jamais", "meme", "autres",
        "autre", "celui", "celle", "ceux", "dont", "vers", "chez", "sous", "page", "chapitre", "partie",
        "peut", "peuvent", "doit", "fait", "faut", "ainsi", "alors", "depuis", "pendant", "contre",
        "parce", "quel", "quelle", "quels", "quelles", "notre", "votre", "leurs", "elles", "ils",
        "etant", "ayant", "sera", "serait", "seront", "aurait", "aura", "etre", "voici", "voila",
        "the", "and", "for", "that", "with", "this", "from", "have", "were", "their", "about",
    }
    word_counts: dict[str, int] = {}
    word_display: dict[str, str] = {}
    word_example: dict[str, tuple[int, str]] = {}
    proper_counts: dict[str, int] = {}
    proper_example: dict[str, tuple[int, str]] = {}

    for s in segments:
        txt = s["text"]
        pg = s["page"]
        # Key concepts (length >= 5)
        for w in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]{5,}", txt):
            norm = unicodedata.normalize("NFKD", w.lower()).encode("ascii", "ignore").decode("ascii")
            if len(norm) < 5 or norm in fr_stop:
                continue
            word_counts[norm] = word_counts.get(norm, 0) + 1
            if norm not in word_display:
                word_display[norm] = w.lower()
            if norm not in word_example and len(txt) >= 45:
                word_example[norm] = (pg, txt[:220])
        # Mid-sentence capitalized proper names (characters / historical figures / places)
        for m in re.finditer(r"(?<=[a-zà-öø-ÿ,;:]\s)([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]{2,18})\b", txt):
            name = m.group(1)
            nn = unicodedata.normalize("NFKD", name.lower()).encode("ascii", "ignore").decode("ascii")
            if nn in fr_stop or len(nn) < 3:
                continue
            proper_counts[name] = proper_counts.get(name, 0) + 1
            if name not in proper_example:
                proper_example[name] = (pg, txt[:200])

    top_concepts = sorted(word_counts.items(), key=lambda kv: kv[1], reverse=True)[:6]
    auto_themes = []
    for norm, cnt in top_concepts:
        disp = word_display.get(norm, norm).capitalize()
        pg, ex = word_example.get(norm, (1, ""))
        auto_themes.append({
            "category": f"NOTION CLÉ · {cnt}×",
            "title": disp,
            "meaning": f"Terme récurrent ({cnt} occurrences) dans « {title} ». Passage repère (page {pg}) : « {ex} »",
            "exam_use": f"Appuie-toi sur la notion de « {disp} » (p. {pg}) pour structurer un argument précis dans ta copie.",
        })

    top_figures = [kv for kv in sorted(proper_counts.items(), key=lambda kv: kv[1], reverse=True) if kv[1] >= 2][:6]
    auto_characters = []
    for name, cnt in top_figures:
        pg, ex = proper_example.get(name, (1, ""))
        auto_characters.append({
            "name": name,
            "role": f"Figure repérée · {cnt} mentions (dès p. {pg})",
            "summary": f"Nom propre cité {cnt} fois dans « {title} ». Observe son rôle dès la page {pg} et son évolution au fil du texte.",
            "evolution": f"Utilise la recherche dans « Livre en direct » sur « {name} » pour retrouver toutes ses apparitions.",
            "quote": ex[:150] + ("…" if len(ex) > 150 else ""),
        })

    # Key expressive sentences for exam quotes
    quote_candidates = []
    for s in segments:
        t = s["text"].strip()
        if 45 <= len(t) <= 210:
            score = 0
            if "«" in t or '"' in t:
                score += 4
            if "!" in t or "?" in t:
                score += 2
            norm_t = unicodedata.normalize("NFKD", t.lower()).encode("ascii", "ignore").decode("ascii")
            for norm, _ in top_concepts[:4]:
                if norm in norm_t:
                    score += 2
            quote_candidates.append((score, s["page"], t))
    quote_candidates.sort(key=lambda x: x[0], reverse=True)
    auto_quotes = []
    used_q_pages = set()
    for _, pg, qt in quote_candidates:
        if pg in used_q_pages and len(quote_candidates) > 8:
            continue
        used_q_pages.add(pg)
        auto_quotes.append({
            "speaker": f"Page {pg}",
            "theme": title[:32],
            "quote": qt,
            "analysis": f"Passage clé repéré page {pg} de « {title} » : utile pour illustrer ton argumentation par une citation exacte.",
        })
        if len(auto_quotes) >= 6:
            break

    top_labels = [word_display[k].capitalize() for k, _ in top_concepts[:3]]
    theme_phrase = ", ".join(top_labels) if top_labels else "les thèmes majeurs du texte"
    auto_plans = [
        {
            "subject": f"Quels sont les enjeux essentiels développés dans « {title} » ?",
            "problematique": f"Comment « {title} » articule-t-il {theme_phrase} pour construire sa progression et convaincre le lecteur ?",
            "parts": [
                {"title": "I. Mise en place et contexte initial", "details": f"Présenter le cadre dès la page 1 et identifier les notions fondatrices ({theme_phrase})."},
                {"title": "II. Développement et tensions majeures", "details": f"Analyser les passages centraux (pages {max(1, num_pages // 3)} à {max(1, (2 * num_pages) // 3)}) en citant des extraits précis du texte."},
                {"title": "III. Portée et bilan d'ensemble", "details": "Synthétiser l'évolution jusqu'aux dernières pages et ouvrir sur la portée générale du document."},
            ],
        },
        {
            "subject": f"Comment analyser efficacement un extrait de « {title} » le jour de l'examen ?",
            "problematique": "Quelle méthode suivre pour relier l'extrait étudié aux grands axes de l'œuvre ou du cours ?",
            "parts": [
                {"title": "I. Situer précisément le passage", "details": "Indiquer la page, ce qui précède et le rôle du passage dans la progression globale."},
                {"title": "II. Relever 2 à 3 mots-clés et citations", "details": f"S'appuyer sur les champs lexicaux dominants ({theme_phrase}) et commenter les formulations marquantes."},
                {"title": "III. Conclure avec une synthèse claire", "details": "Répondre directement à la question posée et montrer ce que l'extrait apporte à l'ensemble."},
            ],
        },
    ]

    # Auto-generated comprehension quiz grounded 100% in real PDF text!
    auto_quiz = []
    if len(top_concepts) >= 3:
        c0 = word_display[top_concepts[0][0]].capitalize()
        c0_cnt = top_concepts[0][1]
        auto_quiz.append({
            "question": f"Quelle notion clé revient le plus souvent dans « {title} » ?",
            "options": [
                f"« {c0} » ({c0_cnt} occurrences)",
                "La mécanique quantique appliquée",
                "L'astronomie antique",
                "La gastronomie médiévale",
            ],
            "answer": 0,
            "explanation": f"« {c0} » apparaît {c0_cnt} fois dans ton document : c'est un axe central à maîtriser pour l'examen !",
        })
    if len(segments) >= 4:
        # Ask where key passages occur (Beginning / Middle / End) using real excerpts
        milestones = [
            (0, "Au tout début du document", 0),
            (len(segments) // 2, "Vers le milieu du document", 1),
            (len(segments) - 1, "Vers la fin du document", 2),
        ]
        for s_idx, ans_label, ans_i in milestones:
            s_obj = segments[s_idx]
            excerpt = s_obj["text"][:105] + ("…" if len(s_obj["text"]) > 105 else "")
            auto_quiz.append({
                "question": f"À quel moment de « {title} » trouve-t-on ce passage : « {excerpt} » ?",
                "options": [
                    "Au tout début du document",
                    "Vers le milieu du document",
                    "Vers la fin du document",
                    "Ce passage n'est pas dans le document",
                ],
                "answer": ans_i,
                "explanation": f"Ce passage figure bien page {s_obj['page']} ({ans_label.lower()}).",
            })
    if len(top_figures) >= 1:
        f0_name, f0_cnt = top_figures[0]
        f0_pg, _ = proper_example.get(f0_name, (1, ""))
        auto_quiz.append({
            "question": f"Quelle figure / nom propre joue un rôle récurrent dans « {title} » (dès la page {f0_pg}) ?",
            "options": [
                "Alexandre le Grand",
                f0_name,
                "Napoléon III",
                "Cléopâtre",
            ],
            "answer": 1,
            "explanation": f"« {f0_name} » est mentionné {f0_cnt} fois dans ton PDF, dès la page {f0_pg}.",
        })

    return {
        "id": book_id,
        "title": title,
        "author": "Mon PDF privé",
        "pdf_file": pdf_filename,
        "has_pdf": True,
        "is_spread_pdf": False,
        "num_pages": num_pages,
        "num_segments": len(segments),
        "chapters": chapters,
        "segments": segments,
        "reference_corpus": all_text_blocks,
        "study": {
            "overview": {
                "pitch": f"Pack de révision complet généré automatiquement à partir des {num_pages} pages de « {title} » : résumé clé, notions dominantes ({theme_phrase}), citations exactes, plans et quiz !",
                "intro_speech": f"Voici la fiche express de {title}, un document de {num_pages} pages autour de {theme_phrase}.",
                "facts": [
                    f"Document : {title}",
                    f"Volume : {num_pages} pages · {len(segments)} passages synchronisés",
                    f"Notions dominantes repérées : {theme_phrase}",
                ],
                "bullets": sample_bullets or ["Document importé avec succès."],
                "exam_tip": f"Pour cartonner sur « {title} », appuie-toi sur les notions clés ({theme_phrase}) et utilise les flashcards + le quiz juste au-dessus !",
            },
            "audio_summary_script": [
                {"title": f"Aperçu · {title}", "text": f"Voici les points essentiels que j'ai repérés dans {title}, qui compte {num_pages} pages."},
                *[{"title": f"Passage clé {i+1}", "text": b} for i, b in enumerate(sample_bullets[:5])],
            ],
            "phases": [
                {
                    "title": c["title"],
                    "pages": f"Page {c['page']}",
                    "jump_index": c["start_index"],
                    "summary": segments[c["start_index"]]["text"][:260],
                    "exam_point": f"Repère clé page {c['page']} pour situer la progression du document.",
                }
                for c in chapters[:6]
            ],
            "characters": auto_characters,
            "symbols_and_themes": auto_themes,
            "quotes": auto_quotes,
            "essay_plans": auto_plans,
            "quiz": auto_quiz,
        },
        "chat_suggestions": [
            f"Résume-moi « {title} » simplement",
            "Que se passe-t-il au début ?",
            "Quels sont les points importants pour un examen ?",
        ],
    }


def _run_tesseract_on_page(page, pno: int) -> str:
    """Safe, cross-platform (Linux + Windows) single-page Tesseract OCR helper."""
    if not HAS_TESSERACT:
        return ""
    tmp_png = PAGE_CACHE_DIR / f"_tmp_ocr_{os.getpid()}_{int(time.time() * 1000)}_{pno}.png"
    try:
        pix = page.get_pixmap(dpi=160, colorspace=pymupdf.csGRAY)
        pix.save(str(tmp_png))
        # Try French first; if fra traineddata isn't installed on the host, fall back to default lang
        for cmd in (
            ["tesseract", str(tmp_png), "stdout", "-l", "fra", "--psm", "6"],
            ["tesseract", str(tmp_png), "stdout", "--psm", "6"],
        ):
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()
            except Exception:
                continue
        return ""
    except Exception:
        return ""
    finally:
        try:
            if tmp_png.exists():
                tmp_png.unlink()
        except Exception:
            pass


def extract_generic_pdf(pdf_path: Path, title: str, book_id: str) -> dict:
    try:
        doc = pymupdf.open(str(pdf_path))
    except Exception as e:
        raise ValueError(f"Ce fichier n'est pas un PDF valide ou est endommagé ({e}).")

    try:
        if doc.needs_pass:
            if not doc.authenticate(""):
                raise ValueError("Ce PDF est protégé par un mot de passe. Déverrouille-le d'abord puis réessaie.")

        num_pages = len(doc)
        if num_pages == 0:
            raise ValueError("Ce PDF ne contient aucune page.")

        max_pages = min(num_pages, 300)
        pages_text: list[tuple[int, str]] = []
        pages_needing_ocr: list[int] = []
        total_native_chars = 0

        # Pass 1: Fast native text extraction (never touches tesseract!)
        for pno in range(max_pages):
            page = doc[pno]
            txt = (page.get_text("text") or "").strip()
            if len(txt) < 10:
                # Try block extraction in case text is inside special layout boxes
                try:
                    blocks = page.get_text("blocks") or []
                    btxt = "\n\n".join(str(b[4]).strip() for b in blocks if len(b) > 4 and str(b[4]).strip())
                    if len(btxt) > len(txt):
                        txt = btxt
                except Exception:
                    pass
            if txt:
                total_native_chars += len(txt)
                pages_text.append((pno, txt))
            elif pno < 25:
                try:
                    if page.get_images():
                        pages_needing_ocr.append(pno)
                except Exception:
                    pages_needing_ocr.append(pno)

        # Pass 2: Only run server-side OCR if the PDF is genuinely scanned (very little native text) AND tesseract exists!
        if HAS_TESSERACT and pages_needing_ocr and total_native_chars < 300:
            ocr_results: dict[int, str] = {pno: txt for pno, txt in pages_text}
            for pno in pages_needing_ocr[:25]:
                ocr_txt = _run_tesseract_on_page(doc[pno], pno)
                if ocr_txt:
                    ocr_results[pno] = ocr_txt
            pages_text = sorted(ocr_results.items(), key=lambda kv: kv[0])
    finally:
        doc.close()

    return _build_book_data_from_pages(pages_text, title, book_id, pdf_path.name, num_pages)


class ClientOcrPayload(BaseModel):
    pages: list[dict]


@app.post("/api/books/upload")
async def api_upload_book(
    file: UploadFile = File(...),
    x_client_id: Optional[str] = Header(default=None),
):
    safe_cid = sanitize_client_id(x_client_id)
    if not safe_cid:
        raise HTTPException(status_code=400, detail="Session personnelle manquante — recharge la page puis réessaie.")

    orig_name = (file.filename or "livre.pdf").strip()
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Le fichier envoyé est vide.")
    if len(raw_bytes) > 35 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="PDF trop volumineux (max 35 Mo).")

    is_pdf_ext = orig_name.lower().endswith(".pdf")
    is_pdf_mime = (file.content_type or "").lower() == "application/pdf"
    has_pdf_magic = b"%PDF" in raw_bytes[:1024]
    if not (is_pdf_ext or is_pdf_mime or has_pdf_magic):
        raise HTTPException(status_code=400, detail="Merci d'envoyer un vrai fichier .pdf !")
    if not has_pdf_magic:
        raise HTTPException(status_code=400, detail="Ce fichier ne ressemble pas à un vrai PDF (fichier corrompu ou non téléchargé d'iCloud).")

    stem_raw = Path(orig_name).stem or "livre"
    clean_stem = re.sub(r"[^a-zA-Z0-9àâäéèêëîïôöùûüçÀÂÄÉÈÊËÎÏÔÖÙÛÜÇ _'-]", " ", stem_raw)
    clean_stem = re.sub(r"\s+", " ", clean_stem).strip()[:80] or "Mon livre"
    ascii_stem = unicodedata.normalize("NFKD", clean_stem).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_stem.lower()).strip("-") or f"livre-{int(time.time())}"
    if slug == "le-dieu-du-carnage":
        slug = f"le-dieu-du-carnage-{int(time.time())}"

    u_books_dir, u_pdfs_dir, u_pages_dir = get_user_dirs(safe_cid)
    cache_key = (f"u:{safe_cid}", slug)

    try:
        # Clear any stale page thumbnails if re-uploading with the same filename
        for old_png in u_pages_dir.glob(f"{slug}_*.png"):
            try:
                old_png.unlink()
            except Exception:
                pass

        pdf_path = u_pdfs_dir / f"{slug}.pdf"
        pdf_path.write_bytes(raw_bytes)

        book_data = await asyncio.to_thread(extract_generic_pdf, pdf_path, clean_stem, slug)
        book_data["author"] = "Mon PDF privé"
        book_data["is_private"] = True
    except HTTPException:
        raise
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Impossible de traiter ce PDF : {str(e)[:180]}")

    total_extracted_chars = sum(len(s.get("text", "")) for s in book_data["segments"])
    needs_browser_ocr = (
        not HAS_TESSERACT
        and book_data["num_pages"] > 0
        and (
            not book_data["segments"]
            or (total_extracted_chars < 140 and book_data["num_pages"] >= 2)
        )
    )
    if needs_browser_ocr:
        book_data["pending_ocr"] = True
        _BOOK_CACHE[cache_key] = book_data
        return {
            "id": slug,
            "title": book_data["title"],
            "num_pages": book_data["num_pages"],
            "num_segments": 0,
            "needs_client_ocr": True,
            "ocr_pages": min(book_data["num_pages"], 25),
        }

    if not book_data["segments"]:
        raise HTTPException(
            status_code=422,
            detail="Aucun texte lisible n'a été trouvé dans ce PDF (pages vides ou scan trop flou).",
        )

    out_path = u_books_dir / f"{slug}.json"
    out_path.write_text(json.dumps(book_data, ensure_ascii=False, indent=2), encoding="utf-8")
    _BOOK_CACHE[cache_key] = book_data

    return {
        "id": slug,
        "title": book_data["title"],
        "num_pages": book_data["num_pages"],
        "num_segments": book_data["num_segments"],
        "needs_client_ocr": False,
        "is_private": True,
    }


@app.post("/api/books/{book_id}/ocr-pages")
async def api_complete_client_ocr(
    book_id: str,
    payload: ClientOcrPayload,
    x_client_id: Optional[str] = Header(default=None),
):
    safe_cid = sanitize_client_id(x_client_id)
    if not safe_cid:
        raise HTTPException(status_code=400, detail="Session personnelle manquante.")
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", book_id)
    cache_key = (f"u:{safe_cid}", safe_id)
    pending = _BOOK_CACHE.get(cache_key)
    if not pending:
        raise HTTPException(status_code=404, detail="Import OCR expiré, renvoie le PDF.")

    pages_text: list[tuple[int, str]] = []
    for item in payload.pages:
        try:
            pno = int(item.get("page", 0))
            txt = str(item.get("text", "") or "").strip()
            if txt:
                pages_text.append((pno, txt))
        except Exception:
            continue

    book_data = _build_book_data_from_pages(
        pages_text,
        pending["title"],
        safe_id,
        pending["pdf_file"],
        pending["num_pages"],
    )
    book_data["author"] = "Mon PDF privé"
    book_data["is_private"] = True
    if not book_data["segments"]:
        raise HTTPException(status_code=422, detail="L'OCR n'a trouvé aucun texte lisible dans ce PDF.")

    u_books_dir, _, _ = get_user_dirs(safe_cid)
    out_path = u_books_dir / f"{safe_id}.json"
    out_path.write_text(json.dumps(book_data, ensure_ascii=False, indent=2), encoding="utf-8")
    _BOOK_CACHE[cache_key] = book_data

    return {
        "id": safe_id,
        "title": book_data["title"],
        "num_pages": book_data["num_pages"],
        "num_segments": book_data["num_segments"],
        "is_private": True,
    }


@app.post("/api/books/restore")
async def api_restore_private_book(
    book_json: str = Form(...),
    pdf_file: Optional[UploadFile] = File(default=None),
    x_client_id: Optional[str] = Header(default=None),
):
    """Silently restores a user's IndexedDB-saved private PDF to their private server space (e.g. after Render sleep/restart)."""
    safe_cid = sanitize_client_id(x_client_id)
    if not safe_cid:
        raise HTTPException(status_code=400, detail="Session personnelle manquante.")
    if len(book_json) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Livre trop volumineux.")
    try:
        book_data = json.loads(book_json)
    except Exception:
        raise HTTPException(status_code=400, detail="Données du livre invalides.")
    segments = book_data.get("segments") if isinstance(book_data, dict) else None
    if (
        not isinstance(segments, list)
        or not segments
        or not all(isinstance(seg, dict) and isinstance(seg.get("text"), str) for seg in segments)
        or not isinstance(book_data.get("title"), str)
    ):
        raise HTTPException(status_code=400, detail="Données du livre invalides.")

    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(book_data.get("id", "")))
    if not safe_id or safe_id == "le-dieu-du-carnage":
        raise HTTPException(status_code=400, detail="Identifiant de livre invalide.")

    u_books_dir, u_pdfs_dir, _ = get_user_dirs(safe_cid)
    book_data["id"] = safe_id
    book_data["is_private"] = True
    if not book_data.get("author"):
        book_data["author"] = "Mon PDF privé"

    # Never trust a file name coming from the client: the PDF is always <id>.pdf in the user's own folder
    has_stored_pdf = (u_pdfs_dir / f"{safe_id}.pdf").is_file()
    book_data["pdf_file"] = f"{safe_id}.pdf" if has_stored_pdf else None
    book_data["has_pdf"] = has_stored_pdf

    if pdf_file is not None:
        raw_pdf = await pdf_file.read()
        if raw_pdf and len(raw_pdf) <= 35 * 1024 * 1024 and b"%PDF" in raw_pdf[:1024]:
            pdf_name = f"{safe_id}.pdf"
            (u_pdfs_dir / pdf_name).write_bytes(raw_pdf)
            book_data["pdf_file"] = pdf_name
            book_data["has_pdf"] = True

    out_path = u_books_dir / f"{safe_id}.json"
    out_path.write_text(json.dumps(book_data, ensure_ascii=False), encoding="utf-8")
    _BOOK_CACHE[(f"u:{safe_cid}", safe_id)] = book_data
    return {"ok": True, "id": safe_id}


@app.delete("/api/books/{book_id}")
async def api_delete_private_book(
    book_id: str,
    x_client_id: Optional[str] = Header(default=None),
):
    """Deletes ONLY from this user's private space (never affects shared books or other users)."""
    safe_cid = sanitize_client_id(x_client_id)
    if not safe_cid:
        raise HTTPException(status_code=400, detail="Session personnelle manquante.")
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", book_id)
    if not safe_id or safe_id == "le-dieu-du-carnage":
        raise HTTPException(status_code=403, detail="Ce livre intégré ne peut pas être supprimé.")

    _BOOK_CACHE.pop((f"u:{safe_cid}", safe_id), None)
    u_books_dir, u_pdfs_dir, u_pages_dir = get_user_dirs(safe_cid)
    for p in (u_books_dir / f"{safe_id}.json", u_pdfs_dir / f"{safe_id}.pdf"):
        try:
            if p.exists():
                p.unlink()
        except Exception:
            pass
    for png in u_pages_dir.glob(f"{safe_id}_*.png"):
        try:
            png.unlink()
        except Exception:
            pass
    return {"ok": True, "deleted": safe_id}


# ===== Literary & Conversational AI Brain ("Parler à Hana") =====


class ChatRequest(BaseModel):
    book_id: str
    message: str
    current_page: int = 1
    current_text: str = ""
    char_name: str = "Hana"
    history: list[dict] = []


STOPWORDS_FR = {
    "le", "la", "les", "un", "une", "des", "du", "de", "d", "l", "et", "ou", "est", "sont",
    "dans", "sur", "pour", "par", "avec", "sans", "que", "qui", "quoi", "quel", "quelle",
    "quels", "quelles", "comment", "pourquoi", "ce", "cet", "cette", "ces", "mon", "ma", "mes",
    "ton", "ta", "tes", "son", "sa", "ses", "nous", "vous", "ils", "elles", "je", "tu", "il",
    "elle", "on", "me", "te", "se", "ne", "pas", "plus", "moins", "tres", "bien", "fait",
    "peux", "peut", "moi", "toi", "lui", "leur", "leurs", "tout", "tous", "toute", "toutes",
    "etre", "avoir", "faire", "dire", "explique", "donne", "parle", "piece", "livre", "oeuvre",
    "aussi", "mais", "donc", "alors", "comme", "quand", "elle", "ils", "cest", "jai", "quil",
    "vraiment", "genre", "truc", "chose", "savoir", "veux", "voudrais", "dis", "raconte",
}


def norm_fr(text: str) -> str:
    """Lowercase, strip accents, normalize casual SMS/French abbreviations & punctuation."""
    s = unicodedata.normalize("NFD", (text or "").lower())
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = re.sub(r"['’`]", " ", s)
    s = re.sub(r"[^a-z0-9\s?!]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Expand common French casual / SMS shortcuts
    replacements = [
        (r"\bpk\b|\bpkoi\b|\bpourkoi\b", "pourquoi"),
        (r"\bcv\b|\bsava\b|\bcava\b", "ca va"),
        (r"\bcc\b", "coucou"),
        (r"\bbjr\b", "bonjour"),
        (r"\bbsr\b", "bonsoir"),
        (r"\bslt\b", "salut"),
        (r"\bjsp\b|\bj sais pas\b", "je ne sais pas"),
        (r"\bt es\b", "tu es"),
        (r"\bt ki\b|\btu es ki\b", "qui es tu"),
        (r"\bc ki\b|\bc est ki\b", "c est qui"),
        (r"\bc koi\b|\bc est koi\b|\bkoi\b", "quoi"),
        (r"\bbcp\b", "beaucoup"),
        (r"\bstp\b|\bsvp\b", "s il te plait"),
        (r"\bpersos?\b", "personnage"),
        (r"\bveronik\b|\bvero\b", "veronique"),
        (r"\banete\b|\bannete\b", "annette"),
        (r"\bferdinan\b", "ferdinand"),
        (r"\bhamstere?\b|\bgrignotte\b", "hamster grignote"),
        (r"\bresumer\b|\bresumes\b", "resume"),
        (r"\bexaman\b|\bexamens\b|\bexams?\b|\bcontrole\b|\binterro\b|\bbac\b|\bepreuve\b", "examen"),
        (r"\bdiss?ert\b", "dissertation"),
    ]
    for pat, rep in replacements:
        s = re.sub(pat, rep, s)
    return re.sub(r"\s+", " ", s).strip()


def has_word(q_norm: str, words: list[str]) -> bool:
    for w in words:
        if re.search(rf"\b{re.escape(w)}\b", q_norm):
            return True
    return False


def has_any(q_norm: str, phrases: list[str]) -> bool:
    for p in phrases:
        if " " in p:
            if p in q_norm:
                return True
        else:
            if re.search(rf"\b{re.escape(p)}", q_norm):
                return True
    return False


def tokenize_fr(text: str):
    q = norm_fr(text)
    words = re.findall(r"[a-z0-9]{3,}", q)
    return [w for w in words if w not in STOPWORDS_FR]


def search_passages(book: dict, query: str, top_k: int = 3):
    q_tokens = set(tokenize_fr(query))
    if not q_tokens:
        return []
    scored = []
    # Search reference corpus first (analyses & summary)
    for item in book.get("reference_corpus", []):
        txt = item["text"]
        low = norm_fr(txt)
        hits = sum(2.5 if re.search(rf"\b{re.escape(tok[:6])}", low) else 0 for tok in q_tokens)
        if hits > 0:
            scored.append((hits + 0.6, item["source"], txt))
    # Search play segments
    for seg in book.get("segments", []):
        low = norm_fr(seg["text"])
        hits = sum(2.0 if re.search(rf"\b{re.escape(tok[:6])}", low) else 0 for tok in q_tokens)
        if hits > 0:
            lbl = f"Page {seg['page']}" + (f" ({seg['speaker']})" if seg.get("speaker") else "")
            scored.append((hits, lbl, seg["text"]))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[:top_k]


def _call_optional_llm_chat(req: ChatRequest, book: dict) -> Optional[tuple[str, str, str]]:
    """Optional real LLM brain if GEMINI_API_KEY, GROQ_API_KEY, or OPENAI_API_KEY is configured in environment."""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not (gemini_key or groq_key or openai_key):
        return None

    hits = search_passages(book, req.message, top_k=2)
    ctx_snippets = "\n".join(f"- [{src}] {re.sub(r'\\s+', ' ', txt).strip()[:280]}" for _, src, txt in hits)
    overview = book.get("study", {}).get("overview", {})
    pitch = overview.get("pitch", "")

    sys_prompt = (
        f"Tu es {req.char_name}, une compagne d'anime 3D super mignonne, chaleureuse, intelligente et bienveillante "
        f"(style Itsuki Nakano : sérieuse pour les études mais douce, encourageante et naturelle). "
        f"Tu aides l'utilisateur en français à comprendre et réviser le livre « {book['title']} » ({book.get('author', '')}). "
        f"Page actuelle : {req.current_page}. Résumé rapide : {pitch}. "
        f"Extraits pertinents :\n{ctx_snippets}\n"
        f"Règles : réponds en français naturel (3 à 6 phrases max, clair, simple, chaleureux, jamais robotique). "
        f"Si l'utilisateur discute normalement (salut, ça va, blague, stress), réponds-lui naturellement avec ton caractère doux d'héroïne d'anime !"
    )

    hist_msgs = []
    for h in (req.history or [])[-6:]:
        role = "assistant" if h.get("role") == "hana" else "user"
        txt = str(h.get("text") or "").strip()[:400]
        if txt:
            hist_msgs.append({"role": role, "content": txt})
    hist_msgs.append({"role": "user", "content": req.message.strip()})

    try:
        if groq_key or openai_key:
            url = "https://api.groq.com/openai/v1/chat/completions" if groq_key else "https://api.openai.com/v1/chat/completions"
            model = "llama-3.3-70b-versatile" if groq_key else "gpt-4o-mini"
            key = groq_key or openai_key
            payload = json.dumps({
                "model": model,
                "messages": [{"role": "system", "content": sys_prompt}, *hist_msgs],
                "max_tokens": 340,
                "temperature": 0.7,
            }).encode("utf-8")
            http_req = urllib.request.Request(
                url, data=payload,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(http_req, timeout=14) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            reply = data["choices"][0]["message"]["content"].strip()
        else:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={gemini_key}"
            contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]} for m in hist_msgs]
            payload = json.dumps({
                "system_instruction": {"parts": [{"text": sys_prompt}]},
                "contents": contents,
                "generationConfig": {"maxOutputTokens": 340, "temperature": 0.7},
            }).encode("utf-8")
            http_req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(http_req, timeout=14) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            reply = data["candidates"][0]["content"]["parts"][0]["text"].strip()

        spoken = re.sub(r"[*_`#>•]+", "", reply)
        spoken = re.sub(r"\s+", " ", spoken).strip()[:480]
        return reply, spoken, "happy"
    except Exception:
        return None


CHAT_QUIZ_BANK = [
    {
        "q": "Quel objet symbolique Annette noie-t-elle dans le vase de fleurs ?",
        "ans": ["portable", "telephone", "tel", "mobile", "iphone", "b"],
        "opts": "A) Les clés de Michel  ·  B) Le téléphone portable d'Alain  ·  C) Le livre de Kokoschka",
        "ok": "Bravo !! C'est bien le **téléphone portable d'Alain** ! Comme il y passe sa vie pour son travail, le noyer dans le vase le détruit complètement.",
        "fix": "Presque ! C'était **B) Le téléphone portable d'Alain**. Comme Alain est totalement accro à son travail, cet acte d'Annette le fait s'effondrer !",
    },
    {
        "q": "Comment s'appelle le hamster de Camille que Michel a abandonné dehors ?",
        "ans": ["grignote", "grignotte", "a"],
        "opts": "A) Grignote  ·  B) Noisette  ·  C) Caramel",
        "ok": "Exactement, **Grignote** ! Et retiens pour l'examen : c'est une métaphore de l'être humain, « ni sauvage ni domestique » !",
        "fix": "C'était **A) Grignote** ! Retiens bien ce nom pour l'examen : Michel dit qu'il est « ni sauvage ni domestique », exactement comme les adultes de la pièce.",
    },
    {
        "q": "Quel événement déclenche la chute des masques et la fin de la politesse ?",
        "ans": ["vomi", "vomit", "vomissement", "kokoschka", "malade", "c"],
        "opts": "A) Michel casse une chaise  ·  B) Alain claque la porte  ·  C) Annette vomit sur les livres d'art",
        "ok": "20/20 ! Le **vomissement d'Annette** sur le catalogue de Kokoschka fait exploser la fausse politesse de Véronique !",
        "fix": "C'était **C) Annette vomit sur les livres d'art** ! C'est le vrai point de bascule de la pièce : Véronique se soucie plus de son livre que d'Annette.",
    },
    {
        "q": "Qui prononce la célèbre phrase « Je crois au dieu du carnage » ?",
        "ans": ["alain", "reille", "pere de ferdinand", "b"],
        "opts": "A) Véronique  ·  B) Alain  ·  C) Michel",
        "ok": "Super bien joué ! C'est **Alain Reille**, l'avocat cynique, qui formule la thèse qui donne son titre à la pièce !",
        "fix": "C'était **B) Alain Reille** ! C'est lui qui affirme que la violence primitive gouverne l'humanité depuis toujours.",
    },
    {
        "q": "Pourquoi les deux couples se réunissent-ils au tout début de la pièce ?",
        "ans": ["dent", "dents", "baton", "bagarre", "frappe", "bruno", "ferdinand", "a"],
        "opts": "A) Ferdinand a cassé deux dents à Bruno avec un bâton  ·  B) Un problème de voisinage  ·  C) Un dîner d'anniversaire",
        "ok": "Parfait ! **Ferdinand Reille** a frappé **Bruno Houllié** au square avec un bâton et lui a cassé deux incisives !",
        "fix": "C'était **A) Ferdinand a cassé deux dents à Bruno avec un bâton** au square de l'Aspirant-Dunant !",
    },
]


def _last_hana_message(history: list) -> str:
    for item in reversed(history or []):
        if item.get("role") == "hana":
            return str(item.get("text") or "")
    return ""


def answer_le_dieu_du_carnage(msg: str, book: dict, current_page: int, current_text: str, char_name: str, history: list = None):
    q = norm_fr(msg)
    last_bot = _last_hana_message(history or [])
    last_bot_norm = norm_fr(last_bot)

    # 0. Check if user is answering an interactive chat quiz question!
    if "defi examen" in last_bot_norm:
        for idx, item in enumerate(CHAT_QUIZ_BANK):
            if norm_fr(item["q"])[:28] in last_bot_norm:
                is_skip = has_any(q, ["sais pas", "passe", "reponse", "donne", "suivant", "j abandonne"])
                is_right = (not is_skip) and any(re.search(rf"\b{re.escape(a)}\b", q) for a in item["ans"])
                if is_right:
                    r = f"✅ {item['ok']}\n\nTu veux une autre question ? Dis-moi **« encore »** !"
                    spoken = re.sub(r"[*_]+", "", item["ok"]) + " Tu veux une autre question ?"
                    return r, spoken, "happy"
                elif is_skip or len(q.split()) <= 10:
                    r = f"💡 {item['fix']}\n\nOn tente la suivante ? Écris **« encore »** !"
                    spoken = re.sub(r"[*_]+", "", item["fix"]) + " On passe à la suivante ?"
                    return r, spoken, "surprised"

    # 1. Interactive Oral Quiz in Chat ("interroge-moi", "pose-moi une question", "encore" after quiz)
    wants_quiz = has_any(q, ["interroge", "pose moi une question", "teste moi", "fais moi un quiz", "question d examen", "entraine moi"])
    if not wants_quiz and ("tu veux une autre question" in last_bot_norm or "tente la suivante" in last_bot_norm):
        if has_any(q, ["oui", "encore", "vas y", "go", "ok", "suivante", "d accord", "ouais"]):
            wants_quiz = True
    if wants_quiz:
        # Find the last quiz question asked anywhere in recent history so "encore" always advances!
        next_q = CHAT_QUIZ_BANK[0]
        for h_item in reversed(history or []):
            if h_item.get("role") == "hana":
                h_norm = norm_fr(str(h_item.get("text") or ""))
                if "defi examen" in h_norm:
                    for idx, item in enumerate(CHAT_QUIZ_BANK):
                        if norm_fr(item["q"])[:28] in h_norm:
                            next_q = CHAT_QUIZ_BANK[(idx + 1) % len(CHAT_QUIZ_BANK)]
                            break
                    break
        r = f"🎯 **Défi examen** : {next_q['q']}\n\n{next_q['opts']}\n\n*(Réponds simplement A, B, C ou avec tes propres mots !)*"
        spoken = f"Défi examen ! {next_q['q']} {next_q['opts'].replace('·', ',')}"
        return r, spoken, "happy"

    # 2. Natural Conversational Replies (Greetings, How are you, Identity, Thanks, Compliments, Stress, Bye)
    if has_any(q, ["ca va", "tu vas bien", "comment vas tu", "comment tu vas", "la forme", "quoi de neuf"]):
        r = f"Je vais super bien, merci de demander ! 🌸 Et toi, comment tu te sens ? Si tu veux, on peut réviser **Le Dieu du carnage** ensemble, faire un petit résumé ultra-simple, ou je peux même t'interroger comme pour un vrai examen !"
        spoken = "Je vais super bien, merci de demander ! Et toi, comment tu te sens ? Si tu veux, on peut réviser Le Dieu du carnage ensemble, faire un résumé ultra simple, ou je peux t'interroger pour ton examen !"
        return r, spoken, "happy"

    if has_any(q, ["qui es tu", "comment tu t appelles", "ton prenom", "ton nom", "presente toi", "tu es qui", "tu fais quoi", "tu sers a quoi"]):
        r = f"Je suis **{char_name}**, ta compagne d'anime 3D ! 🌸 Je peux te lire les fiches du **Dieu du carnage** (ou n'importe quel PDF que tu importes), t'expliquer n'importe quel personnage ou symbole super simplement, et même t'interroger pour que tu cartonnes à ton examen !"
        spoken = f"Je suis {char_name}, ta compagne d'anime en 3D ! Je peux te lire les fiches du Dieu du carnage à voix haute, t'expliquer les personnages et les symboles super simplement, et t'interroger pour que tu réussisses ton examen !"
        return r, spoken, "happy"

    if has_any(q, ["merci", "trop mignonne", "tu es mignonne", "je t aime", "tu es geniale", "tu es super", "bravo", "trop forte", "trop bien", "j adore", "stylee", "trop belle"]):
        r = f"Aww merci beaucoup, ça me fait trop plaisir ! 🌸✨ Je suis toujours là pour t'aider. Tu veux qu'on continue à réviser ou tu as une autre question sur le livre ?"
        spoken = "Oh merci beaucoup, ça me fait trop plaisir ! Je suis toujours là pour t'aider. Tu veux qu'on continue ou tu as une autre question ?"
        return r, spoken, "happy"

    if has_any(q, ["au revoir", "a plus", "bonne nuit", "a demain", "ciao", "bye"]):
        r = f"À très vite ! Repose-toi bien 🌸 Tu vas tout déchirer à ton examen, j'ai confiance en toi !"
        spoken = "À très vite ! Repose-toi bien, tu vas tout déchirer, j'ai confiance en toi !"
        return r, spoken, "happy"

    if has_any(q, ["je comprends rien", "j ai rien compris", "c est trop dur", "difficile", "complique", "j ai peur", "stresse", "examen demain", "controle demain", "comment reviser", "aide moi", "perdu", "nulle", "nul"]):
        r = (
            "Respire, pas de panique ! 🌸 Tu vas y arriver, ce livre est en fait **super simple** quand on connaît les 3 trucs essentiels :\n\n"
            "1. **L'histoire en 1 phrase** : Deux couples de parents très polis se réunissent à cause d'une bagarre entre leurs fils, mais finissent par s'insulter, vomir et tout casser comme des gamins !\n"
            "2. **La grande idée d'examen** : La civilisation et la politesse ne sont qu'un **vernis fragile** qui cache le « dieu du carnage » (la violence primitive en chacun de nous).\n"
            "3. **Les 3 symboles en or à placer** : le **hamster Grignote**, le **vomi sur le livre de Kokoschka** et le **portable noyé d'Alain**.\n\n"
            "Dis-moi **« interroge-moi »** si tu veux qu'on s'entraîne avec des questions faciles !"
        )
        spoken = "Respire, pas de panique ! Ce livre est en fait super simple ! En une phrase : deux couples de parents très polis se réunissent pour une bagarre d'enfants, mais finissent pires que leurs gamins. L'idée clé pour l'examen, c'est que la politesse n'est qu'un vernis fragile qui cache notre violence primitive. Et si tu veux t'entraîner doucement, dis-moi simplement : interroge-moi !"
        return r, spoken, "happy"

    if re.match(r"^(salut|coucou|bonjour|bonsoir|hey|hello|yo|wesh)(\s+(hana|yumi|aiko|toi|miss|la))?[\s!?]*$", q):
        r = f"Coucou ! Je suis **{char_name}** 🌸 Contente de te parler ! Pose-moi n'importe quelle question sur **Le Dieu du carnage** (résumé, personnages, pourquoi Annette vomit, le hamster, un plan d'examen) ou écris **« interroge-moi »** pour t'entraîner !"
        spoken = f"Coucou ! Je suis {char_name}, trop contente de te parler ! Pose-moi n'importe quelle question sur Le Dieu du carnage, ou dis-moi interroge-moi pour t'entraîner !"
        return r, spoken, "happy"

    if has_any(q, ["flemme", "motive", "fatigue", "marre", "pas envie", "courage", "decourage"]):
        r = (
            "Eh oh ! On ne lâche rien maintenant ! 💪🌸 Je sais que réviser c'est fatigant, alors on fait un mini-pacte :\n\n"
            "• Juste **2 minutes** ensemble maintenant — dis-moi **« interroge-moi »** pour 3 mini-questions faciles !\n"
            "• Ou appuie sur **🎵 Lo-Fi** et laisse-moi te lire une page tranquillement pendant que tu te détends.\n\n"
            "Tu vas voir, après 2 minutes c'est déjà plié et tu seras super fier de toi !"
        )
        spoken = "Eh oh ! On ne lâche rien ! Je sais que réviser c'est fatigant, alors on fait un petit pacte : juste deux minutes ensemble ! Mets la musique Lo-Fi, laisse-moi te lire tranquillement, ou dis-moi interroge-moi pour trois questions rapides !"
        return r, spoken, "happy"

    if has_any(q, ["blague", "drole", "rigole", "fais moi rire"]):
        r = "Tu veux une blague spéciale *Le Dieu du carnage* ? 😆\n\nQu'est-ce qui a survécu à un dîner chez les Houllié sans perdre son calme ? **Ni les tulipes, ni le livre de Kokoschka, ni le portable d'Alain… uniquement Grignote le hamster dans le caniveau !** 🐹✨"
        spoken = "Tu veux une blague spéciale Le Dieu du carnage ? Qu'est-ce qui a survécu chez les Houllié sans perdre son calme ? Ni les tulipes, ni le portable d'Alain, uniquement Grignote le hamster ! Bon allez, on retourne réviser !"
        return r, spoken, "happy"

    if has_any(q, ["qui a raison", "qui a tort", "le plus mechant", "plus mechant", "pire personnage", "qui est le pire", "qui gagne"]):
        r = (
            "Excellente question de dissertation ! 🎯 La réponse de Yasmina Reza est brillante : **personne n'a raison, et les 4 personnages finissent perdants !**\n\n"
            "• **Véronique** croit défendre le Bien, mais devient la plus violente et hypocrite.\n"
            "• **Alain** a raison sur un point (il démasque l'hypocrisie), mais il est froid, égoïste et lâche pour son scandale pharmaceutique.\n"
            "• **Michel** est sympa en surface, mais lâche avec le hamster.\n"
            "• **Annette** semble la victime au début, puis détruit le portable et massacre les tulipes.\n\n"
            "En copie, écris que **chacun incarne tour à tour le « dieu du carnage »** : il n'y a ni héros ni coupable unique !"
        )
        spoken = "Super question d'examen ! Chez Yasmina Reza, personne n'a vraiment raison et les quatre finissent perdants. Véronique est hypocrite, Alain est cynique et égoïste, Michel est lâche avec le hamster, et Annette finit par tout casser ! En copie, retiens que chacun devient tour à tour le dieu du carnage."
        return r, spoken, "happy"

    if has_any(q, ["introduction", "intro", "accroche", "comment commencer ma copie", "comment avoir 20", "fiche de revision", "conseil examen"]):
        r = (
            "Voici une **introduction prête à recopier** pour cartonner à ton examen (18–20/20) ! ✍️\n\n"
            "• **Accroche** : En 2007, Yasmina Reza publie *Le Dieu du carnage*, une comédie grinçante à huis clos devenue un succès mondial (adaptée par Polanski en 2011).\n"
            "• **Présentation** : Deux couples de parents bourgeois, les Houllié et les Reille, se réunissent pour régler pacifiquement une bagarre entre leurs fils de onze ans — mais la politesse explose en chaos.\n"
            "• **Problématique** : *Comment Yasmina Reza montre-t-elle que la civilisation et le langage policé ne sont qu'un vernis fragile face à la sauvagerie humaine ?*\n\n"
            "Tu veux aussi une **conclusion** ou un **plan complet** ?"
        )
        spoken = "Voici une introduction béton pour ton examen ! Commence par présenter Yasmina Reza et sa pièce de 2007, explique en une phrase que deux couples bourgeois se réunissent poliment pour leurs fils avant de sombrer dans le chaos, puis pose la problématique : comment la pièce montre-t-elle que la civilisation n'est qu'un vernis fragile face à notre sauvagerie ?"
        return r, spoken, "happy"

    if has_any(q, ["bourgeois", "bourgeoisie", "satire", "social", "parent", "education", "ironie", "absurde"]):
        r = (
            "La **satire de la bourgeoisie** et de la **parentalité moderne** est au cœur de l'ironie de la pièce !\n\n"
            "• **L'ironie** : Les Houllié et les Reille représentent l'élite urbaine cultivée (livres d'art, Darfour, clafoutis bio, avocat d'affaires), censée donner l'exemple à ses enfants.\n"
            "• **L'absurde** : Ils se réunissent pour punir un coup de bâton entre gamins de 11 ans… et finissent par s'insulter, frapper leur conjoint et saccager le salon !\n"
            "• **Idée clé en copie** : Yasmina Reza montre que **le statut social et la culture n'empêchent ni l'immaturité ni la violence**."
        )
        spoken = "La satire de la bourgeoisie est géniale à analyser ! Les deux couples incarnent l'élite cultivée censée montrer l'exemple, mais ils se conduisent pire que leurs gamins de onze ans. Yasmina Reza prouve avec ironie que la culture et l'argent ne protègent pas de l'immaturité !"
        return r, spoken, "happy"

    # 3. Follow-up awareness ("plus simple", "oui", "en bref", "et ensuite", "et son mari/femme")
    if len(q.split()) <= 5 and has_any(q, ["plus simple", "simplifie", "j ai pas compris", "pas compris", "en 1 phrase"]):
        if "veronique" in last_bot_norm:
            r = "En ultra-simple : **Véronique** fait la morale à tout le monde en jouant la femme cultivée et gentille, mais au fond c'est la plus agressive — elle frappe même son mari ! C'est le symbole de l'**hypocrisie**."
            return r, re.sub(r"[*_]+", "", r), "happy"
        if "alain" in last_bot_norm:
            r = "En ultra-simple : **Alain** est un avocat cynique scotché à son téléphone. Il se fout de la politesse et dit que l'humain est sauvage — mais quand sa femme noie son portable, il craque comme un gamin !"
            return r, re.sub(r"[*_]+", "", r), "happy"
        if "annette" in last_bot_norm:
            r = "En ultra-simple : **Annette** est toute douce et polie au début, mais elle étouffe de colère contre son mari. Son stress explose : elle vomit sur les livres d'art, noie le portable d'Alain et massacre les tulipes !"
            return r, re.sub(r"[*_]+", "", r), "happy"
        if "michel" in last_bot_norm:
            r = "En ultra-simple : **Michel** joue le gentil mari accueillant au début, mais quand le secret du hamster abandonné éclate et qu'il boit du rhum, il se rebelle contre sa femme et avoue qu'il est un « vrai rustre » !"
            return r, re.sub(r"[*_]+", "", r), "happy"
        if "hamster" in last_bot_norm or "grignote" in last_bot_norm:
            r = "En ultra-simple : le **hamster Grignote**, c'est **nous** ! Michel dit qu'il est « ni sauvage ni domestique » — exactement comme les 4 adultes qui jouent aux gens civilisés avant de redevenir sauvages."
            return r, re.sub(r"[*_]+", "", r), "happy"
        r = "En 1 seule phrase super simple : **4 adultes riches et polis se réunissent pour régler une bagarre de leurs enfants de 11 ans, mais finissent par s'insulter, vomir et tout casser — preuve que la civilisation est un masque fragile !**"
        return r, re.sub(r"[*_]+", "", r), "happy"

    if len(q.split()) <= 5 and has_any(q, ["son mari", "son epoux"]):
        if "veronique" in last_bot_norm:
            q = "michel"
        elif "annette" in last_bot_norm:
            q = "alain"
    elif len(q.split()) <= 5 and has_any(q, ["sa femme", "son epouse"]):
        if "michel" in last_bot_norm:
            q = "veronique"
        elif "alain" in last_bot_norm:
            q = "annette"

    # 4. Specific Page Lookup (e.g. "page 25", "p 42", "explique la page 12")
    m_page = re.search(r"\b(?:page|p)\s*(\d{1,2})\b", q)
    if m_page:
        pnum = int(m_page.group(1))
        page_segs = [s for s in book.get("segments", []) if s.get("page") == pnum]
        if page_segs:
            phase = page_segs[0].get("phase", "")
            speakers = list(dict.fromkeys(s["speaker"] for s in page_segs if s.get("speaker")))
            preview = " ".join(f"{s['speaker'] + ' : ' if s.get('speaker') else ''}{s['text']}" for s in page_segs[:3])[:320]
            r = (
                f"À la **page {pnum}**" + (f" (*{phase}*)" if phase else "") + " :\n\n"
                + (f"• **Personnages qui parlent** : {', '.join(speakers)}\n" if speakers else "")
                + f"• **Extrait** : « {preview}… »\n\n"
                + "Tu veux que je t'analyse une réplique précise de cette page ?"
            )
            spoken = f"À la page {pnum}, nous sommes dans {phase or 'la pièce'}. Voici le début de la scène : {preview[:220]}"
            return r, spoken, "relaxed"
        if book.get("text_included") is False:
            r = (
                f"Le texte de la pièce n'est pas inclus ici, car il est protégé par le droit d'auteur : je ne peux pas citer la **page {pnum}**.\n\n"
                "Ajoute ton propre PDF pour que je le lise, ou décris-moi la scène et je t'aide à l'analyser !"
            )
            spoken = f"Le texte de la pièce n'est pas inclus ici, je ne peux donc pas citer la page {pnum}. Ajoute ton propre PDF, ou décris-moi la scène et je t'aide à l'analyser !"
            return r, spoken, "relaxed"

    # 5. Author & Context (Yasmina Reza, publication date, Polanski film Carnage)
    if has_any(q, ["yasmina", "reza", "auteur", "auteure", "ecrivain", "qui a ecrit", "date de publication", "quelle annee", "quand a ete ecrit", "quand est sorti", "polanski", "film", "cinema", "publie"]):
        r = (
            "**Yasmina Reza** (née en 1959) est l'une des dramaturges françaises les plus jouées au monde !\n\n"
            "• **La pièce** : *Le Dieu du carnage* est parue fin **2006 / 2007** (créée à Zurich en 2006 puis à Paris en 2008 avec Isabelle Huppert).\n"
            "• **Succès** : Traduite dans plus de 35 langues, récompensée aux Tony Awards et Laurence Olivier Awards.\n"
            "• **Adaptation au cinéma** : Roman Polanski l'a adaptée en 2011 sous le titre ***Carnage*** (avec Jodie Foster, Kate Winslet, Christoph Waltz et John C. Reilly).\n"
            "• **Son style** : Un « théâtre de dérapage » qui mêle humour féroce et satire de la bourgeoisie."
        )
        spoken = "Le Dieu du carnage a été écrit par Yasmina Reza en 2007. C'est un immense succès mondial, adapté au cinéma en 2011 par Roman Polanski sous le titre Carnage. Son style, c'est le théâtre de dérapage : ça commence très poli et ça part complètement en vrille !"
        return r, spoken, "happy"

    # 6. Summary / Résumé (checked before title so "résume le dieu du carnage" gives the summary!)
    if has_any(q, ["resume", "histoire", "intrigue", "de quoi parle", "en 30 secondes", "en 30s", "en bref", "raconte", "essentiel", "synopsis"]):
        r = (
            "Voici le résumé **ultra-simple** de **Le Dieu du carnage** (Yasmina Reza, 2007) :\n\n"
            "1. **Le départ** : Ferdinand Reille (11 ans) a cassé deux dents à Bruno Houllié avec un bâton au square.\n"
            "2. **La fausse politesse** : Leurs parents (**Véronique & Michel Houllié** et **Annette & Alain Reille**) se réunissent dans le salon des Houllié pour régler ça poliment avec du clafoutis et du café.\n"
            "3. **Le déclic** : Stressée par l'hypocrisie générale, **Annette vomit** sur les livres d'art de Véronique (dont le catalogue de Kokoschka) ! Les masques tombent.\n"
            "4. **L'escalade** : Le rhum coule, le secret du **hamster Grignote** abandonné par Michel éclate, et les alliances tournent : couples opposés, époux qui s'insultent, puis guerre des sexes.\n"
            "5. **Le chaos final** : Véronique frappe Michel et vide le sac d'Annette ; Annette noie le portable d'Alain dans le vase et décapite les tulipes. Les adultes finissent plus immatures que leurs enfants !"
        )
        spoken = "Voici le résumé ultra simple ! Ferdinand, onze ans, a cassé deux dents à Bruno avec un bâton. Leurs parents, les Houllié et les Reille, se réunissent très poliment dans un salon pour régler ça. Mais les piques s'enchaînent jusqu'au moment clé où Annette vomit sur les livres d'art de Véronique ! Avec le rhum et le secret du hamster abandonné par Michel, tout part en vrille : coups, sac vidé, portable noyé dans le vase et tulipes décapitées. En bref : sous la politesse bourgeoise, les adultes sont pires que leurs enfants !"
        return r, spoken, "happy"

    # 7. Beginning / Cause / Children (Bruno, Ferdinand, Camille, bagarre, dents, bâton, armé vs muni)
    if has_any(q, ["bruno", "ferdinand", "enfant", "enfants", "fils", "bagarre", "disput", "baton", "dent", "dents", "square", "arme", "muni", "debut", "commence", "pourquoi ils se rencontrent", "cause", "probleme"]):
        r = (
            "Tout part d'une bagarre d'enfants de **11 ans** (qu'on ne voit **jamais sur scène** !) :\n\n"
            "• **L'incident** : Au square de l'Aspirant-Dunant, **Ferdinand Reille** a frappé **Bruno Houllié** au visage avec un bâton et lui a cassé **deux incisives**.\n"
            "• **Le premier accrochage (« armé » vs « muni »)** : Dès la page 8, Véronique rédige une déclaration d'assurance en écrivant que Ferdinand était « *armé* » d'un bâton. Alain trouve le mot trop accusateur et obtient qu'on le remplace par « *muni* ».\n"
            "• **Et Camille ?** C'est la petite sœur de Bruno (9 ans), propriétaire du hamster Grignote abandonné par son père Michel !\n"
            "• **Idée clé d'examen** : Les enfants absents servent de **prétexte** — très vite, les 4 adultes oublient complètement leurs fils et se montrent encore plus immatures qu'eux !"
        )
        spoken = "Tout commence au square : Ferdinand Reille, onze ans, a cassé deux dents à Bruno Houllié avec un bâton. Leurs parents se réunissent pour remplir la déclaration d'assurance, et déjà ils se disputent sur un mot : Véronique veut écrire armé d'un bâton, Alain préfère muni d'un bâton ! Très vite, ils oublient complètement les enfants et deviennent pires qu'eux !"
        return r, spoken, "happy"

    # 8. Title / Dieu du carnage / Freud / Civilisation / Violence / Politesse
    if has_any(q, ["titre", "civilisation", "sauvage", "sauvagerie", "violence", "politesse", "vernis", "freud", "morale", "hypocrisie", "message", "these", "c est quoi le dieu du carnage", "qui est le dieu du carnage", "pourquoi le dieu du carnage", "signifie le dieu du carnage"]):
        r = (
            "C'est **le cœur absolu de la pièce** (et le meilleur sujet d'examen !) :\n\n"
            "• **La citation du titre** : Alain déclare « *Je crois au dieu du carnage. C'est le seul qui gouverne, sans partage, depuis la nuit des temps.* »\n"
            "• **La thèse de Yasmina Reza** : La **politesse** et les valeurs occidentales (l'art, la tolérance, le dialogue) ne sont qu'un **vernis fragile**. Dès que les nerfs craquent, la pulsion primitive de violence reprend le dessus — exactement comme dans *Malaise dans la civilisation* de **Freud**.\n"
            "• **L'ironie** : Tour à tour, les quatre adultes deviennent chacun un « dieu du carnage », prouvant que « *la morale s'arrête là où les nerfs commencent* » !"
        )
        spoken = "C'est l'idée centrale de toute la pièce ! Alain affirme croire au dieu du carnage, la violence primitive qui gouverne les humains depuis toujours. Yasmina Reza montre que la politesse et la culture ne sont qu'un vernis fragile : dès que les nerfs craquent, les quatre adultes deviennent sauvages. Comme le dit l'auteure, la morale s'arrête là où les nerfs commencent !"
        return r, spoken, "happy"

    # 9. Why Annette vomits specifically!
    if has_any(q, ["vomi", "vomit", "vomissement", "malade", "nausee", "estomac", "kokoschka"]):
        r = (
            "Le **vomissement d'Annette** (au milieu de la pièce) est le **tournant dramatique majeur** !\n\n"
            "• **Pourquoi elle vomit** : Elle accumule depuis le début le stress des reproches de Véronique, le mépris de son mari Alain scotché à son téléphone, et le clafoutis qu'elle a mangé par pure politesse. Son corps dit tout haut ce qu'elle n'osait pas dire !\n"
            "• **Pourquoi sur le catalogue de Kokoschka ?** C'est un symbole génial : le **corps animal (le vomi)** souille la **haute culture (les livres d'art)**.\n"
            "• **La conséquence** : Véronique s'inquiète plus de son livre sali que de son invitée malade — son masque de bienveillance tombe définitivement !"
        )
        spoken = "Le vomissement d'Annette est le vrai tournant de la pièce ! Étouffée par les reproches de Véronique et l'indifférence de son mari Alain au téléphone, son stress explose physiquement sur les livres d'art de Véronique. Symboliquement, c'est la nature brute qui détruit la haute culture, et ça révèle tout l'égoïsme caché de Véronique !"
        return r, spoken, "surprised"

    # 10. Hamster / Grignote
    if has_any(q, ["hamster", "grignote", "camille", "rongeur", "animal", "caniveau"]):
        r = (
            "Le hamster **Grignote** (l'animal de Camille, la fille des Houllié) est l'un des **meilleurs symboles à citer à l'examen** !\n\n"
            "• **Ce qui s'est passé** : Agacé par son bruit la nuit, **Michel** l'a abandonné dehors dans le caniveau en prétendant lui offrir « la liberté ».\n"
            "• **Sa signification profonde** : Michel dit que c'est un animal **« ni sauvage ni domestique »**, et Véronique dit à sa fille qu'elle **« est omnivore comme nous »**.\n"
            "• **Idée clé en copie** : Grignote est une **métaphore de l'être humain** : civilisé et « domestiqué » en apparence, mais toujours habité par une part sauvage. La toute fin (« *cette bête festoie à l'heure qu'il est* ») montre que la sauvagerie survit alors que la civilité humaine vient de s'effondrer !"
        )
        spoken = "Le hamster Grignote est un symbole en or pour ton examen ! Michel l'a abandonné dehors dans le caniveau parce qu'il faisait trop de bruit la nuit. Symboliquement, c'est un animal ni sauvage ni domestique, et Véronique dit même qu'il est omnivore comme nous : c'est donc une métaphore de l'être humain ! Civilisé en apparence, mais toujours un peu sauvage."
        return r, spoken, "surprised"

    # 11. Couple / Marriage / War of sexes / Alliances
    if has_any(q, ["couple", "mariage", "alliance", "alliances", "guerre des sexes", "hommes", "femmes", "solitude"]):
        r = (
            "Le **couple et les alliances tournantes** sont un super axe d'analyse !\n\n"
            "• **Des mariages en crise** : Michel étouffe sous l'autorité morale de Véronique (*« le couple, la plus terrible épreuve que Dieu puisse nous infliger »*) ; Annette souffre de la froideur d'Alain qui préfère son travail (*« ce qui se passe à distance est toujours plus important »*).\n"
            "• **La valse des alliances** :\n"
            "  1. Famille contre famille (Houllié vs Reille)\n"
            "  2. Époux contre époux (Véronique frappe Michel ; Annette noie le portable d'Alain)\n"
            "  3. **Guerre des sexes** : hommes (Michel + Alain autour du rhum et du cigare) contre femmes (Véronique + Annette qui pleurent ensemble) !\n"
            "  4. Chacun pour soi dans la solitude finale."
        )
        spoken = "Le thème du couple est central ! Les deux mariages sont en crise profonde : Michel se sent écrasé par Véronique, et Annette se sent abandonnée par Alain. Tout au long de la pièce, les alliances tournent : d'abord famille contre famille, puis mari contre femme, puis guerre des sexes avec les hommes autour du rhum contre les femmes en pleurs !"
        return r, spoken, "relaxed"

    # 12. All characters overview
    if has_word(q, ["personnage", "personnages", "protagoniste", "protagonistes", "acteurs", "parents", "qui sont"]):
        if not any(name in q for name in ["veronique", "michel", "annette", "alain"]):
            r = (
                "Il y a **4 personnages sur scène** (et 3 enfants invisibles) :\n\n"
                "• **Véronique Houllié** (mère de Bruno) : libraire d'art, moralisatrice et bien-pensante... qui se révèle la plus agressive !\n"
                "• **Michel Houllié** (père de Bruno) : quincaillier, hôte « sympa » au début qui se révèle lâche (le hamster) puis rebelle avec le rhum.\n"
                "• **Annette Reille** (mère de Ferdinand) : douce et effacée au début, mais sa colère refoulée explose (vomi, portable noyé, tulipes massacrées).\n"
                "• **Alain Reille** (père de Ferdinand) : avocat d'affaires cynique accro à son téléphone, qui défend la thèse du « dieu du carnage ».\n\n"
                "Demande-moi un prénom précis si tu veux sa fiche détaillée !"
            )
            spoken = "Il y a quatre personnages sur scène ! Les Houllié : Véronique, intellectuelle moralisatrice et hypocrite, et Michel, le mari sympa qui se rebelle après le rhum. Et les Reille : Annette, douce au début mais qui finit par tout casser, et Alain, l'avocat cynique accro à son téléphone ! Demande-moi un prénom si tu veux plus de détails."
            return r, spoken, "happy"

    # 13. Character comparisons & individual profiles
    if "veronique" in q and "annette" in q:
        r = (
            "Super comparaison d'examen entre **Véronique** et **Annette** :\n\n"
            "• **Au début (opposées)** : Véronique se pose en intellectuelle moralisatrice, gardienne de la culture et du Darfour ; Annette est effacée, polie, presque timide et gênée par la faute de son fils.\n"
            "• **Le point de bascule** : Le vomissement d'Annette révèle l'égoïsme de Véronique (plus inquiète pour son Kokoschka que pour son invitée) et libère la colère refoulée d'Annette.\n"
            "• **À la fin (miroir l'une de l'autre)** : Toutes deux cèdent à la violence physique et aux pleurs ! Véronique frappe Michel et jette le sac d'Annette ; Annette noie le portable d'Alain et massacre les tulipes. Les deux cachent en fait un **profond malaise conjugal**."
        )
        spoken = "Excellente comparaison ! Au début, Véronique et Annette semblent opposées : Véronique joue la grande intellectuelle moralisatrice, tandis qu'Annette est douce et effacée. Mais après l'épisode du vomi, leurs masques tombent et elles se ressemblent énormément : toutes deux explosent de colère, deviennent violentes, puis s'effondrent en pleurs."
        return r, spoken, "relaxed"

    if "michel" in q and "alain" in q:
        r = (
            "Super comparaison entre **Michel** et **Alain** :\n\n"
            "• **Au début** : Michel joue le mari poli, serviable et soumis à sa femme ; Alain est ouvertement cynique, distant et arrogant.\n"
            "• **Le rapprochement** : Grâce au **rhum** et au cigare, Michel arrache son masque de « type de gauche » et se découvre aussi « rustre » qu'Alain ! Ils forment un duo masculin complice contre leurs épouses.\n"
            "• **La différence** : Michel explose sur un mode **burlesque**, tandis qu'Alain s'effondre intérieurement quand son portable est noyé."
        )
        spoken = "Au début, Michel et Alain semblent opposés : Michel joue le mari tout gentil et serviable, tandis qu'Alain est ouvertement cynique. Mais avec le rhum, Michel arrache son masque et se range du côté d'Alain contre leurs deux femmes !"
        return r, spoken, "relaxed"

    if "veronique" in q:
        r = (
            "**Véronique Houllié** (mère de Bruno) est libraire d'art et écrit un livre sur le Darfour.\n\n"
            "• **Son masque** : Elle prône le dialogue, la culture et les « valeurs de la société occidentale » (*« il existe encore un art de vivre ensemble »*).\n"
            "• **Sa contradiction** : C'est en réalité la plus agressive et moralisatrice ! Elle se soucie plus de son livre sali que d'Annette, frappe son mari Michel (*« Battre son mari doit faire partie des codes »*) et jette le sac d'Annette.\n"
            "• **Pour l'examen** : Elle incarne la **satire de la bien-pensance hypocrite**."
        )
        spoken = "Véronique Houllié, la mère de Bruno, est libraire d'art et écrit un livre sur le Darfour. Elle se présente comme très tolérante et civilisée, mais c'est une énorme contradiction : elle fait la morale à tout le monde, tient plus à ses livres d'art qu'à son invitée malade, frappe son mari et vide le sac d'Annette. Retiens qu'elle incarne l'hypocrisie de la bien-pensance !"
        return r, spoken, "relaxed"

    if "alain" in q or "antril" in q:
        r = (
            "**Alain Reille** (père de Ferdinand) est un avocat d'affaires cynique et opportuniste.\n\n"
            "• **Son attitude** : Accro à son **téléphone portable** (il passe la moitié de la pièce au téléphone pour couvrir le scandale d'un médicament dangereux, l'**Antril** !), il se moque des leçons de morale de Véronique et affirme croire au **« dieu du carnage »**.\n"
            "• **Sa faille** : Il prétend ne rien ressentir, mais quand Annette noie son portable — où il dit avoir « toute sa vie » — il s'effondre comme un enfant privé de son jouet.\n"
            "• **Pour l'examen** : Il est l'antagoniste direct de Véronique : le **cynisme assumé** face à l'idéalisme hypocrite."
        )
        spoken = "Alain Reille, le père de Ferdinand, est un avocat d'affaires cynique, accro à son portable. Il passe la moitié de la pièce au téléphone pour couvrir un scandale pharmaceutique, et c'est lui qui défend la thèse du dieu du carnage. Mais sa grande faiblesse éclate quand Annette noie son téléphone dans le vase : il perd tous ses moyens !"
        return r, spoken, "relaxed"

    if "michel" in q:
        r = (
            "**Michel Houllié** (père de Bruno) est quincaillier et semble au départ le plus gentil des quatre.\n\n"
            "• **Au début** : Il joue les hôtes accueillants (clafoutis, café, sèche-cheveux) et obéit sagement à Véronique.\n"
            "• **La révélation** : L'affaire du **hamster Grignote** (qu'il a abandonné dehors) et le **rhum** le transforment ! Il avoue que sa femme l'a « *déguisé en type de gauche* », se proclame « *un vrai rustre* » et déclare que « *le couple [est] la plus terrible épreuve que Dieu puisse nous infliger* ».\n"
            "• **Pour l'examen** : Il illustre la **rébellion contre la soumission conjugale** et le registre burlesque."
        )
        spoken = "Michel Houllié est quincaillier. Au début il paraît super sympa : il sert le clafoutis, le café, il calme le jeu. Mais quand on découvre qu'il a abandonné le hamster de sa fille dehors et qu'il commence à boire du rhum, son vrai visage apparaît ! Il se rebelle contre sa femme et critique durement le mariage."
        return r, spoken, "relaxed"

    if "annette" in q:
        r = (
            "**Annette Reille** (mère de Ferdinand) travaille dans la gestion de patrimoine.\n\n"
            "• **Au début** : Douce, effacée et polie, elle encaisse les reproches de Véronique tout en souffrant en silence de l'indifférence d'Alain (*« ce qui se passe à distance est toujours plus important »*).\n"
            "• **Le basculement** : Ses émotions refoulées explosent d'abord par le corps (**le vomi**), puis par les mots (elle devient vulgaire et défend son fils) et les actes (**portable noyé, tulipes décapitées**).\n"
            "• **Pour l'examen** : Elle montre comment la **colère refoulée** finit par exploser de façon incontrôlable."
        )
        spoken = "Annette Reille est d'abord la plus polie et la plus réservée, mais elle étouffe de colère parce que son mari Alain ne s'intéresse qu'à son téléphone. Ses nerfs lâchent d'abord quand elle vomit sur les livres d'art, puis elle noie le portable d'Alain dans le vase et massacre les tulipes, avant de fondre en larmes !"
        return r, spoken, "sad"

    # 14. Darfour / Art / Culture
    if has_any(q, ["darfour", "art", "culture", "bacon", "foujita", "peinture", "catalogue"]):
        r = (
            "Le **Darfour** et les **livres d'art** (Kokoschka, Francis Bacon, Foujita) sont le symbole parfait de la **bonne conscience bourgeoise** !\n\n"
            "• Véronique écrit un livre sur la tragédie du Darfour pour se sentir moralement supérieure — pourtant elle est incapable de garder son calme 30 minutes dans son propre salon !\n"
            "• Quand Annette vomit sur le catalogue d'art, cela montre que **la haute culture ne protège pas contre la sauvagerie humaine**."
        )
        spoken = "Le Darfour et les livres d'art servent à montrer l'hypocrisie de Véronique : elle prétend défendre la paix dans le monde et la haute culture, mais elle est incapable de rester calme dans son propre salon !"
        return r, spoken, "relaxed"

    # 15. Objects / Symbols
    if has_any(q, ["objet", "symbole", "portable", "telephone", "tulipe", "fleur", "vase", "rhum", "alcool", "clafoutis", "cafe", "kouros", "parfum", "seche cheveux", "sac a main"]):
        r = (
            "Les **objets symboliques** sont un sujet classique d'examen sur *Le Dieu du carnage* ! Retiens ces 6 là :\n\n"
            "1. **Les livres d'art (Kokoschka) + le vomi** : L'art et la culture sont impuissants face aux pulsions incontrôlables.\n"
            "2. **Le téléphone portable d'Alain** : Aliénation au travail et incommunicabilité. Noyé dans le vase, il brise l'identité d'Alain.\n"
            "3. **Les tulipes** : Symbole de politesse et d'harmonie, littéralement décapitées quand la civilité disparaît.\n"
            "4. **Le rhum** : Désinhibiteur qui fait tomber les masques (*« un petit coup de gnôle et hop le vrai visage apparaît »*).\n"
            "5. **Le clafoutis, le café & le sèche-cheveux** : Objets « temporisateurs » utilisés par Michel pour calmer temporairement les tensions.\n"
            "6. **Le parfum Kouros & le sac à main** : Pulvériser le parfum ou vider le sac devient une façon détournée de blesser l'autre."
        )
        spoken = "Les objets sont super importants pour l'examen ! Retiens les cinq majeurs : le vomi sur le livre de Kokoschka montre l'échec de la culture ; le portable d'Alain noyé dans le vase montre la dépendance au travail ; les tulipes décapitées symbolisent la mort de la politesse ; et le rhum fait tomber tous les masques !"
        return r, spoken, "happy"

    # 16. Themes list
    if has_any(q, ["theme", "themes", "sujets principaux", "idees principales", "grands axes"]):
        r = (
            "Voici les **5 grands thèmes** à connaître pour n'importe quel sujet sur *Le Dieu du carnage* :\n\n"
            "1. **Civilisation vs sauvagerie** (le vernis de politesse qui craque → *Le dieu du carnage*).\n"
            "2. **L'hypocrisie bourgeoise** (la bien-pensance de Véronique face au cynisme d'Alain).\n"
            "3. **La crise du couple & la solitude** (deux mariages qui explosent à huis clos).\n"
            "4. **L'immaturité des adultes** (qui se comportent pire que leurs enfants de 11 ans).\n"
            "5. **L'échec du langage** (le dialogue civilisé qui sombre dans l'insulte et le silence final)."
        )
        spoken = "Retiens cinq grands thèmes pour l'examen : la civilisation face à la sauvagerie, l'hypocrisie bourgeoise, la crise du couple et la solitude, l'immaturité des adultes comparée aux enfants, et l'échec du langage qui tourne à l'insulte !"
        return r, spoken, "happy"

    # 17. Language & Communication
    if has_any(q, ["langage", "parole", "dialogue", "communication", "insulte", "vulgaire", "mots"]):
        r = (
            "L'évolution du **langage** est un super point d'analyse !\n\n"
            "• **Début** : Langue très soutenue, euphémismes, négociations sur un seul mot (*« armé »* → *« muni »*).\n"
            "• **Escalade** : Sous-entendus acides, sarcasmes, interruptions constantes (notamment les coups de fil d'Alain).\n"
            "• **Climax** : Langage cru et insultes (*« connasse »*, *« vrai rustre »*, coups physiques) — la parole ne sert plus à s'entendre mais à blesser.\n"
            "• **Fin** : Silence pesant (*« long temps de stupeur »*) → échec total de la communication."
        )
        spoken = "Le langage suit exactement la dégradation de la pièce ! Au début c'est ultra poli, on débat sur un seul mot, puis ça glisse vers les piques, les insultes vulgaires, la violence physique et enfin un grand silence qui marque l'échec total du dialogue !"
        return r, spoken, "relaxed"

    # 18. Quotes / Citations
    if has_any(q, ["citation", "citations", "phrase cle", "phrases cles", "citer", "replique"]):
        quotes = book["study"]["quotes"][:5]
        lines = [f"• **{item['speaker']}** : « *{item['quote']}* » — {item['analysis']}" for item in quotes]
        r = "Voici **5 citations en or** faciles à retenir pour ton examen :\n\n" + "\n".join(lines)
        spoken = "Voici quatre citations faciles à retenir ! Alain : Je crois au dieu du carnage, c'est le seul qui gouverne depuis la nuit des temps. Véronique : Il existe encore un art de vivre ensemble, non ? Michel : Un petit coup de gnôle et hop le vrai visage apparaît. Et Yasmina Reza : La morale s'arrête là où les nerfs commencent !"
        return r, spoken, "happy"

    # 19. Essay / Dissertation plan (word-boundary safe!)
    if has_word(q, ["plan", "plans", "dissertation", "commentaire", "examen", "problematique", "sujet", "dissert", "redaction"]):
        ep = book["study"]["essay_plans"][0]
        parts_md = "\n".join(f"• **{p['title']}** : {p['details']}" for p in ep["parts"])
        r = (
            f"Voici un **plan de dissertation béton** prêt pour l'examen !\n\n"
            f"**Sujet** : {ep['subject']}\n"
            f"**Problématique** : *{ep['problematique']}*\n\n"
            f"{parts_md}\n\n"
            f"*(Astuce : tu as **3 plans complets** dans l'onglet **🎓 Examens → Plans Dissertation** !)*"
        )
        spoken = "Voici un plan super efficace sur le sujet : la civilisation n'est-elle qu'un vernis fragile ? En grand un, montre la fausse politesse du début avec les livres d'art et les tulipes. En grand deux, analyse le dérapage avec le vomi, le rhum et la violence. Et en grand trois, élargis sur le dieu du carnage et le symbole du hamster Grignote !"
        return r, spoken, "happy"

    # 20. Comedy / Tragedy / Huis clos / Structure
    if has_any(q, ["comique", "tragique", "burlesque", "pathetique", "genre", "registre", "huis clos", "structure", "unite", "unites", "actes", "scenes", "theatre"]):
        r = (
            "**Genre, structure et registres** (incontournable à l'examen !) :\n\n"
            "• **Structure** : Huis clos continu **sans actes ni scènes**, qui respecte la règle classique des **trois unités** (lieu : le salon des Houllié ; temps : ~1h30 en temps réel ; action : régler la bagarre). Cela crée un effet d'étouffement et d'escalade sans pause !\n"
            "• **Comique & Burlesque** : Comique de situation (vomi, sèche-cheveux, portable noyé), de mots (mélange de langue soutenue et d'injures) et de caractère (hypocrisie).\n"
            "• **Pathétique & Tragique** : Derrière le rire, chaque personnage est seul et malheureux dans son couple. C'est une **comédie grinçante** (ou « théâtre de dérapage »)."
        )
        spoken = "Pour la structure, retiens que c'est un huis clos continu sans acte ni scène, qui respecte les trois unités classiques : un seul lieu, le salon, un seul temps réel, et une seule action. Côté registres, Yasmina Reza mélange le comique burlesque et le pathétique : on parle de comédie grinçante !"
        return r, spoken, "relaxed"

    # 21. Ending / Fin / Dénouement (word-boundary safe: "enfin" will NOT match!)
    if has_word(q, ["fin", "denouement", "termine", "final", "finale", "chute", "conclusion"]) or has_any(q, ["derniere scene", "comment ca finit", "comment se termine", "festoie"]):
        r = (
            "Le **dénouement** (pages 76 à 78) est brillant pour un commentaire :\n\n"
            "• Après le chaos (tulipes décapitées, portable noyé, pleurs d'Annette qui avoue « *C'est le pire jour de ma vie aussi* »), tout le monde est figé dans un **« long temps de stupeur »**.\n"
            "• Le téléphone fixe sonne : c'est Camille qui s'inquiète pour **Grignote**. Véronique la rassure en disant que le hamster est « *omnivore comme nous* ».\n"
            "• Dernières répliques : Michel murmure *« Si ça se trouve, cette bête festoie à l'heure qu'il est »*, Véronique répond *« Non »*, silence, puis Michel conclut : **« Qu'est-ce qu'on sait ? »**.\n"
            "• **Sens** : Fin ouverte et désenchantée — aucune réconciliation, les adultes sortent vaincus et vidés."
        )
        spoken = "La fin est géniale à analyser ! Après l'explosion où les tulipes sont décapitées et le portable noyé, tout retombe dans la stupeur. La fille des Houllié appelle pour son hamster, et Michel conclut : si ça se trouve, cette bête festoie à l'heure qu'il est, puis : qu'est-ce qu'on sait ? C'est une fin ouverte et sans réconciliation."
        return r, spoken, "sad"

    # 22. Current page question (word-boundary safe: "difficile" will NOT match "ici"!)
    if has_any(q, ["ou on en est", "cette page", "passage actuel", "explique ce passage", "on est ou"]):
        if not current_text and book.get("text_included") is False:
            r = "Le texte de la pièce n'est pas inclus ici, je ne vois donc pas de passage ouvert. Recopie-moi la réplique ou décris la scène, et je t'aide à l'analyser !"
            return r, r, "relaxed"
        snippet = current_text[:220] if current_text else "Nous sommes au début de la pièce."
        r = f"Nous sommes actuellement à la **page {current_page}** :\n\n> « *{snippet}* »\n\nÀ ce stade, observe comment le ton et le rapport de force évoluent entre les deux couples ! Pose-moi une question précise sur une réplique ou un personnage si tu veux qu'on l'analyse."
        spoken = f"Nous sommes actuellement à la page {current_page}. Ici, observe bien comment la tension monte entre les personnages et comment le langage révèle leurs vrais sentiments !"
        return r, spoken, "relaxed"

    # 23. Generic retrieval in the book text, when it has any (only when truly strong match!)
    hits = search_passages(book, msg, top_k=2)
    if hits and hits[0][0] >= 2.5:
        best_src, best_txt = hits[0][1], hits[0][2]
        excerpt = re.sub(r"\s+", " ", best_txt).strip()[:320]
        extra = ""
        if len(hits) > 1 and hits[1][0] >= 2.5:
            ex2 = re.sub(r"\s+", " ", hits[1][2]).strip()[:170]
            extra = f"\n\n• **Autre passage lié ({hits[1][1]})** : « {ex2}… »"
        r = f"Voici ce que j'ai trouvé à ce sujet dans **{best_src}** :\n\n« {excerpt}… »{extra}\n\nDis-moi **« plus simple »** si tu veux que je te le résume en une phrase !"
        spoken = f"Voici ce que j'ai trouvé dans {best_src} : {excerpt[:240]}."
        return r, spoken, "relaxed"

    # 24. Warm, helpful fallback (never cold/robotic!)
    r = (
        f"Mmmh, je ne suis pas tout à fait sûre d'avoir compris ta question sur *« {msg.strip()[:70]} »* 😅\n\n"
        "Essaie de me demander par exemple :\n"
        "• **« Résume-moi l'histoire en 30 secondes »**\n"
        "• **« Pourquoi Annette vomit ? »** ou **« Explique le hamster Grignote »**\n"
        "• **« Parle-moi de Véronique / Alain / Michel / Annette »**\n"
        "• **« Interroge-moi pour l'examen ! »** 🎯"
    )
    spoken = "Mmmh, je ne suis pas sûre d'avoir bien compris ! Tu peux par exemple me demander le résumé ultra simple, pourquoi Annette vomit, le symbole du hamster Grignote, un personnage précis, ou me dire : interroge-moi !"
    return r, spoken, "surprised"


@app.post("/api/chat")
def api_chat(req: ChatRequest, x_client_id: Optional[str] = Header(default=None)):
    book = load_book(req.book_id, x_client_id)

    # 1. If a real LLM API key is configured on the server, use it first!
    llm_res = _call_optional_llm_chat(req, book)
    if llm_res:
        reply, spoken, emotion = llm_res
        return {"reply": reply, "spoken_reply": spoken, "emotion": emotion}

    # 2. Rich built-in French conversational + literary brain for Le Dieu du carnage
    if book["id"] == "le-dieu-du-carnage":
        reply, spoken, emotion = answer_le_dieu_du_carnage(
            req.message, book, req.current_page, req.current_text, req.char_name, req.history
        )
        return {"reply": reply, "spoken_reply": spoken, "emotion": emotion}

    # 3. Generic uploaded PDF book Q&A (also conversational!)
    q = norm_fr(req.message)
    if has_any(q, ["salut", "coucou", "bonjour", "bonsoir", "ca va"]):
        r = f"Coucou ! Je suis **{req.char_name}** 🌸 Pose-moi n'importe quelle question sur **{book['title']}** ou demande-moi un résumé !"
        return {"reply": r, "spoken_reply": re.sub(r"[*_]+", "", r), "emotion": "happy"}

    if has_any(q, ["resume", "en bref", "essentiel", "de quoi parle", "histoire"]):
        bullets = book.get("study", {}).get("overview", {}).get("bullets", [])
        reply = f"Voici les points clés de **{book['title']}** :\n\n" + "\n".join(f"• {b}" for b in bullets)
        spoken = f"Voici l'essentiel de {book['title']} : " + " ".join(bullets[:3])
        return {"reply": reply, "spoken_reply": spoken[:420], "emotion": "happy"}

    hits = search_passages(book, req.message, top_k=3)
    if hits:
        parts = [f"• **{src}** : « {re.sub(r'\\s+', ' ', txt).strip()[:260]}… »" for _, src, txt in hits]
        reply = f"Voici les passages que j'ai trouvés dans **{book['title']}** :\n\n" + "\n".join(parts)
        spoken = f"Dans {book['title']}, à la {hits[0][1]}, on lit : {re.sub(r'\\s+', ' ', hits[0][2]).strip()[:260]}"
        return {"reply": reply, "spoken_reply": spoken, "emotion": "relaxed"}

    reply = f"Je n'ai pas trouvé ce mot exact dans **{book['title']}** 😅 Essaie avec un mot-clé du texte ou demande-moi un **résumé** !"
    return {"reply": reply, "spoken_reply": re.sub(r"[*_]+", "", reply), "emotion": "surprised"}


# ===== Network Info (for instant Phone / iPad Wi-Fi QR Code!) =====
import socket


@app.get("/api/network-info")
def api_network_info(request: Request):
    # Only meaningful when Hana runs on the user's own computer; never expose a hosted server's internal IP
    if request.url.hostname not in ("localhost", "127.0.0.1", "0.0.0.0"):
        return {"lan_ip": None, "port": None, "lan_url": None}
    port = request.url.port or 80
    lan_ip = None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            lan_ip = sock.getsockname()[0]
    except OSError:
        pass
    return {
        "lan_ip": lan_ip,
        "port": port,
        "lan_url": f"http://{lan_ip}:{port}" if lan_ip else None,
    }


@app.get("/manifest.json")
def serve_manifest():
    return FileResponse(str(PUBLIC_DIR / "manifest.json"), media_type="application/manifest+json")


# ===== Static Mounts =====
(PUBLIC_DIR / "audio").mkdir(parents=True, exist_ok=True)
app.mount("/cache/tts", StaticFiles(directory=str(TTS_CACHE_DIR)), name="tts_cache")
app.mount("/models", StaticFiles(directory=str(PUBLIC_DIR / "models")), name="models")
app.mount("/vendor", StaticFiles(directory=str(PUBLIC_DIR / "vendor")), name="vendor")
app.mount("/audio", StaticFiles(directory=str(PUBLIC_DIR / "audio")), name="audio")
app.mount("/img", StaticFiles(directory=str(PUBLIC_DIR / "img")), name="img")
app.mount("/css", StaticFiles(directory=str(PUBLIC_DIR / "css")), name="css")
app.mount("/js", StaticFiles(directory=str(PUBLIC_DIR / "js")), name="js")


app.mount("/fonts", StaticFiles(directory=str(PUBLIC_DIR / "fonts")), name="fonts")


@app.middleware("http")
async def smart_cache_headers(request, call_next):
    response = await call_next(request)
    p = request.url.path
    if response.status_code < 400:
        if p == "/" or p.startswith("/css/") or p.startswith("/js/"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        elif p.startswith(("/vendor/", "/fonts/")):
            response.headers.setdefault("Cache-Control", "public, max-age=2592000")
        elif p.startswith(("/audio/", "/img/", "/models/")):
            response.headers.setdefault("Cache-Control", "public, max-age=604800")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    # PDF page URLs carry the private client id: never leak them to another site
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


class SelectiveGZipMiddleware:
    """Gzip text responses (HTML, CSS, JS, JSON); skip media that is already compressed or streamed by range."""

    SKIP = ("/models/", "/audio/", "/img/", "/fonts/", "/cache/", "/api/pdf/")

    def __init__(self, app):
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1024, compresslevel=5)

    async def __call__(self, scope, receive, send):
        skip = scope["type"] != "http" or scope["path"].startswith(self.SKIP)
        await (self.app if skip else self.gzip)(scope, receive, send)


app.add_middleware(SelectiveGZipMiddleware)


def public_origin(request: Request) -> str:
    """Public address of the site, used for share previews, robots.txt and the sitemap."""
    configured = os.getenv("PUBLIC_URL") or os.getenv("RENDER_EXTERNAL_URL")
    if configured:
        return configured.strip().rstrip("/")
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("host", "")
    if proto not in ("http", "https") or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host):
        return ""
    return f"{proto}://{host}"


@app.get("/")
def serve_index(request: Request):
    html = (PUBLIC_DIR / "index.html").read_text(encoding="utf-8")
    return HTMLResponse(html.replace("__ORIGIN__", public_origin(request)))


@app.get("/robots.txt", response_class=PlainTextResponse)
def serve_robots(request: Request):
    return f"User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /cache/\n\nSitemap: {public_origin(request)}/sitemap.xml\n"


@app.get("/sitemap.xml")
def serve_sitemap(request: Request):
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{public_origin(request)}/</loc></url>\n"
        "</urlset>\n"
    )
    return Response(content=xml, media_type="application/xml")


@app.get("/favicon.ico")
def serve_favicon():
    return FileResponse(str(PUBLIC_DIR / "img" / "icon-192.png"), media_type="image/png")
