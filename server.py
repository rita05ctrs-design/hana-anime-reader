import os
import re
import io
import json
import time
import wave
import hashlib
import asyncio
import tempfile
import subprocess
from pathlib import Path
from typing import Optional

import pymupdf
import edge_tts
from fastapi import FastAPI, HTTPException, UploadFile, File, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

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
TTS_CACHE_DIR = BASE_DIR / "cache" / "tts"
PAGE_CACHE_DIR = BASE_DIR / "cache" / "pages"

for d in (PDF_DIR, BOOKS_DIR, TTS_CACHE_DIR, PAGE_CACHE_DIR):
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

_BOOK_CACHE = {}


def load_book(book_id: str) -> dict:
    if book_id in _BOOK_CACHE:
        return _BOOK_CACHE[book_id]
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", book_id)
    path = BOOKS_DIR / f"{safe_id}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Livre introuvable")
    data = json.loads(path.read_text(encoding="utf-8"))
    _BOOK_CACHE[safe_id] = data
    return data


# ===== TTS Endpoint (Gen-3 HD Neural Voices + Smart French Context + Optional ElevenLabs/OpenAI Studio) =====
import urllib.request
import urllib.error


class TTSRequest(BaseModel):
    text: str
    voice: str = "en-US-AvaMultilingualNeural"
    rate: str = "+2%"
    pitch: str = "+0Hz"
    tape_factor: float = 1.26       # Pure analog bandlimited tape pitch+formant shift (1.0 = raw, 1.24-1.30 = Itsuki Nakano anime!)
    anime_fx: bool = False          # Legacy fallback flag (disabled when tape_factor handles zero-buzz anime pitch)
    formant_ratio: float = 1.0
    pitch_median: float = 240.0
    pitch_range: float = 1.0
    provider: str = "edge"          # "edge" | "elevenlabs" | "openai"
    api_key: Optional[str] = None
    custom_voice_id: Optional[str] = None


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


async def synthesize_with_retry(text: str, voice: str, rate: str, pitch: str):
    voices_to_try = [voice, voice, "en-US-AvaMultilingualNeural", "fr-BE-CharlineNeural"]
    last_err = None
    for idx, v in enumerate(voices_to_try):
        try:
            comm = edge_tts.Communicate(
                text=text,
                voice=v,
                rate=rate,
                pitch=pitch,
                boundary="WordBoundary",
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
            await asyncio.sleep(0.2 * (idx + 1))
    raise RuntimeError(f"Échec de synthèse vocale : {last_err}")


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
            return {"audio_url": f"/cache/tts/{key}.mp3", "words": meta.get("words", []), "duration": meta.get("duration", 0), "cached": True}
        try:
            if req.provider == "elevenlabs":
                mp3_bytes, dur = await asyncio.to_thread(synth_elevenlabs_sync, text, req.api_key, vid)
            else:
                mp3_bytes, dur = await asyncio.to_thread(synth_openai_sync, text, req.api_key, vid, speed_val)
            words = estimate_word_timings(text, dur)
            mp3_path.write_bytes(mp3_bytes)
            meta_path.write_text(json.dumps({"words": words, "duration": round(dur, 3)}, ensure_ascii=False), encoding="utf-8")
            return {"audio_url": f"/cache/tts/{key}.mp3", "words": words, "duration": round(dur, 3), "cached": False}
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Erreur {req.provider} : {e}")

    voice = req.voice if req.voice in ALLOWED_VOICES else "en-US-AvaMultilingualNeural"
    synth_text = text
    if voice.startswith("en-US-"):
        if len(text.split()) <= 3:
            # Tiny 1-3 word lines like "Armé ?", "Muni oui." -> native French with matching cute tape_factor!
            voice = "fr-BE-CharlineNeural"
        else:
            synth_text = prep_multilingual_french(text)

    tape_factor = round(max(0.85, min(1.45, float(req.tape_factor))), 3)
    use_tape = bool(HAS_TAPE_DSP and abs(tape_factor - 1.0) > 0.012)

    target_speed = max(0.60, min(1.75, 1.0 + parse_rate_pct(req.rate) / 100.0))
    if use_tape:
        # Slow down natively inside the neural TTS so tape speed-up lands at the exact natural tempo!
        edge_rate = format_rate_pct(round((target_speed / tape_factor - 1.0) * 100))
        edge_pitch = "+0Hz"
    else:
        edge_rate = sanitize_rate(req.rate)
        edge_pitch = sanitize_pitch(req.pitch)

    cache_sig = (
        f"v4_tape|{voice}|{edge_rate}|{tape_factor}|{synth_text}"
        if use_tape
        else f"v4_raw|{voice}|{edge_rate}|{edge_pitch}|{synth_text}"
    )
    key = hashlib.sha256(cache_sig.encode("utf-8")).hexdigest()[:24]
    ext = "wav" if use_tape else "mp3"
    audio_path = TTS_CACHE_DIR / f"{key}.{ext}"
    meta_path = TTS_CACHE_DIR / f"{key}.json"

    if audio_path.exists() and meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return {
            "audio_url": f"/cache/tts/{key}.{ext}",
            "words": meta.get("words", []),
            "duration": meta.get("duration", 0),
            "anime_dsp": use_tape,
            "cached": True,
        }

    try:
        mp3_bytes, words, duration = await synthesize_with_retry(synth_text, voice, edge_rate, edge_pitch)
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))

    out_bytes = mp3_bytes
    if use_tape:
        try:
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
            audio_path = TTS_CACHE_DIR / f"{key}.mp3"
            out_bytes = mp3_bytes
            use_tape = False

    audio_path.write_bytes(out_bytes)
    meta_path.write_text(json.dumps({"words": words, "duration": duration}, ensure_ascii=False), encoding="utf-8")

    return {
        "audio_url": f"/cache/tts/{key}.{ext}",
        "words": words,
        "duration": duration,
        "anime_dsp": use_tape,
        "cached": False,
    }


# ===== Books API =====
@app.get("/api/books")
def api_list_books():
    books = []
    for path in sorted(BOOKS_DIR.glob("*.json")):
        try:
            b = load_book(path.stem)
            books.append({
                "id": b["id"],
                "title": b["title"],
                "author": b.get("author", ""),
                "num_pages": b.get("num_pages", 1),
                "num_segments": len(b.get("segments", [])),
                "has_pdf": b.get("has_pdf", False),
            })
        except Exception:
            continue
    # Always prioritize Le Dieu du carnage first
    books.sort(key=lambda x: (0 if x["id"] == "le-dieu-du-carnage" else 1, x["title"]))
    return {"books": books}


@app.get("/api/books/{book_id}")
def api_get_book(book_id: str):
    b = load_book(book_id)
    # Exclude raw reference_corpus from payload to keep initial load super snappy
    return {k: v for k, v in b.items() if k != "reference_corpus"}


# ===== Synchronized Original PDF Page Renderer =====
@app.get("/api/pdf/{book_id}/page/{sheet}")
def api_pdf_page(book_id: str, sheet: int, side: str = Query("full")):
    book = load_book(book_id)
    pdf_file = book.get("pdf_file")
    if not pdf_file:
        raise HTTPException(status_code=404, detail="PDF non disponible")
    pdf_path = PDF_DIR / pdf_file
    if not pdf_path.exists():
        raise HTTPException(status_code=404, detail="Fichier PDF manquant")

    side_clean = side if side in ("L", "R", "full") else "full"
    cache_file = PAGE_CACHE_DIR / f"{book['id']}_{sheet}_{side_clean}.png"
    if cache_file.exists():
        return Response(
            content=cache_file.read_bytes(),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    doc = pymupdf.open(str(pdf_path))
    try:
        idx = max(0, min(len(doc) - 1, sheet))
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
        cache_file.write_bytes(png_bytes)
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    finally:
        doc.close()


# ===== Upload Any New PDF Book (with automatic OCR fallback!) =====
def extract_generic_pdf(pdf_path: Path, title: str, book_id: str) -> dict:
    doc = pymupdf.open(str(pdf_path))
    num_pages = len(doc)
    segments = []
    seg_id = 0
    all_text_blocks = []

    max_pages = min(num_pages, 120)
    for pno in range(max_pages):
        page = doc[pno]
        txt = page.get_text("text").strip()
        if len(txt) < 35:
            # Automatic OCR fallback on scanned PDFs (first 25 pages fast)
            if pno < 25:
                pix = page.get_pixmap(dpi=170, colorspace=pymupdf.csGRAY)
                with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
                    tmp_png = tf.name
                    pix.save(tmp_png)
                try:
                    res = subprocess.run(
                        ["tesseract", tmp_png, "stdout", "-l", "fra", "--psm", "6"],
                        capture_output=True, text=True, timeout=35
                    )
                    txt = res.stdout.strip()
                finally:
                    if os.path.exists(tmp_png):
                        os.remove(tmp_png)
        if not txt:
            continue

        all_text_blocks.append({"source": f"Page {pno + 1}", "text": txt})
        # Split into comfortable reading paragraphs (max ~320 chars per TTS turn)
        raw_paras = re.split(r"\n\s*\n+", txt)
        for para in raw_paras:
            clean = re.sub(r"-\s*\n\s*", "", para)
            clean = re.sub(r"\s+", " ", clean).strip()
            if len(clean) < 3:
                continue
            # Sub-split very long paragraphs on sentence boundaries
            if len(clean) > 340:
                sents = re.split(r"(?<=[.!?])\s+", clean)
                buf = ""
                for s in sents:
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
    doc.close()

    # Auto-generate simple extractive summary & key points for any uploaded PDF!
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

    return {
        "id": book_id,
        "title": title,
        "author": "Document importé",
        "pdf_file": pdf_path.name,
        "has_pdf": True,
        "is_spread_pdf": False,
        "num_pages": num_pages,
        "num_segments": len(segments),
        "chapters": chapters,
        "segments": segments,
        "reference_corpus": all_text_blocks,
        "study": {
            "overview": {
                "pitch": f"Résumé express généré automatiquement à partir des {num_pages} pages de « {title} ». Tu peux écouter le texte intégral ou me poser des questions précises dans l'onglet Parler à Hana !",
                "facts": [
                    f"Document : {title}",
                    f"Longueur : {num_pages} pages ({len(segments)} passages synchronisés)",
                    "Astuce : clique sur n'importe quel paragraphe dans « Livre en direct » pour que Hana le lise avec sous-titres.",
                ],
                "bullets": sample_bullets or ["Document importé avec succès."],
                "exam_tip": "Pose-moi des questions ciblées dans « Parler à Hana » : je retrouve instantanément les passages exacts dans tout le document !",
            },
            "audio_summary_script": [
                {"title": f"Aperçu · {title}", "text": f"Voici les points essentiels que j'ai repérés dans {title}, qui compte {num_pages} pages."},
                *[{"title": f"Passage clé {i+1}", "text": b} for i, b in enumerate(sample_bullets[:5])],
            ],
            "phases": [
                {"title": c["title"], "pages": f"Page {c['page']}", "jump_index": c["start_index"], "summary": segments[c["start_index"]]["text"][:260]}
                for c in chapters[:6]
            ],
            "characters": [],
            "symbols_and_themes": [],
            "quotes": [],
            "essay_plans": [],
            "quiz": [],
        },
        "chat_suggestions": [
            f"Résume-moi « {title} » simplement",
            "Que se passe-t-il au début ?",
            "Quels sont les points importants pour un examen ?",
        ],
    }


@app.post("/api/books/upload")
async def api_upload_book(file: UploadFile = File(...)):
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Merci d'envoyer un fichier .pdf")
    raw_bytes = await file.read()
    if len(raw_bytes) > 35 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="PDF trop volumineux (max 35 Mo)")

    clean_stem = re.sub(r"[^a-zA-Z0-9àâäéèêëîïôöùûüç _-]", "", Path(file.filename).stem).strip() or "livre"
    slug = re.sub(r"[^a-z0-9]+", "-", clean_stem.lower()).strip("-") or f"livre-{int(time.time())}"
    if slug == "le-dieu-du-carnage":
        slug = f"le-dieu-du-carnage-{int(time.time())}"

    pdf_path = PDF_DIR / f"{slug}.pdf"
    pdf_path.write_bytes(raw_bytes)

    book_data = await asyncio.to_thread(extract_generic_pdf, pdf_path, clean_stem, slug)
    if not book_data["segments"]:
        raise HTTPException(status_code=422, detail="Impossible d'extraire du texte de ce PDF.")

    out_path = BOOKS_DIR / f"{slug}.json"
    out_path.write_text(json.dumps(book_data, ensure_ascii=False, indent=2), encoding="utf-8")
    _BOOK_CACHE[slug] = book_data

    return {
        "id": slug,
        "title": book_data["title"],
        "num_pages": book_data["num_pages"],
        "num_segments": book_data["num_segments"],
    }


# ===== Literary Q&A AI Brain ("Parler à Hana") =====
class ChatRequest(BaseModel):
    book_id: str
    message: str
    current_page: int = 1
    current_text: str = ""
    char_name: str = "Hana"


STOPWORDS_FR = {
    "le", "la", "les", "un", "une", "des", "du", "de", "d", "l", "et", "ou", "est", "sont",
    "dans", "sur", "pour", "par", "avec", "sans", "que", "qui", "quoi", "quel", "quelle",
    "quels", "quelles", "comment", "pourquoi", "ce", "cet", "cette", "ces", "mon", "ma", "mes",
    "ton", "ta", "tes", "son", "sa", "ses", "nous", "vous", "ils", "elles", "je", "tu", "il",
    "elle", "on", "me", "te", "se", "ne", "pas", "plus", "moins", "très", "bien", "fait",
    "peux", "peut", "moi", "toi", "lui", "leur", "leurs", "tout", "tous", "toute", "toutes",
    "être", "avoir", "faire", "dire", "explique", "donne", "parle", "pièce", "livre", "oeuvre",
}


def tokenize_fr(text: str):
    words = re.findall(r"[a-zàâäéèêëîïôöùûüç]{3,}", text.lower())
    return [w for w in words if w not in STOPWORDS_FR]


def search_passages(book: dict, query: str, top_k: int = 3):
    q_tokens = set(tokenize_fr(query))
    if not q_tokens:
        return []
    scored = []
    # Search reference corpus first (analyses & summary)
    for item in book.get("reference_corpus", []):
        txt = item["text"]
        low = txt.lower()
        hits = sum(2 if tok in low else 0 for tok in q_tokens)
        if hits > 0:
            scored.append((hits + 0.5, item["source"], txt))
    # Search play segments
    for seg in book.get("segments", []):
        low = seg["text"].lower()
        hits = sum(2 if tok in low else 0 for tok in q_tokens)
        if hits > 0:
            lbl = f"Page {seg['page']}" + (f" ({seg['speaker']})" if seg.get("speaker") else "")
            scored.append((hits, lbl, seg["text"]))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[:top_k]


def answer_le_dieu_du_carnage(msg: str, book: dict, current_page: int, current_text: str, char_name: str):
    q = msg.lower()

    # Greetings
    if re.match(r"^(salut|coucou|bonjour|bonsoir|hey|hello|yo)\b", q) and len(q) < 40:
        r = f"Coucou ! Je suis {char_name} 🌸 Prête à t'aider sur **Le Dieu du carnage** ! Tu veux qu'on révise les personnages, les symboles, un plan de dissertation, ou qu'on continue la lecture à la page {current_page} ?"
        return r, f"Coucou ! Je suis {char_name}. Prête à t'aider sur Le Dieu du carnage ! Tu veux qu'on révise les personnages, les symboles, un plan de dissertation, ou qu'on continue la lecture ensemble ?", "happy"

    # Title / Dieu du carnage
    if any(k in q for k in ["titre", "dieu du carnage", "signifie le titre", "pourquoi ce titre"]):
        r = (
            "Excellente question d'examen ! **« Le Dieu du carnage »** est une expression prononcée par **Alain Reille** : "
            "« *Je crois au dieu du carnage. C'est le seul qui gouverne, sans partage, depuis la nuit des temps.* »\n\n"
            "• **Sens 1 (au début)** : On croit que ce « dieu » désigne la violence des enfants (Ferdinand qui frappe Bruno avec un bâton).\n"
            "• **Sens 2 (à la fin)** : En réalité, il désigne la **pulsion primitive de violence qui sommeille en chaque adulte**. "
            "Tour à tour, Véronique, Michel, Annette et Alain deviennent chacun un « dieu du carnage » dès que le vernis de politesse craque.\n"
            "• **Bonus examen** : Dans l'analyse de *lePetitLittéraire*, même le **hamster Grignote** qui « festoie » à la fin incarne ce triomphe de l'instinct sur la civilité !"
        )
        spoken = "Excellente question pour ton examen ! L'expression Le Dieu du carnage vient d'Alain Reille, qui dit croire au dieu du carnage, le seul qui gouverne depuis la nuit des temps. Au début, on croit que ça parle juste de la bagarre des enfants, mais en fait ça désigne la violence primitive cachée en chaque adulte ! Dès que la politesse craque, les quatre parents deviennent tous des dieux du carnage."
        return r, spoken, "happy"

    # Summary / Résumé
    if any(k in q for k in ["résume", "resume", "résumé", "histoire", "intrigue", "de quoi parle", "en 30 secondes", "en bref"]):
        r = (
            "Voici le résumé **ultra-simple** de **Le Dieu du carnage** (Yasmina Reza, 2007) :\n\n"
            "1. **Le départ** : Ferdinand Reille (11 ans) a cassé deux dents à Bruno Houllié avec un bâton au square.\n"
            "2. **La fausse politesse** : Leurs parents (**Véronique & Michel Houllié** et **Annette & Alain Reille**) se réunissent dans le salon des Houllié pour régler ça poliment avec du clafoutis et du café.\n"
            "3. **Le déclic** : Stressée par l'hypocrisie générale, **Annette vomit** sur les livres d'art de Véronique (dont le catalogue de Kokoschka) ! Les masques tombent.\n"
            "4. **L'escalade** : Le rhum coule, le secret du **hamster Grignote** abandonné par Michel éclate, et les alliances tournent : familles l'une contre l'autre, époux qui s'insultent, puis guerre des sexes.\n"
            "5. **Le chaos final** : Véronique frappe Michel et vide le sac d'Annette ; Annette noie le portable d'Alain dans le vase et décapite les tulipes. Les adultes finissent plus immatures que leurs enfants !"
        )
        spoken = "Voici le résumé ultra simple ! Ferdinand, onze ans, a cassé deux dents à Bruno avec un bâton. Leurs parents, les Houllié et les Reille, se réunissent très poliment dans un salon pour régler ça. Mais les piques s'enchaînent jusqu'au moment clé où Annette vomit sur les livres d'art de Véronique ! Avec le rhum et le secret du hamster abandonné par Michel, tout part en vrille : coups, sac vidé, portable noyé dans le vase et tulipes décapitées. En bref : sous la politesse bourgeoise, les adultes sont pires que leurs enfants !"
        return r, spoken, "happy"

    # Hamster / Grignote
    if any(k in q for k in ["hamster", "grignote", "camille", "rongeur", "animal"]):
        r = (
            "Le hamster **Grignote** (l'animal de Camille, la fille des Houllié) est l'un des **meilleurs symboles à citer à l'examen** !\n\n"
            "• **Ce qui s'est passé** : Agacé par son bruit la nuit, **Michel** l'a abandonné dehors dans le caniveau en prétendant lui offrir « la liberté ».\n"
            "• **Sa signification profonde** : Michel dit que c'est un animal **« ni sauvage ni domestique »**, et Véronique dit à sa fille qu'elle **« est omnivore comme nous »**.\n"
            "• **Idée clé en copie** : Grignote est une **métaphore de l'être humain** : civilisé et « domestiqué » en apparence, mais toujours habité par une part sauvage. La toute fin (« *cette bête festoie à l'heure qu'il est* ») montre que la sauvagerie survit alors que la civilité humaine vient de s'effondrer !"
        )
        spoken = "Le hamster Grignote est un symbole en or pour ton examen ! Michel l'a abandonné dehors dans le caniveau parce qu'il faisait trop de bruit la nuit. Symboliquement, c'est un animal ni sauvage ni domestique, et Véronique dit même qu'il est omnivore comme nous : c'est donc une métaphore de l'être humain ! Civilisé en apparence, mais toujours un peu sauvage. Quand Michel dit à la fin que cette bête festoie, ça montre que l'instinct primaire triomphe sur la politesse !"
        return r, spoken, "surprised"

    # Compare characters or ask about specific characters
    if ("véronique" in q or "veronique" in q) and "annette" in q:
        r = (
            "Super comparaison d'examen entre **Véronique** et **Annette** :\n\n"
            "• **Au début (opposées)** : Véronique se pose en intellectuelle moralisatrice, gardienne de la culture et du Darfour ; Annette est effacée, polie, presque timide et gênée par la faute de son fils.\n"
            "• **Le point de bascule** : Le vomissement d'Annette révèle l'égoïsme de Véronique (plus inquiète pour son Kokoschka que pour son invitée) et libère la colère refoulée d'Annette.\n"
            "• **À la fin (miroir l'une de l'autre)** : Toutes deux cèdent à la violence physique et aux pleurs ! Véronique frappe Michel et jette le sac d'Annette ; Annette noie le portable d'Alain et massacre les tulipes. Les deux cachent en fait un **profond malaise conjugal**."
        )
        spoken = "Excellente comparaison ! Au début, Véronique et Annette semblent opposées : Véronique joue la grande intellectuelle moralisatrice, tandis qu'Annette est douce et effacée. Mais après l'épisode du vomi, leurs masques tombent et elles se ressemblent énormément : toutes deux explosent de colère, deviennent violentes avec les objets, puis s'effondrent en pleurs parce qu'elles souffrent chacune dans leur couple."
        return r, spoken, "relaxed"

    if "véronique" in q or "veronique" in q:
        r = (
            "**Véronique Houllié** (mère de Bruno) est libraire d'art et écrit un livre sur le Darfour.\n\n"
            "• **Son masque** : Elle prône le dialogue, la culture et les « valeurs de la société occidentale » (*« il existe encore un art de vivre ensemble »*).\n"
            "• **Sa contradiction** : C'est en réalité la plus agressive et moralisatrice ! Elle se soucie plus de son livre sali que d'Annette, frappe son mari Michel (*« Battre son mari doit faire partie des codes »*) et jette le sac d'Annette.\n"
            "• **Pour l'examen** : Elle incarne la **satire de la bien-pensance hypocrite**."
        )
        spoken = "Véronique Houllié, la mère de Bruno, est libraire d'art et écrit un livre sur le Darfour. Elle se présente comme très tolérante et civilisée, mais c'est une énorme contradiction : elle fait la morale à tout le monde, tient plus à ses livres d'art qu'à son invitée malade, frappe son mari et vide le sac d'Annette. Pour un examen, retiens qu'elle incarne l'hypocrisie de la bien-pensance bourgeoise !"
        return r, spoken, "relaxed"

    if "alain" in q:
        r = (
            "**Alain Reille** (père de Ferdinand) est un avocat d'affaires cynique et opportuniste.\n\n"
            "• **Son attitude** : Accro à son **téléphone portable** (la moitié de ses répliques sont au téléphone pour défendre un médicament dangereux !), il se moque des leçons de morale de Véronique et affirme croire au **« dieu du carnage »**.\n"
            "• **Sa faille** : Il prétend ne rien ressentir, mais quand Annette noie son portable — où il dit avoir « toute sa vie » — il s'effondre comme un enfant privé de son jouet.\n"
            "• **Pour l'examen** : Il est l'antagoniste direct de Véronique : le **cynisme assumé** face à l'idéalisme hypocrite."
        )
        spoken = "Alain Reille, le père de Ferdinand, est un avocat d'affaires cynique, accro à son portable. Il passe la moitié de la pièce au téléphone pour couvrir un scandale pharmaceutique, et c'est lui qui défend la thèse du dieu du carnage. Mais sa grande faiblesse éclate quand Annette noie son téléphone dans le vase : il perd tous ses moyens, comme un enfant à qui on confisque son jouet !"
        return r, spoken, "relaxed"

    if "michel" in q:
        r = (
            "**Michel Houllié** (père de Bruno) est quincaillier et semble au départ le plus gentil des quatre.\n\n"
            "• **Au début** : Il joue les hôtes accueillants (clafoutis, café, sèche-cheveux) et obéit sagement à Véronique.\n"
            "• **La révélation** : L'affaire du **hamster Grignote** (qu'il a abandonné dehors) et le **rhum** le transforment ! Il avoue que sa femme l'a « *déguisé en type de gauche* », se proclame « *un vrai rustre* » et déclare que « *le couple [est] la plus terrible épreuve que Dieu puisse nous infliger* ».\n"
            "• **Pour l'examen** : Il illustre la **rébellion contre la soumission conjugale** et le registre burlesque."
        )
        spoken = "Michel Houllié est quincaillier. Au début il paraît super sympa : il sert le clafoutis, le café, il calme le jeu. Mais quand on découvre qu'il a abandonné le hamster de sa fille dehors et qu'il commence à boire du rhum, son vrai visage apparaît ! Il se rebelle contre sa femme qui l'avait déguisé en type de gauche et critique durement le mariage."
        return r, spoken, "relaxed"

    if "annette" in q:
        r = (
            "**Annette Reille** (mère de Ferdinand) travaille dans la gestion de patrimoine.\n\n"
            "• **Au début** : Douce, effacée et polie, elle encaisse les reproches de Véronique tout en souffrant en silence de l'indifférence d'Alain (*« ce qui se passe à distance est toujours plus important »*).\n"
            "• **Le basculement** : Ses émotions refoulées explosent d'abord par le corps (**le vomi**), puis par les mots (elle devient vulgaire et défend son fils) et les actes (**portable noyé, tulipes décapitées**).\n"
            "• **Pour l'examen** : Elle montre comment la **colère refoulée** finit par exploser de façon incontrôlable."
        )
        spoken = "Annette Reille est d'abord la plus polie et la plus réservée, mais elle étouffe de colère parce que son mari Alain ne s'intéresse qu'à son téléphone. Ses nerfs lâchent d'abord physiquement quand elle vomit sur les livres d'art, puis elle se libère totalement : elle noie le portable d'Alain dans le vase et massacre les tulipes, avant de fondre en larmes !"
        return r, spoken, "sad"

    # Objects / Symbols
    if any(k in q for k in ["objet", "symbole", "vomi", "kokoschka", "portable", "téléphone", "tulipe", "rhum", "clafoutis", "kouros", "sèche-cheveux"]):
        r = (
            "Les **objets symboliques** sont un sujet classique d'examen sur *Le Dieu du carnage* ! Retiens ces 6 là :\n\n"
            "1. **Les livres d'art (Kokoschka) + le vomi** : L'art et la culture sont impuissants face aux pulsions incontrôlables.\n"
            "2. **Le téléphone portable d'Alain** : Aliénation au travail et incommunicabilité. Noyé dans le vase, il brise l'identité d'Alain.\n"
            "3. **Les tulipes** : Symbole de politesse et d'harmonie, littéralement décapitées quand la civilité disparaît.\n"
            "4. **Le rhum** : Désinhibiteur qui fait tomber les masques (*« un petit coup de gnôle et hop le vrai visage apparaît »*).\n"
            "5. **Le clafoutis, le café & le sèche-cheveux** : Objets « temporisateurs » utilisés par Michel pour calmer temporairement les tensions.\n"
            "6. **Le parfum Kouros & le sac à main** : Pulvériser le parfum ou vider le sac devient une façon détournée de blesser l'autre."
        )
        spoken = "Les objets sont super importants pour l'examen ! Retiens les cinq majeurs : le vomi sur le livre de Kokoschka montre l'échec de la culture face aux nerfs ; le portable d'Alain noyé dans le vase montre la dépendance au travail ; les tulipes décapitées symbolisent la mort de la politesse ; le rhum libère la violence alors que le clafoutis et le sèche-cheveux essayaient de calmer le jeu !"
        return r, spoken, "happy"

    # Quotes / Citations
    if any(k in q for k in ["citation", "phrase clé", "phrases clés", "citer"]):
        quotes = book["study"]["quotes"][:5]
        lines = [f"• **{q['speaker']}** : « *{q['quote']}* » — {q['analysis']}" for q in quotes]
        r = "Voici **5 citations en or** faciles à retenir pour ton examen :\n\n" + "\n".join(lines)
        spoken = "Voici quatre citations faciles à retenir pour ton examen ! Premièrement, Alain : Je crois au dieu du carnage, c'est le seul qui gouverne depuis la nuit des temps. Deuxièmement, Véronique au début : Il existe encore un art de vivre ensemble, non ? Troisièmement, Michel avec le rhum : Un petit coup de gnôle et hop le vrai visage apparaît. Et enfin Yasmina Reza elle-même : La morale s'arrête là où les nerfs commencent !"
        return r, spoken, "happy"

    # Essay / Dissertation plan
    if any(k in q for k in ["plan", "dissertation", "commentaire", "examen", "problématique", "sujet"]):
        ep = book["study"]["essay_plans"][0]
        parts_md = "\n".join(f"• **{p['title']}** : {p['details']}" for p in ep["parts"])
        r = (
            f"Voici un **plan de dissertation béton** prêt pour l'examen !\n\n"
            f"**Sujet** : {ep['subject']}\n"
            f"**Problématique** : *{ep['problematique']}*\n\n"
            f"{parts_md}\n\n"
            f"*(Astuce : tu trouveras 3 plans complets dans l'onglet **🎓 Résumé & Examens → Plans Dissertation** !)*"
        )
        spoken = f"Voici un plan super efficace sur le sujet : la civilisation n'est-elle qu'un vernis fragile ? En grand un, montre le vernis de politesse au début avec les livres d'art, les tulipes et la déclaration à l'amiable. En grand deux, analyse le dérapage progressif avec le vomi, le rhum et la violence physique. Et en grand trois, élargis sur la nature humaine avec Freud, le dieu du carnage et le symbole du hamster Grignote !"
        return r, spoken, "happy"

    # Comedy / Tragedy / Huis clos / Structure
    if any(k in q for k in ["comique", "tragique", "burlesque", "genre", "registre", "huis clos", "structure", "unité", "actes", "scènes"]):
        r = (
            "**Genre, structure et registres** (incontournable à l'examen !) :\n\n"
            "• **Structure** : Huis clos continu **sans actes ni scènes**, qui respecte la règle classique des **trois unités** (lieu : le salon des Houllié ; temps : ~1h30 en temps réel ; action : régler la bagarre). Cela crée un effet d'étouffement et d'escalade sans pause !\n"
            "• **Comique & Burlesque** : Comique de situation (vomi, sèche-cheveux, portable noyé), de mots (mélange de langue soutenue et d'injures) et de caractère (hypocrisie).\n"
            "• **Pathétique & Tragique** : Derrière le rire, chaque personnage est seul et malheureux dans son couple. C'est une **comédie grinçante** (ou « théâtre de dérapage »)."
        )
        spoken = "Pour la structure, retiens que c'est un huis clos continu sans acte ni scène, qui respecte les trois unités classiques : un seul lieu, le salon, un seul temps réel, et une seule action. Côté registres, Yasmina Reza mélange le comique burlesque qui fait rire et le pathétique qui révèle la solitude profonde des personnages. On parle donc de comédie grinçante !"
        return r, spoken, "relaxed"

    # Ending / Fin / Dénouement
    if any(k in q for k in ["fin", "dénouement", "termine", "dernière scène", "silence"]):
        r = (
            "Le **dénouement** (pages 76 à 78) est brillant pour un commentaire :\n\n"
            "• Après le chaos (tulipes décapitées, portable noyé, pleurs d'Annette qui avoue « *C'est le pire jour de ma vie aussi* »), tout le monde est figé dans un **« long temps de stupeur »**.\n"
            "• Le téléphone fixe sonne : c'est Camille qui s'inquiète pour **Grignote**. Véronique la rassure en disant que le hamster est « *omnivore comme nous* ».\n"
            "• Dernières répliques : Michel murmure *« Si ça se trouve, cette bête festoie à l'heure qu'il est »*, Véronique répond *« Non »*, silence, puis Michel conclut : **« Qu'est-ce qu'on sait ? »**.\n"
            "• **Sens** : Fin ouverte et désenchantée — aucune réconciliation, les adultes sortent vaincus et vidés."
        )
        spoken = "La fin est géniale à analyser ! Après l'explosion où les tulipes sont décapitées et le portable noyé, tout retombe dans la stupeur. La fille des Houllié appelle pour son hamster, et Michel conclut sur deux répliques célèbres : si ça se trouve, cette bête festoie à l'heure qu'il est, puis : qu'est-ce qu'on sait ? C'est une fin ouverte, sans réconciliation, qui montre la défaite morale des adultes."
        return r, spoken, "sad"

    # Current page question
    if any(k in q for k in ["où on en est", "cette page", "passage actuel", "ici", "explique ce passage"]):
        snippet = current_text[:220] if current_text else "Nous sommes au début de la pièce."
        r = f"Nous sommes actuellement à la **page {current_page}** :\n\n> « *{snippet}* »\n\nÀ ce stade, observe comment le ton et le rapport de force évoluent entre les deux couples ! Pose-moi une question précise sur une réplique ou un personnage si tu veux qu'on l'analyse."
        spoken = f"Nous sommes actuellement à la page {current_page}. Ici, observe bien comment la tension monte entre les personnages et comment le langage révèle leurs vrais sentiments. Dis-moi si tu veux analyser un mot ou un personnage précis !"
        return r, spoken, "relaxed"

    # Generic retrieval across ALL 4 PDFs!
    hits = search_passages(book, msg, top_k=3)
    if hits:
        best_src, best_txt = hits[0][1], hits[0][2]
        excerpt = re.sub(r"\s+", " ", best_txt).strip()[:360]
        extra = ""
        if len(hits) > 1:
            ex2 = re.sub(r"\s+", " ", hits[1][2]).strip()[:200]
            extra = f"\n\n• **Autre passage lié ({hits[1][1]})** : « {ex2}… »"
        r = f"Voici ce que je retrouve dans les documents (**{best_src}**) :\n\n« {excerpt}… »{extra}\n\nVeux-tu que je t'explique ce point encore plus simplement pour ton examen ?"
        spoken = f"D'après le texte et les analyses, voici ce qu'il faut retenir de {best_src} : {excerpt[:260]}."
        return r, spoken, "relaxed"

    r = f"Bonne question ! Pour **Le Dieu du carnage**, tu peux me demander un **résumé simple**, l'explication du **titre**, le rôle d'un **personnage** (Véronique, Michel, Annette, Alain), un **symbole** (hamster Grignote, vomi, portable, tulipes, rhum), des **citations clés** ou un **plan de dissertation** ✨"
    spoken = "Bonne question ! Tu peux me demander le résumé simple, l'explication du titre, l'analyse d'un personnage, les symboles comme le hamster ou le portable, des citations clés ou un plan de dissertation !"
    return r, spoken, "happy"


@app.post("/api/chat")
def api_chat(req: ChatRequest):
    book = load_book(req.book_id)
    if book["id"] == "le-dieu-du-carnage":
        reply, spoken, emotion = answer_le_dieu_du_carnage(
            req.message, book, req.current_page, req.current_text, req.char_name
        )
        return {"reply": reply, "spoken_reply": spoken, "emotion": emotion}

    # Generic uploaded PDF book Q&A
    q = req.message.lower()
    if any(k in q for k in ["résume", "resume", "résumé", "en bref", "essentiel"]):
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

    reply = f"Je n'ai pas trouvé ce mot exact dans **{book['title']}**. Essaie avec un mot-clé présent dans le texte ou demande-moi un résumé !"
    return {"reply": reply, "spoken_reply": reply, "emotion": "surprised"}


# ===== Network Info (for instant Phone / iPad Wi-Fi QR Code!) =====
import socket


@app.get("/api/network-info")
def api_network_info():
    lan_ip = None
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        lan_ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass
    return {
        "lan_ip": lan_ip,
        "port": 8000,
        "lan_url": f"http://{lan_ip}:8000" if lan_ip else None,
    }


@app.get("/manifest.json")
def serve_manifest():
    return FileResponse(str(PUBLIC_DIR / "manifest.json"), media_type="application/manifest+json")


# ===== Static Mounts =====
app.mount("/cache/tts", StaticFiles(directory=str(TTS_CACHE_DIR)), name="tts_cache")
app.mount("/models", StaticFiles(directory=str(PUBLIC_DIR / "models")), name="models")
app.mount("/vendor", StaticFiles(directory=str(PUBLIC_DIR / "vendor")), name="vendor")
app.mount("/img", StaticFiles(directory=str(PUBLIC_DIR / "img")), name="img")
app.mount("/css", StaticFiles(directory=str(PUBLIC_DIR / "css")), name="css")
app.mount("/js", StaticFiles(directory=str(PUBLIC_DIR / "js")), name="js")


@app.get("/")
def serve_index():
    return FileResponse(str(PUBLIC_DIR / "index.html"))
