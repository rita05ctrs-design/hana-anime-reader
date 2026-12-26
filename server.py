import os
import re
import json
import time
import base64
import shutil
import hashlib
import asyncio
import logging
import subprocess
import textwrap
import unicodedata
from collections import deque
from pathlib import Path
from typing import Optional

import aiohttp
import pymupdf
import edge_tts
from fastapi import FastAPI, HTTPException, Request, UploadFile, File, Query, Header, Form
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field

import hana_ai
from hana_books import IMPORT_SUFFIXES, MAX_PAGES, build_book, find_note, find_passages, page_blocks, to_pdf

HAS_TESSERACT = bool(shutil.which("tesseract"))
log = logging.getLogger("uvicorn.error")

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

# Microsoft now answers with one same voice for Denise, Eloise, Vivienne and Yvette: only distinct voices are listed.
# DEFAULT_VOICE and the TTSRequest defaults are the page's first preset (tts-player.js), so lines voiced ahead are reused.
DEFAULT_VOICE = "fr-FR-YvetteNeural"
ALLOWED_VOICES = {
    DEFAULT_VOICE,
    "fr-BE-CharlineNeural",
    "fr-CH-ArianeNeural",
    "fr-CA-SylvieNeural",
    "en-US-AvaMultilingualNeural",
    "en-US-EmmaMultilingualNeural",
    "fr-FR-YvesNeural",
    "fr-BE-GerardNeural",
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
    voice: str = DEFAULT_VOICE
    rate: str = "-6%"
    pitch: str = "+20Hz"
    expressive: bool = True         # tone follows the punctuation and the mood of the sentence
    narration: bool = False
    provider: str = "edge"          # "edge" | "elevenlabs" | "openai"
    api_key: Optional[str] = None
    custom_voice_id: Optional[str] = None
    inline_audio: bool = True       # MP3 in the answer itself: saves a second request


def parse_rate_pct(rate: str) -> int:
    m = re.match(r"^([+-]?\d{1,2})%$", (rate or "").strip())
    if not m:
        return 2
    return max(-45, min(80, int(m.group(1))))


def format_rate_pct(v: int) -> str:
    v = max(-45, min(75, int(v)))
    return f"{'+' if v >= 0 else ''}{v}%"


def expressive_tone(text: str, narration: bool) -> tuple[int, int]:
    """Changes in (rate %, pitch Hz) that keep a long reading from sounding flat."""
    low = text.lower()
    if narration and re.search(r"\b(silence|flottement|un temps|long temps)\b", low):
        return -6, -4
    if re.search(r"\b(pleur|triste|hélas|désolé|malheur)", low):
        return -4, -5
    end = low.rstrip(" »\"')")[-1:]
    if end == "!":
        return 3, 6
    if end == "?":
        return 1, 5
    return 0, 0


def sanitize_pitch(pitch: str) -> str:
    m = re.match(r"^([+-]?\d{1,2})Hz$", (pitch or "").strip(), re.IGNORECASE)
    if not m:
        return "+0Hz"
    v = max(-50, min(50, int(m.group(1))))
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


def synth_elevenlabs_sync(text: str, api_key: str, voice_id: str) -> bytes:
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
        return resp.read()


def synth_openai_sync(text: str, api_key: str, voice_name: str, speed: float) -> bytes:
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
        return resp.read()


_EDGE_CONNECTOR: Optional[aiohttp.TCPConnector] = None


def get_edge_connector() -> aiohttp.TCPConnector:
    global _EDGE_CONNECTOR
    if _EDGE_CONNECTOR is None or _EDGE_CONNECTOR.closed:
        _EDGE_CONNECTOR = aiohttp.TCPConnector(limit=16, keepalive_timeout=120, ttl_dns_cache=300)
    return _EDGE_CONNECTOR


async def synthesize_with_retry(text: str, voice: str, rate: str, pitch: str):
    voices_to_try = [voice, voice, DEFAULT_VOICE, "fr-BE-CharlineNeural"]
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
                return bytes(audio), words
        except Exception as e:
            last_err = e
            await asyncio.sleep(0.18 * (idx + 1))
    raise RuntimeError(f"Échec de synthèse vocale : {last_err}")


async def cached_clip(signature: str, synthesize, inline_audio: bool, estimated: bool = False) -> dict:
    """Returns the clip from the disk cache, or voices it with `synthesize` and keeps it."""
    key = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:24]
    audio_path = TTS_CACHE_DIR / f"{key}.mp3"
    meta_path = TTS_CACHE_DIR / f"{key}.json"
    cached = audio_path.exists() and meta_path.exists()
    if cached:
        audio = audio_path.read_bytes()
        words = json.loads(meta_path.read_text(encoding="utf-8"))["words"]
    else:
        audio, words = await synthesize()
        if not cache_writes_left():
            await asyncio.to_thread(prune_tts_cache)
        audio_path.write_bytes(audio)
        meta_path.write_text(json.dumps({"words": words}, ensure_ascii=False), encoding="utf-8")
    clip = {
        "audio_url": f"/cache/tts/{key}.mp3", "audio_mime": "audio/mpeg",
        "words": words, "estimated": estimated, "cached": cached,
    }
    if inline_audio and len(audio) <= 320_000:
        clip["audio_b64"] = base64.b64encode(audio).decode("ascii")
    return clip


async def edge_clip(req: TTSRequest, text: str) -> dict:
    voice = req.voice if req.voice in ALLOWED_VOICES else DEFAULT_VOICE
    if voice.startswith("en-US-"):
        if len(text.split()) <= 3:
            voice = DEFAULT_VOICE  # too short for a multilingual voice to recognise French
        else:
            text = prep_multilingual_french(text)
    faster, higher = expressive_tone(text, req.narration) if req.expressive else (0, 0)
    rate = format_rate_pct(parse_rate_pct(req.rate) + faster)
    pitch = sanitize_pitch(f"{int(sanitize_pitch(req.pitch)[:-2]) + higher:+d}Hz")
    return await cached_clip(
        f"v6|{voice}|{rate}|{pitch}|{text}",
        lambda: synthesize_with_retry(text, voice, rate, pitch),
        req.inline_audio,
    )


@app.post("/api/tts")
async def api_tts(req: TTSRequest):
    text = hana_ai.speakable(req.text or "")[:2200]
    if not text:
        raise HTTPException(status_code=400, detail="Texte vide")

    # Optional studio voices, with the visitor's own key
    api_key = (req.api_key or "").strip()
    if req.provider in ("elevenlabs", "openai") and api_key:
        voice_id = (req.custom_voice_id or "").strip()
        speed = 1.0 + parse_rate_pct(req.rate) / 100.0

        async def synthesize():
            if req.provider == "elevenlabs":
                audio = await asyncio.to_thread(synth_elevenlabs_sync, text, api_key, voice_id)
            else:
                audio = await asyncio.to_thread(synth_openai_sync, text, api_key, voice_id, speed)
            return audio, estimate_word_timings(text, len(text) / 14.5)

        try:
            return await cached_clip(
                f"pro|{req.provider}|{voice_id}|{round(speed, 2)}|{text}", synthesize, req.inline_audio, estimated=True,
            )
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Erreur {req.provider} : {e}")

    try:
        return await edge_clip(req, text)
    except Exception as e:
        log.warning("Voice synthesis failed: %r", e)
        raise HTTPException(status_code=503, detail="La voix de Hana ne répond pas. Réessaie dans un instant.")


async def _prewarm_core_audio():
    """Voices the first lines a visitor is likely to hear, so that they start at once."""
    await asyncio.sleep(0.35)
    lines: list[tuple[str, bool]] = [
        ("Eh ! Arrête et concentre-toi !", True),
        ("Oh ! J’ai dit arrête ! Concentre-toi sur ton examen !", True),
        ("Mais tu le fais exprès ? Arrête de me toucher et révise un peu !", True),
        ("Hmph ! Concentre-toi un peu, sinon je t’interroge tout de suite !", True),
    ]
    for path in BOOKS_DIR.glob("*.json"):
        book = load_book(path.stem)
        lines += [(s.get("tts_text") or s["text"], s.get("type") == "stage_direction") for s in book.get("segments", [])[:6]]
        for step in book.get("study", {}).get("audio_summary_script", [])[:3]:
            lines.append((re.split(r"(?<=[.!?…])\s+", step["text"].strip())[0], True))

    slots = asyncio.Semaphore(4)

    async def warm(text: str, narration: bool):
        async with slots:
            try:
                await api_tts(TTSRequest(text=text, narration=narration, inline_audio=False))
            except HTTPException:
                pass  # already logged; the line is voiced on demand

    await asyncio.gather(*(warm(*line) for line in lines))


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
    return {"books": books, "ai": hana_ai.provider_name()}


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


# ===== Imports (PDF, EPUB, text), with OCR for scans =====
def is_builtin(book_id: str) -> bool:
    return (BOOKS_DIR / f"{book_id}.json").exists()


def save_private_book(client_id: str, book: dict) -> None:
    books_dir, _, _ = get_user_dirs(client_id)
    (books_dir / f"{book['id']}.json").write_text(json.dumps(book, ensure_ascii=False), encoding="utf-8")
    _BOOK_CACHE[(f"u:{client_id}", book["id"])] = book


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


def extract_document(pdf_path: Path, title: str, book_id: str) -> dict:
    try:
        doc = pymupdf.open(str(pdf_path))
    except Exception as e:
        raise ValueError(f"Ce fichier n'est pas un PDF valide ou est endommagé ({e}).")
    with doc:
        if doc.needs_pass and not doc.authenticate(""):
            raise ValueError("Ce PDF est protégé par un mot de passe. Déverrouille-le d'abord puis réessaie.")
        num_pages = len(doc)
        if num_pages == 0:
            raise ValueError("Ce PDF ne contient aucune page.")

        pages: dict[int, list[str]] = {}
        scanned = []
        for pno in range(min(num_pages, MAX_PAGES)):
            blocks = page_blocks(doc[pno])
            if blocks:
                pages[pno] = blocks
            elif len(scanned) < 25 and doc[pno].get_images():
                scanned.append(pno)
        if HAS_TESSERACT and scanned and sum(len(b) for blocks in pages.values() for b in blocks) < 300:
            for pno in scanned:
                text = _run_tesseract_on_page(doc[pno], pno)
                if text:
                    pages[pno] = re.split(r"\n\s*\n+", text)
        return build_book(sorted(pages.items()), doc.get_toc(), title, book_id, pdf_path.name, num_pages)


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
        raise HTTPException(status_code=400, detail="Fichier trop volumineux (35 Mo maximum).")

    suffix = Path(orig_name).suffix.lower()
    if b"%PDF" not in raw_bytes[:1024] and suffix not in IMPORT_SUFFIXES:
        raise HTTPException(status_code=400, detail="Format non pris en charge. Envoie un PDF, un EPUB, un MOBI, un FB2 ou un fichier texte.")

    stem_raw = Path(orig_name).stem or "livre"
    clean_stem = re.sub(r"[^a-zA-Z0-9àâäéèêëîïôöùûüçÀÂÄÉÈÊËÎÏÔÖÙÛÜÇ _'-]", " ", stem_raw)
    clean_stem = re.sub(r"\s+", " ", clean_stem).strip()[:80] or "Mon livre"
    ascii_stem = unicodedata.normalize("NFKD", clean_stem).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_stem.lower()).strip("-") or f"livre-{int(time.time())}"
    if is_builtin(slug):
        slug = f"{slug}-{int(time.time())}"

    _, u_pdfs_dir, u_pages_dir = get_user_dirs(safe_cid)
    cache_key = (f"u:{safe_cid}", slug)
    STUDY_JOBS.pop((safe_cid, slug), None)

    try:
        raw_bytes = await asyncio.to_thread(to_pdf, raw_bytes, suffix)
        # Clear any stale page thumbnails if re-uploading with the same filename
        for old_png in u_pages_dir.glob(f"{slug}_*.png"):
            try:
                old_png.unlink()
            except Exception:
                pass

        pdf_path = u_pdfs_dir / f"{slug}.pdf"
        pdf_path.write_bytes(raw_bytes)

        book_data = await asyncio.to_thread(extract_document, pdf_path, clean_stem, slug)
        book_data["is_private"] = True
    except HTTPException:
        raise
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Impossible de lire ce fichier : {str(e)[:180]}")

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

    save_private_book(safe_cid, book_data)

    return {
        "id": slug,
        "title": book_data["title"],
        "num_pages": book_data["num_pages"],
        "num_segments": book_data["num_segments"],
        "read_pages": min(book_data["num_pages"], MAX_PAGES),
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

    pages_text: list[tuple[int, list[str]]] = []
    for item in payload.pages:
        try:
            pno = int(item.get("page", 0))
            txt = str(item.get("text", "") or "").strip()
            if txt:
                pages_text.append((pno, re.split(r"\n\s*\n+", txt)))
        except Exception:
            continue

    book_data = build_book(
        pages_text,
        [],
        pending["title"],
        safe_id,
        pending["pdf_file"],
        pending["num_pages"],
    )
    book_data["is_private"] = True
    if not book_data["segments"]:
        raise HTTPException(status_code=422, detail="L'OCR n'a trouvé aucun texte lisible dans ce PDF.")

    save_private_book(safe_cid, book_data)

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
    if not safe_id or is_builtin(safe_id):
        raise HTTPException(status_code=400, detail="Identifiant de livre invalide.")

    _, u_pdfs_dir, _ = get_user_dirs(safe_cid)
    book_data["id"] = safe_id
    book_data["is_private"] = True
    if not book_data.get("author"):
        book_data["author"] = "Mon PDF privé"

    # Never trust a file name coming from the client: the PDF is always <id>.pdf in the user's own folder
    has_stored_pdf = (u_pdfs_dir / f"{safe_id}.pdf").is_file()
    book_data["pdf_file"] = f"{safe_id}.pdf" if has_stored_pdf else None
    book_data["has_pdf"] = has_stored_pdf

    if pdf_file is not None:
        raw_file = await pdf_file.read()
        if raw_file and len(raw_file) <= 35 * 1024 * 1024:
            try:
                raw_pdf = await asyncio.to_thread(to_pdf, raw_file, Path(pdf_file.filename or "").suffix.lower())
            except Exception as e:
                log.warning("Original file of a restored book is unreadable: %r", e)  # its text is still restored
            else:
                (u_pdfs_dir / f"{safe_id}.pdf").write_bytes(raw_pdf)
                book_data["pdf_file"] = f"{safe_id}.pdf"
                book_data["has_pdf"] = True

    save_private_book(safe_cid, book_data)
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
    if not safe_id or is_builtin(safe_id):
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


# ===== Notes written by the AI, in the background =====
STUDY_JOBS: dict[tuple[str, str], dict] = {}
_STUDY_SLOTS = asyncio.Semaphore(2)
_STUDY_TASKS: set[asyncio.Task] = set()
_VISITS: dict[str, deque] = {}


def allow(request: Request, action: str, limit: int, seconds: int) -> bool:
    """Small per-visitor limit, so that one person cannot use up the shared AI key."""
    # shortcut: kept in memory and based on the declared address, move to a real limiter if the site is abused
    who = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "")
    if len(_VISITS) > 5000:
        _VISITS.clear()
    visits = _VISITS.setdefault(f"{action}:{who}", deque())
    now = time.monotonic()
    while visits and visits[0] < now - seconds:
        visits.popleft()
    if len(visits) >= limit:
        return False
    visits.append(now)
    return True


def study_state(client_id: str, book: dict) -> dict:
    study = book.get("study", {})
    job = STUDY_JOBS.get((client_id, book["id"])) or {"status": "done" if study.get("complete") else "idle", "step": 0, "total": 0}
    return {**job, "study": study if study.get("source") == "ia" else None}


async def _run_study(client_id: str, book: dict) -> None:
    job = STUDY_JOBS[(client_id, book["id"])]

    def report(step: int, total: int, study: Optional[dict]) -> None:
        job.update(step=step, total=total)
        # Deleted or replaced meanwhile: its notes must not bring it back
        if study and _BOOK_CACHE.get((f"u:{client_id}", book["id"])) is book:
            book["study"] = study
            save_private_book(client_id, book)

    async with _STUDY_SLOTS:
        try:
            await asyncio.to_thread(hana_ai.write_study, book, report)
            job["status"] = "done"
        except hana_ai.BrainError as e:
            job.update(status="error", error=str(e))
        except Exception:
            log.exception("Study notes failed")
            job.update(status="error", error="Erreur inattendue pendant l'écriture des fiches.")


@app.get("/api/books/{book_id}/study")
def api_study_state(book_id: str, x_client_id: Optional[str] = Header(default=None)):
    book, owner = load_book_with_scope(book_id, x_client_id)
    return study_state(owner, book)


@app.post("/api/books/{book_id}/study")
async def api_write_study(book_id: str, request: Request, x_client_id: Optional[str] = Header(default=None)):
    book, owner = load_book_with_scope(book_id, x_client_id)
    if not owner:
        raise HTTPException(status_code=403, detail="Les fiches de ce livre sont déjà écrites.")
    if not hana_ai.provider():
        raise HTTPException(status_code=503, detail="L'IA qui rédige les résumés n'est pas activée sur ce site.")
    key = (owner, book["id"])
    if STUDY_JOBS.get(key, {}).get("status") != "running":
        if not allow(request, "study", 10, 3600):
            raise HTTPException(status_code=429, detail="Tu as demandé beaucoup de résumés. Réessaie dans une heure.")
        STUDY_JOBS[key] = {"status": "running", "step": 0, "total": 0}
        task = asyncio.create_task(_run_study(owner, book))
        _STUDY_TASKS.add(task)
        task.add_done_callback(_STUDY_TASKS.discard)
    return study_state(owner, book)


# ===== Chat ("Parler à Hana") =====


class ChatRequest(BaseModel):
    book_id: str
    message: str = Field(max_length=4000)
    current_page: int = 1
    current_text: str = ""
    char_name: str = "Hana"
    history: list[dict] = []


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
    hits = find_passages(book, msg, top_k=2)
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
def api_chat(req: ChatRequest, request: Request, x_client_id: Optional[str] = Header(default=None)):
    book = load_book(req.book_id, x_client_id)

    # 1. Real AI, when a key is configured
    if hana_ai.provider():
        if not allow(request, "chat", 15, 60):
            raise HTTPException(status_code=429, detail="Tu vas trop vite pour moi ! Laisse-moi une petite minute.")
        try:
            reply, spoken, emotion = hana_ai.chat(
                book, req.message, req.current_page, req.current_text, req.char_name, req.history,
                find_passages(book, req.message, 6),
            )
            return {"reply": reply, "spoken_reply": spoken, "emotion": emotion}
        except hana_ai.BrainError:
            pass  # logged by hana_ai; the answers below still help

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

    hits = find_passages(book, req.message, top_k=3)
    note = find_note(book, req.message)
    if note:
        source = f"\n\n**{hits[0][1]}** : « {textwrap.shorten(hits[0][2], 260, placeholder='…')} »" if hits else ""
        return {"reply": note + source, "spoken_reply": re.sub(r"[*_]+", "", note)[:420], "emotion": "happy"}
    if hits:
        parts = [f"• **{src}** : « {textwrap.shorten(txt, 260, placeholder='…')} »" for _, src, txt in hits]
        reply = f"Voici les passages que j'ai trouvés dans **{book['title']}** :\n\n" + "\n".join(parts)
        spoken = f"Dans {book['title']}, à la {hits[0][1]}, on lit : {textwrap.shorten(hits[0][2], 260, placeholder='…')}"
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
