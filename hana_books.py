"""Turns an imported document into what Hana reads: passages, chapters, and notes made without AI."""
import html
import io
import math
import random
import re
import unicodedata
from collections import Counter

import pymupdf

TEXT_SUFFIXES = (".txt", ".md")
IMPORT_SUFFIXES = (".pdf", ".epub", ".mobi", ".fb2", *TEXT_SUFFIXES)
MAX_PAGES = 800
MAX_PASSAGE = 340

SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
HEADING = re.compile(
    r"^(chapitre|partie|acte|sc[eè]ne|livre|introduction|conclusion|prologue|[ée]pilogue|le[çc]on|s[ée]ance|fable"
    r"|[IVX]{1,5}\s*[.):–—-]|\d{1,2}(\.\d{1,2})*\s*[.):–—-])",
    re.IGNORECASE,
)
LIGATURES = str.maketrans({"ﬁ": "fi", "ﬂ": "fl", "ﬀ": "ff", "ﬃ": "ffi", "ﬄ": "ffl", "\u00ad": None, "\u00a0": " "})

STOPWORDS = set(
    """le la les un une des du de et ou est sont dans sur pour par avec sans que qui quoi quel quelle quels quelles
    comment pourquoi ce cet cette ces cela ceci mon ma mes ton ta tes son sa ses nous vous ils elles je tu il elle on
    me te se ne pas plus moins tres bien fait peux peut moi toi lui leur leurs tout tous toute toutes etre avoir faire
    dire explique donne parle piece oeuvre aussi mais donc alors comme quand cest jai quil vraiment genre truc chose
    savoir veux voudrais dis raconte etait etaient avait avaient apres avant entre encore toujours jamais meme memes
    autre autres celui celle ceux celles dont vers chez sous page pages chapitre partie peuvent doit doivent faut ainsi
    depuis pendant contre parce notre votre nos vos etant ayant sera serait seront aurait aura voici voila trop peu
    beaucoup deux trois quatre cinq puis lors lorsque tandis cependant pourtant afin selon ailleurs notamment certains
    certaines plusieurs chaque aucun aucune rien personne moment fois jour jours grand grande petit petite soit etc
    the and for that with this from have were their about""".split()
)


def fold(text: str) -> str:
    """Lowercase without accents, to compare words."""
    decomposed = unicodedata.normalize("NFD", text.lower().replace("œ", "oe").replace("æ", "ae"))
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def key_words(text: str, min_len: int = 3) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", fold(text)) if len(w) >= min_len and w not in STOPWORDS]


# ===== Import =====
def _text_to_pdf(raw: bytes) -> bytes:
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", "replace")
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text.replace("\r\n", "\n")) if p.strip()]
    if not paragraphs:
        raise ValueError("Ce texte est vide.")
    body = "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in paragraphs)
    story = pymupdf.Story(html=body, user_css="body{font-family:serif;font-size:12px;line-height:1.5}")
    out = io.BytesIO()
    writer = pymupdf.DocumentWriter(out)
    sheet = pymupdf.paper_rect("a5")
    more, pages = 1, 0
    while more and pages < MAX_PAGES:
        device = writer.begin_page(sheet)
        more, _ = story.place(sheet + (42, 48, -42, -48))
        story.draw(device)
        writer.end_page()
        pages += 1
    writer.close()
    return out.getvalue()


def to_pdf(raw: bytes, suffix: str) -> bytes:
    """Every supported format becomes a PDF, so the reader, the page view and the vault have one path."""
    if b"%PDF" in raw[:1024]:
        return raw
    if suffix in TEXT_SUFFIXES:
        return _text_to_pdf(raw)
    if suffix not in IMPORT_SUFFIXES or suffix == ".pdf":
        raise ValueError("Ce fichier n'est pas un vrai PDF : il est abîmé ou n'a pas fini de se télécharger.")
    with pymupdf.open(stream=raw, filetype=suffix[1:]) as source:
        toc = source.get_toc()
        with pymupdf.open("pdf", source.convert_to_pdf()) as pdf:
            if toc:
                pdf.set_toc(toc)
            return pdf.tobytes(garbage=3, deflate=True)


def page_blocks(page) -> list[str]:
    return [b[4].strip() for b in page.get_text("blocks") if b[6] == 0 and b[4].strip()]


def drop_running_lines(pages: list[tuple[int, list[str]]]) -> list[tuple[int, list[str]]]:
    """Removes page numbers and repeated headers/footers, which are painful to hear on every page."""
    def shape(block: str) -> str:
        return re.sub(r"\d+", "#", fold(re.sub(r"\s+", " ", block))).strip()

    edges = Counter()
    for _, blocks in pages:
        edges.update({shape(b) for b in (*blocks[:2], *blocks[-2:]) if len(b) < 120})
    needed = max(3, len(pages) * 0.25)
    cleaned = []
    for pno, blocks in pages:
        last = len(blocks) - 1
        kept = []
        for i, block in enumerate(blocks):
            at_edge = i < 2 or i > last - 2
            is_number = re.fullmatch(r"\W*(page\s*)?\d{1,4}\W*", block, re.IGNORECASE)
            if at_edge and (is_number or edges[shape(block)] >= needed):
                continue
            kept.append(block)
        cleaned.append((pno, kept))
    return cleaned


def _paragraphs(pages: list[tuple[int, list[str]]]) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for pno, blocks in pages:
        for block in blocks:
            text = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", block.translate(LIGATURES))
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) < 3:
                continue
            # A sentence cut by a page or a column break continues in the next block
            if out and text[0].islower() and out[-1][1][-1] not in ".!?…:;»\"":
                out[-1] = (out[-1][0], f"{out[-1][1]} {text}")
            else:
                out.append((pno, text))
    return out


def split_passages(text: str, limit: int = MAX_PASSAGE) -> list[str]:
    """Groups whole sentences into passages short enough to be voiced quickly."""
    out, current = [], ""
    for sentence in SENTENCE_END.split(text):
        while len(sentence) > limit:
            cut = max(sentence.rfind(", ", 120, limit) + 1, 0) or sentence.rfind(" ", 120, limit)
            cut = cut if cut > 0 else limit
            if current:
                out.append(current)
                current = ""
            out.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if current and len(current) + len(sentence) + 1 > limit:
            out.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        out.append(current)
    return out


def _chapters(toc: list, segments: list[dict], num_pages: int) -> list[dict]:
    def entry(title: str, seg: dict) -> dict:
        return {"title": re.sub(r"\s+", " ", title).strip()[:80], "page": seg["page"], "start_index": seg["id"]}

    found = []
    for level, title, page, *_ in toc:
        seg = next((s for s in segments if s["page"] >= page), None)
        if level <= 2 and title.strip() and seg:
            found.append(entry(title, seg))
    if len(found) < 2:
        found = [entry(s["text"], s) for s in segments if len(s["text"]) <= 80 and HEADING.match(s["text"])]
    if len(found) < 2:
        step, next_page, found = max(1, num_pages // 8), 1, []
        for seg in segments:
            if seg["page"] >= next_page:
                found.append(entry(seg["text"][:42] + "…", seg))
                next_page = seg["page"] + step
    return found[:60]


def build_book(pages: list[tuple[int, list[str]]], toc: list, title: str, book_id: str, pdf_name: str, num_pages: int) -> dict:
    segments = []
    for pno, paragraph in _paragraphs(drop_running_lines(pages)):
        for text in split_passages(paragraph):
            segments.append({
                "id": len(segments), "page": pno + 1, "sheet": pno, "side": "full", "phase": "", "speaker": None,
                "type": "dialogue", "text": text, "tts_text": text, "footnotes": [],
            })
    chapters = _chapters(toc, segments, num_pages)
    return {
        "id": book_id,
        "title": title,
        "author": "Mon document",
        "pdf_file": pdf_name,
        "has_pdf": True,
        "is_spread_pdf": False,
        "num_pages": num_pages,
        "num_segments": len(segments),
        "chapters": chapters,
        "segments": segments,
        "study": offline_notes(title, segments, num_pages, chapters),
        "chat_suggestions": [
            f"Résume-moi « {title[:40]} » simplement",
            "Que se passe-t-il au début ?",
            "Quels sont les points importants ?",
        ],
    }


# ===== Notes without AI: only real sentences from the document =====
def offline_notes(title: str, segments: list[dict], num_pages: int, chapters: list[dict]) -> dict:
    sentences = [(s["page"], s["id"], t.strip()) for s in segments for t in SENTENCE_END.split(s["text"]) if t.strip()]
    good = [x for x in sentences if 45 <= len(x[2]) <= 280 and x[2][-1] in ".!?…»" and not x[2][0].islower()]
    if len(good) < 4:
        good = [x for x in sentences if len(x[2]) >= 20] or sentences

    counts: Counter = Counter()
    shown: dict[str, str] = {}
    for _, _, text in sentences:
        for word in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿœŒ]{5,}", text):
            key = fold(word)
            if key in STOPWORDS:
                continue
            key = key.rstrip("sx") or key
            counts[key] += 1
            shown.setdefault(key, word.lower())

    def keys_of(text: str) -> set[str]:
        return {(w.rstrip("sx") or w) for w in key_words(text, 5)} & counts.keys()

    def score(text: str) -> float:
        keys = keys_of(text)
        return sum(math.log(1 + counts[k]) for k in keys) / (len(keys) + 3)

    def best(rows: list, n: int) -> list:
        return sorted(sorted(rows, key=lambda r: score(r[2]), reverse=True)[:n], key=lambda r: r[1])

    def slices(rows: list, n: int) -> list[list]:
        size = max(1, math.ceil(len(rows) / n))
        return [rows[i:i + size] for i in range(0, len(rows), size)]

    top = [k for k, _ in counts.most_common(8)]
    labels = [shown[k] for k in top]
    bullets = [row for part in slices(good, 6) for row in best(part, 1)]

    phases = []
    marks = chapters if 2 <= len(chapters) <= 14 else [
        {"title": "", "page": part[0][0], "start_index": part[0][1]} for part in slices(good, 5)
    ]
    for i, mark in enumerate(marks):
        end = marks[i + 1]["start_index"] if i + 1 < len(marks) else len(segments)
        rows = [r for r in good if mark["start_index"] <= r[1] < end]
        if not rows:
            continue
        local = Counter(k for r in rows for k in keys_of(r[2]))
        words = [shown[k] for k, _ in local.most_common(3)]
        first, last = mark["page"], rows[-1][0]
        phases.append({
            "title": mark["title"] or ", ".join(words).capitalize(),
            "pages": f"Page {first}" if first == last else f"Pages {first} à {last}",
            "jump_index": mark["start_index"],
            "summary": " ".join(r[2] for r in best(rows, 2)),
            "exam_point": f"Mots à retenir : {', '.join(words)}." if words else "",
        })

    names: Counter = Counter()
    first_seen: dict[str, tuple[int, str]] = {}
    for page, _, text in sentences:
        for name in re.findall(r"(?<=[a-zà-öø-ÿ,;:]\s)([A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]{2,18})\b", text):
            if fold(name) not in STOPWORDS:
                names[name] += 1
                first_seen.setdefault(name, (page, text))

    def example(key: str) -> tuple[int, str]:
        return next(((p, t) for p, _, t in good if key in keys_of(t)), (1, ""))

    themes = []
    for key in top[:6]:
        page, text = example(key)
        themes.append({
            "category": "MOT-CLÉ", "title": shown[key].capitalize(),
            "meaning": f"Revient {counts[key]} fois." + (f" Page {page} : « {text} »" if text else ""), "exam_use": "",
        })

    quotes, used_pages = [], set()
    for page, _, text in sorted(good, key=lambda r: score(r[2]), reverse=True):
        if page in used_pages and num_pages > 6:
            continue
        used_pages.add(page)
        theme = max(keys_of(text), key=lambda k: counts[k], default="")
        quotes.append({
            "speaker": f"Page {page}", "theme": shown.get(theme, "passage clé"), "quote": text,
            "analysis": "Ce passage réunit plusieurs mots importants du texte. À toi de dire ce qu’il montre.",
        })
        if len(quotes) == 6:
            break

    minutes = max(1, round(sum(len(s["text"]) for s in segments) / 15 / 60))
    keywords = ", ".join(labels[:4])
    return {
        "source": "extraits",
        "overview": {
            "pitch": f"Des repères tirés mot pour mot de tes {num_pages} page{'s' if num_pages > 1 else ''} : "
                     "les phrases les plus riches, sans reformulation.",
            "intro_speech": f"Voici les phrases les plus importantes de {title}.",
            "facts": [
                f"{num_pages} page{'s' if num_pages > 1 else ''}, {len(segments)} passages",
                f"Environ {minutes} min d’écoute",
                *([f"Mots qui reviennent le plus : {keywords}"] if keywords else []),
            ],
            "bullets": [f"Page {page} : {text}" for page, _, text in bullets],
            "exam_tip": "Écoute d’abord les phrases clés, suis la frise, puis teste-toi avec les mots manquants du quiz.",
        },
        "audio_summary_script": [
            {"title": "Pour commencer", "text": f"Voici les phrases les plus importantes de {title}."},
            *[{"title": f"Page {page}", "text": text} for page, _, text in bullets],
        ],
        "phases": phases,
        "characters": [
            {"name": name, "role": f"Cité {n} fois", "summary": f"Première apparition page {first_seen[name][0]}.",
             "evolution": "", "quote": first_seen[name][1]}
            for name, n in names.most_common(6) if n >= 3
        ],
        "symbols_and_themes": themes,
        "quotes": quotes,
        "essay_plans": [],
        "quiz": _missing_word_quiz(title, good, [shown[k] for k, _ in counts.most_common(40)]),
    }


def _missing_word_quiz(title: str, rows: list, vocabulary: list[str], limit: int = 8) -> list[dict]:
    rng = random.Random(title)
    rows = rows[:]
    rng.shuffle(rows)
    quiz, used = [], set()
    for page, _, text in rows:
        hit = next(
            (m for w in vocabulary if w not in used for m in [re.search(rf"\b{re.escape(w)}\b", text, re.IGNORECASE)] if m),
            None,
        )
        if not hit:
            continue
        answer = hit.group(0).lower()
        plural = answer.endswith(("s", "x"))
        others = [w for w in vocabulary if fold(w)[:5] != fold(answer)[:5] and w.endswith(("s", "x")) == plural]
        if len(others) < 3:
            continue
        options = [answer, *rng.sample(others, 3)]
        rng.shuffle(options)
        used.add(answer)
        quiz.append({
            "question": f"Quel mot manque, page {page} ? « {text[:hit.start()]}_____{text[hit.end():]} »",
            "options": options,
            "answer": options.index(answer),
            "explanation": f"Page {page} : « {text} »",
        })
        if len(quiz) == limit:
            break
    return quiz


# ===== Search =====
def find_note(book: dict, query: str) -> str:
    """The study note that answers a question, or "" when none covers at least half of its words."""
    study = book.get("study") or {}
    if study.get("source") == "extraits":
        return ""  # these notes only repeat the text
    notes = {}  # searched text -> answer
    for q in study.get("quiz", []):
        answer = f"{q['options'][q['answer']]}. {q.get('explanation', '')}".strip()
        notes[f"{q['question']} {answer}"] = answer
    for kind, fields in (("phases", ("title", "summary", "exam_point")), ("characters", ("name", "role", "summary")), ("symbols_and_themes", ("title", "meaning"))):
        for item in study.get(kind, []):
            title, *rest = [item.get(f) or "" for f in fields]
            notes[" ".join([title, *rest])] = f"**{title}** : " + " ".join(r.rstrip(".") + "." for r in rest if r)
    best = find_passages({"segments": [{"page": 0, "text": t} for t in notes]}, query, 1)
    if not best:
        return ""
    terms = {w[:6] for w in key_words(query)}
    covered = terms & {w[:6] for w in key_words(best[0][2])}
    return notes[best[0][2]] if len(covered) * 2 >= len(terms) else ""


def find_passages(book: dict, query: str, top_k: int = 3) -> list[tuple[float, str, str]]:
    """Best passages for a question, as (score, source, text). Rare words weigh more than common ones."""
    terms = {w[:6] for w in key_words(query)}
    titles = {c["title"] for c in book.get("chapters", [])}
    segments = [s for s in book.get("segments", []) if s["text"].rstrip(".") not in titles]
    if not terms or not segments:
        return []
    hits = [({w[:6] for w in key_words(s["text"])} & terms, s) for s in segments]
    frequency = Counter(t for found, _ in hits for t in found)
    scored = [
        (sum(math.log(1 + len(segments) / frequency[t]) for t in found), f"Page {s['page']}", s["text"])
        for found, s in hits if found
    ]
    return sorted(scored, key=lambda row: row[0], reverse=True)[:top_k]
