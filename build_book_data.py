import os
import re
import json

EXTRACTED_DIR = "/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/17f98806-0e18-4892-a253-536e0f06a234/scratch/extracted"
OUT_DIR = "/home/antigravity/anime-reader/data/books"
os.makedirs(OUT_DIR, exist_ok=True)

SPEAKER_RE = re.compile(
    r"^(?:[\d\W_]{0,6})?(VÉRONIQUE|VERONIQUE|MICHEL|ANNETTE|ALAIN)"
    r"(?:\s+(?:HOULLIÉ|HOULLIE|REILLE))?"
    r"(?:\s*\(([^)]{1,140})\))?"
    r"\s*[\.,:]\s*(.*)$"
)

FOOTNOTE_LINE_RE = re.compile(r"^\s*[1-9]\s*[\.,]\s+[A-ZÀÂÄÉÈÊËÎÏÔÖÙÛÜÇ]")
HYPHEN_KEEP = {
    "aspirant", "mouton", "qu'est", "est", "peut", "celui", "celle", "ceux", "celles",
    "dix", "vingt", "trente", "quarante", "cinquante", "soixante", "quatre",
    "sèche", "face", "rendez", "procès", "après", "avant", "sous", "non", "auto",
    "demi", "mi", "grand", "petit", "sage", "saint", "sainte", "jean", "marie",
    "là", "ci", "moi", "toi", "lui", "elle", "nous", "vous", "eux", "elles",
    "quartier", "porte", "garde", "coupe", "casse", "laisse", "tire", "passe",
    "faux", "bien", "mal", "tout", "tous", "haut", "bas", "entre", "contre", "sur",
    "par", "vis", "tête", "main", "pied", "bout", "arc", "chef", "hors", "sans",
    "très", "plus", "moins", "beaucoup", "quelque", "long", "court", "plein",
    "week", "self", "check", "best", "ex", "anti", "co", "re", "néo", "proto",
}

def clean_ocr_line(line: str) -> str:
    s = line.strip()
    if not s:
        return ""
    # Strip stray OCR margin symbols & line numbers at start of line
    s = re.sub(r"^(?:[»«°•|—–_~*]+\s*)+", "", s)
    s = re.sub(r"^(?:\d{1,3}|io|is|ws|us|ae|æ|es)\s+(?=[A-ZÀÂÉÈÊËÎÏÔÖÙÛÜÇa-zàâéèêëîïôöùûüç«\"(])", "", s)
    # Strip trailing vertical bar or stray margin marks
    s = re.sub(r"\s*[|_]+\s*$", "", s)
    return s.strip()

def fix_ocr_text(text: str) -> str:
    if not text:
        return ""
    t = text
    # Fix common French OCR artifacts
    replacements = [
        ("connaïssance", "connaissance"),
        ("Reiïlle", "Reille"),
        ("Reiïlles", "Reilles"),
        ("Houllié.", "Houllié."),
        ("on:ne", "on ne"),
        ("Flottements.", "Flottement."),
        ("flottements.", "flottement."),
        ("Léger flottements", "Léger flottement"),
        ("c'est-à- dire", "c'est-à-dire"),
        ("nest ", "n'est "),
        ("n'est ", "n'est "),
        ("seffondre", "s'effondre"),
        ("saffale", "s'affale"),
        ("sapproche", "s'approche"),
        ("séloigne", "s'éloigne"),
        ("sarrête", "s'arrête"),
        ("sassied", "s'assied"),
        ("sexclame", "s'exclame"),
        ("VOtre", "votre"),
        ("Maïs ", "Mais "),
        ("(5! ", "(il "),
        ("!.…", "!..."),
        ("?.…", " ?..."),
        ("?…", " ?..."),
        ("!…", " !..."),
        ("…", "..."),
        ("\\", ""),
    ]
    for a, b in replacements:
        t = t.replace(a, b)

    # Remove footnote superscript numbers glued to words: e.g. "verbale2," "tuméfaction3" "prothèse2" "sécurité4,"
    t = re.sub(r"([a-zàâäéèêëîïôöùûüç]{3,})([1-9])(?=[\s,.;:!?»)\]]|$)", r"\1", t)
    # Remove stray OCR superscript '4' misread as ä/ö/å at end of a French word (never valid in French)
    t = re.sub(r"([a-zàâéèêëîïôöùûüç]{2,})[äöå](?=[\s,.;:!?»)\]]|$)", r"\1", t)
    # Remove OCR misread superscript "1" as "l" ONLY on lowercase French endings that never take a trailing 'l'
    t = re.sub(
        r"\b([a-zàâäéèêëîïôöùûüç]{2,}(?:elle|ique|ale|ole|ule|ude|age|ure|ise|ose|use|anse|ense|ance|ence|onse|ie|ée|té|ble|cle|fle|gle|ple|tre|dre|bre|pre|vre|phe|the|gne|que|sse|tte|nne|mme|rre|isme|iste|aire|oire|ère|èse|ème|ène|ège|ève|ète|ède|èce|être|onde|ande|ende|ente|ante|onte|inte|este|oste|uste|aste))l(?=[,.;:!?»)\]]|\s+[a-zàâéè])",
        r"\1",
        t,
    )
    # Fix mid-sentence stray capital "Le " or "La " after lowercase word (frequent Tesseract quirk in this font)
    t = re.sub(r"([a-zàâäéèêëîïôöùûüç,]\s+)(Le|La|Les)\s+(?=[a-zàâäéèêëîïôöùûüç])", lambda m: m.group(1) + m.group(2).lower() + " ", t)
    # Normalize spaces around punctuation
    t = re.sub(r"\s+([,.;])", r"\1", t)
    t = re.sub(r"\s{2,}", " ", t)
    return t.strip()

def join_lines_dehyphenate(lines):
    out = ""
    for raw in lines:
        line = clean_ocr_line(raw)
        if not line:
            continue
        if not out:
            out = line
            continue
        if out.endswith("-") and not out.endswith("--"):
            # Decide whether to drop line-break hyphen
            m = re.search(r"([A-Za-zÀ-ÿ']+)-$", out)
            prefix = m.group(1).lower() if m else ""
            if prefix in HYPHEN_KEEP or (line and line[0].isupper()):
                out = out + line
            else:
                out = out[:-1] + line
        else:
            out = out + " " + line
    return fix_ocr_text(out)

def split_footnotes(raw_text: str):
    lines = raw_text.splitlines()
    body_lines = []
    footnotes = []
    in_footnotes = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        # Horizontal rule or footnote numbering at bottom of page
        if re.match(r"^[_\-—–=]{4,}$", stripped):
            in_footnotes = True
            continue
        if idx >= max(2, len(lines) - 9) and FOOTNOTE_LINE_RE.match(stripped):
            in_footnotes = True
        if in_footnotes:
            if stripped:
                # Merge wrapped footnote continuation lines
                if FOOTNOTE_LINE_RE.match(stripped) or not footnotes:
                    footnotes.append(fix_ocr_text(stripped))
                else:
                    footnotes[-1] = fix_ocr_text(footnotes[-1] + " " + stripped)
        else:
            body_lines.append(line)
    return body_lines, footnotes

def page_to_phase(page_num: int) -> str:
    if page_num <= 16:
        return "Phase 1 · La rencontre polie & la déclaration"
    if page_num <= 28:
        return "Phase 2 · Le clafoutis, les tensions & les appels"
    if page_num <= 45:
        return "Phase 3 · L'incident du vomi & la chute des masques"
    if page_num <= 61:
        return "Phase 4 · Le rhum, le hamster & la guerre des sexes"
    return "Phase 5 · Chaos total, portable noyé & silence final"

def make_tts_text(text: str, speaker: str = None, seg_type: str = "dialogue") -> str:
    t = text
    # Make French TTS flow naturally with zero awkward symbols
    t = t.replace("«", "").replace("»", "").replace('"', "")
    t = re.sub(r"\.\.\.+", ", ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t

def build_play_segments():
    split_data = json.load(open(os.path.join(EXTRACTED_DIR, "texte_split.json"), encoding="utf-8"))
    pages = split_data["pages"]

    # Sheets 5..40: sheet 5L = book page 8 (Cast), sheet 5R = book page 9 (Opening)... sheet 40L = book page 78 (End of play!)
    # Let's include sheet 5L through sheet 40L cleanly.
    segments = []
    seg_id = 0
    pending_speaker = None
    pending_lines = []
    pending_meta = None

    def flush_pending():
        nonlocal seg_id, pending_speaker, pending_lines, pending_meta
        if not pending_lines or not pending_meta:
            pending_speaker = None
            pending_lines = []
            pending_meta = None
            return
        text = join_lines_dehyphenate(pending_lines)
        if text and len(text) > 1:
            seg_type = "dialogue" if pending_speaker else "stage_direction"
            segments.append({
                "id": seg_id,
                "page": pending_meta["page"],
                "sheet": pending_meta["sheet"],
                "side": pending_meta["side"],
                "phase": page_to_phase(pending_meta["page"]),
                "speaker": pending_speaker,
                "type": seg_type,
                "text": text,
                "tts_text": make_tts_text(text, pending_speaker, seg_type),
                "footnotes": pending_meta.get("footnotes", []),
            })
            seg_id += 1
        pending_speaker = None
        pending_lines = []
        pending_meta = None

    for p in pages:
        sheet = p["sheet"]
        side = p["side"]
        if sheet < 5 or (sheet == 40 and side == "R") or sheet > 40:
            continue
        book_page = (sheet - 5) * 2 + (8 if side == "L" else 9)

        # Page 8 (sheet 5L) is the cast & setting page — present cleanly as intro block!
        if book_page == 8:
            segments.append({
                "id": seg_id,
                "page": 8,
                "sheet": sheet,
                "side": side,
                "phase": "Présentation · Personnages & Décor",
                "speaker": None,
                "type": "stage_direction",
                "text": "Personnages : Véronique Houllié, Michel Houllié, Annette Reille, Alain Reille (entre quarante et cinquante ans). Un salon. Pas de réalisme. Pas d'éléments inutiles.",
                "tts_text": "Le Dieu du carnage, de Yasmina Reza. Personnages : Véronique Houllié, Michel Houllié, Annette Reille, Alain Reille, entre quarante et cinquante ans. Un salon. Pas de réalisme. Pas d'éléments inutiles.",
                "footnotes": [],
            })
            seg_id += 1
            continue

        body_lines, footnotes = split_footnotes(p["text"])
        page_footnotes_attached = False

        # Group by blank lines AND speaker headers
        for raw_line in body_lines:
            cleaned = clean_ocr_line(raw_line)
            if not cleaned:
                # Blank line often ends a stage direction block
                if pending_speaker is None and pending_lines:
                    flush_pending()
                continue

            # Ignore stray page headers/numbers
            if re.match(r"^(?:Le Dieu du carnage|Yasmina Reza|\d{1,3})$", cleaned, re.IGNORECASE):
                continue

            m = SPEAKER_RE.match(cleaned)
            if m:
                flush_pending()
                spk = m.group(1).upper()
                if spk == "VERONIQUE":
                    spk = "VÉRONIQUE"
                paren = m.group(2)
                rest = m.group(3).strip()
                pending_speaker = spk
                first_line = f"({paren}) {rest}".strip() if paren else rest
                pending_lines = [first_line] if first_line else []
                pending_meta = {
                    "page": book_page,
                    "sheet": sheet,
                    "side": side,
                    "footnotes": footnotes if not page_footnotes_attached else [],
                }
                if footnotes and not page_footnotes_attached:
                    page_footnotes_attached = True
                continue

            # Detect standalone stage directions like "Silence.", "Flottement.", "Léger flottement.", "Un temps.", "Le téléphone sonne."
            is_standalone_stage = bool(re.match(
                r"^(Silence|Flottement|Léger flottement|Un long temps|Un temps|Long silence|Temps|Le téléphone sonne|"
                r"Le portable sonne|Les Houllié|On doit sentir|Au centre|Deux gros|Règne une|Michel |Véronique |Annette |Alain |"
                r"Elle |Il |Ils |Après une hésitation)",
                cleaned
            )) and (len(cleaned) < 115) and (pending_speaker is None or cleaned.endswith(".") and re.match(r"^(Silence|Flottement|Léger flottement|Un long temps|Un temps|Long silence|Le téléphone sonne|Le portable sonne|Après une hésitation|Michel ramasse|Alain entreprend)", cleaned))

            if is_standalone_stage:
                flush_pending()
                pending_speaker = None
                pending_lines = [cleaned]
                pending_meta = {
                    "page": book_page,
                    "sheet": sheet,
                    "side": side,
                    "footnotes": footnotes if not page_footnotes_attached else [],
                }
                if footnotes and not page_footnotes_attached:
                    page_footnotes_attached = True
                continue

            # Continuation of current speaker or stage direction
            if pending_meta is None:
                pending_speaker = None
                pending_meta = {
                    "page": book_page,
                    "sheet": sheet,
                    "side": side,
                    "footnotes": footnotes if not page_footnotes_attached else [],
                }
                if footnotes and not page_footnotes_attached:
                    page_footnotes_attached = True
            pending_lines.append(cleaned)

        # Attach remaining page footnotes to last pending item if any
        if footnotes and not page_footnotes_attached and pending_meta is not None:
            pending_meta["footnotes"] = footnotes
            page_footnotes_attached = True

    flush_pending()

    # Final safety polish: fix very final page line if cut off on p.78 ("Qu'est-ce qu'on sait ?")
    if segments and segments[-1]["page"] >= 77 and segments[-1]["text"].endswith("Qu'"):
        segments[-1]["text"] = "Qu'est-ce qu'on sait ?"
        segments[-1]["tts_text"] = "Qu'est-ce qu'on sait ?"

    return segments

def find_first_index(segments, predicate, fallback=0):
    for i, s in enumerate(segments):
        if predicate(s):
            return i
    return min(fallback, max(0, len(segments) - 1))

def build_chapters(segments):
    return [
        {
            "title": "Début · Présentation & Déclaration",
            "page": 8,
            "start_index": 0,
        },
        {
            "title": "Les tulipes, le clafoutis & les appels d'Alain",
            "page": segments[find_first_index(segments, lambda s: "clafoutis" in s["text"].lower(), 25)]["page"],
            "start_index": find_first_index(segments, lambda s: "clafoutis" in s["text"].lower(), 25),
        },
        {
            "title": "L'incident du vomi sur les livres d'art",
            "page": segments[find_first_index(segments, lambda s: "vomi" in s["text"].lower() or "kokoschka" in s["text"].lower(), len(segments)//3)]["page"],
            "start_index": find_first_index(segments, lambda s: "vomi" in s["text"].lower() or "kokoschka" in s["text"].lower(), len(segments)//3),
        },
        {
            "title": "L'affaire du hamster Grignote",
            "page": segments[find_first_index(segments, lambda s: "hamster" in s["text"].lower() or "grignote" in s["text"].lower(), len(segments)//2)]["page"],
            "start_index": find_first_index(segments, lambda s: "hamster" in s["text"].lower() or "grignote" in s["text"].lower(), len(segments)//2),
        },
        {
            "title": "Le rhum & la guerre des sexes",
            "page": segments[find_first_index(segments, lambda s: "rhum" in s["text"].lower() or "dieu du carnage" in s["text"].lower(), int(len(segments)*0.65))]["page"],
            "start_index": find_first_index(segments, lambda s: "rhum" in s["text"].lower() or "dieu du carnage" in s["text"].lower(), int(len(segments)*0.65)),
        },
        {
            "title": "Le portable noyé & les tulipes décapitées",
            "page": segments[find_first_index(segments, lambda s: "vase" in s["text"].lower() and ("portable" in s["text"].lower() or "tulipes" in s["text"].lower()), int(len(segments)*0.85))]["page"],
            "start_index": find_first_index(segments, lambda s: "vase" in s["text"].lower() and ("portable" in s["text"].lower() or "tulipes" in s["text"].lower()), int(len(segments)*0.85)),
        },
        {
            "title": "Dénouement · L'appel de Camille & le silence",
            "page": segments[max(0, len(segments) - 18)]["page"],
            "start_index": max(0, len(segments) - 18),
        },
    ]

def build_study_guide(segments, chapters):
    return {
        "overview": {
            "pitch": "Deux couples de bourgeois parisiens se réunissent poliment pour régler une bagarre entre leurs fils de onze ans… mais le vernis de politesse explose en un carnage verbal et physique irrésistible.",
            "intro_speech": "Voici la fiche d'identité à glisser dans ton introduction : Le Dieu du carnage est une comédie grinçante de Yasmina Reza, publiée en 2007 chez Albin Michel, jouée en 2008 au Théâtre Antoine à Paris, et adaptée au cinéma par Roman Polanski en 2011 sous le titre Carnage. C'est un huis clos en temps réel, sans acte ni scène, qui respecte la règle classique des trois unités.",
            "facts": [
                "Auteure : Yasmina Reza (née en 1959, aussi connue pour « Art » et « Babylone », Prix Renaudot 2016).",
                "Publication & création : Albin Michel (2007), créée à Zurich (décembre 2006) puis au Théâtre Antoine à Paris (2008).",
                "Adaptation célèbre : film « Carnage » de Roman Polanski (2011) avec Jodie Foster, Kate Winslet, Christoph Waltz et John C. Reilly.",
                "Genre & forme : Comédie grinçante / satirique / burlesque en huis clos, d'un seul tenant (aucun découpage en actes ni en scènes) respectant les trois unités classiques (lieu : le salon des Houllié ; temps : environ 1h30 en temps réel ; action : régler la bagarre des deux enfants).",
            ],
            "bullets": [
                "1. Le déclencheur : Au square de l'Aspirant-Dunant, Ferdinand Reille (11 ans) a frappé Bruno Houllié (11 ans) avec un bâton et lui a cassé deux incisives.",
                "2. La fausse politesse : Les parents de Bruno (Véronique et Michel) invitent les parents de Ferdinand (Annette et Alain) dans leur salon pour rédiger une déclaration d'assurance « à l'amiable ».",
                "3. Les premières fissures : Véronique veut donner des leçons de morale ; Alain est collé à son portable pour défendre un laboratoire pharmaceutique douteux ; les tensions montent autour du mot « armé » et du clafoutis.",
                "4. La bascule (le vomi) : Stressée par l'hypocrisie générale, Annette vomit subitement sur les précieux livres d'art de Véronique (dont le catalogue de Kokoschka) ! Les masques tombent.",
                "5. L'escalade totale : Le rhum coule à flots. Les alliances changent sans arrêt : couples l'un contre l'autre, époux qui se déchirent (l'affaire du hamster Grignote abandonné par Michel), puis guerre des sexes (hommes contre femmes).",
                "6. Le carnage final : Véronique frappe son mari et vide le sac d'Annette ; Annette noie le portable d'Alain dans le vase et décapite les tulipes. Tout se termine dans la stupeur et le silence : les adultes sont pires que leurs enfants.",
            ],
            "exam_tip": "Thèse centrale à placer dans TOUTE copie : Yasmina Reza démontre que la civilisation, la politesse et la morale bourgeoise ne sont qu'un mince vernis. Sous la pression des nerfs (« La morale s'arrête là où les nerfs commencent »), le « dieu du carnage » — nos pulsions primitives et notre sauvagerie — reprend toujours le dessus.",
        },
        "audio_summary_script": [
            {
                "title": "1 · Le contexte en 20 secondes",
                "text": "Coucou ! On révise ensemble Le Dieu du carnage de Yasmina Reza, publié en 2007. Retiens surtout la situation de départ : Ferdinand Reille, onze ans, a cassé deux dents à Bruno Houllié avec un bâton. Leurs parents, deux couples parisiens très polis, se retrouvent dans le salon des Houllié pour régler ça comme des adultes civilisés.",
            },
            {
                "title": "2 · Les quatre personnages à connaître",
                "text": "Retiens les deux couples facilement ! Chez les Houllié : Véronique, obsédée par la morale, la culture et son livre sur le Darfour, mais en réalité très agressive ; et Michel, quincaillier qui joue au gentil mari progressiste avant de révéler son cynisme. Chez les Reille : Alain, avocat d'affaires cynique accro à son portable qui croit au dieu du carnage ; et Annette, d'abord douce et effacée, mais rongée par la colère.",
            },
            {
                "title": "3 · Le déclic qui fait tout exploser",
                "text": "Au début, tout le monde sourit et mange du clafoutis. Mais les piques s'enchaînent. Le moment clé de la pièce, c'est quand Annette, étouffée par le stress, vomit soudainement sur les livres d'art de Véronique ! À partir de là, le vernis de politesse explose pour de bon.",
            },
            {
                "title": "4 · Les 4 grands conflits et le rhum",
                "text": "Une fois le rhum servi, l'alcool libère la vérité. On découvre que Michel a abandonné le hamster Grignote dans la rue ! Les alliances basculent sans arrêt : d'abord une famille contre l'autre, puis mari contre femme, et enfin les hommes contre les femmes. Les adultes deviennent encore plus immatures que leurs enfants.",
            },
            {
                "title": "5 · Les symboles en or pour l'examen",
                "text": "Pour briller à l'examen, cite quatre objets symboliques : le catalogue de Kokoschka sali par le vomi montre l'impuissance de la culture face aux pulsions ; le portable d'Alain noyé dans le vase montre la dépendance moderne ; les tulipes décapitées symbolisent la fin de la politesse ; et le hamster Grignote, ni sauvage ni domestique, représente l'être humain lui-même !",
            },
            {
                "title": "6 · La conclusion gagnante",
                "text": "En conclusion, souviens-toi de la phrase de Yasmina Reza : la morale s'arrête là où les nerfs commencent. Le titre Le Dieu du carnage ne désigne pas seulement les enfants, mais la violence qui dort en chacun des quatre adultes. Voilà, tu maîtrises toute la pièce !",
            },
        ],
        "phases": [
            {
                "title": "La politesse de façade et le procès-verbal",
                "pages": "Pages 8 à 16",
                "jump_index": chapters[0]["start_index"],
                "summary": "Les deux couples se rencontrent dans une atmosphère « grave, cordiale et tolérante ». Mais déjà, le texte juridique rédigé par Véronique (« armé d'un bâton » corrigé en « muni ») crée un déséquilibre : les Reille sont en position d'accusés. Les « légers flottements » trahissent le malaise.",
                "exam_point": "Le langage sert d'abord de masque : les formules de politesse et les compliments sur les tulipes cachent un rapport de force tendu.",
            },
            {
                "title": "Clafoutis, appels professionnels et piques voilées",
                "pages": "Pages 17 à 28",
                "jump_index": chapters[1]["start_index"],
                "summary": "Michel sert café et clafoutis pour calmer le jeu, mais Alain interrompt sans cesse la réunion pour gérer au téléphone un scandale pharmaceutique (un médicament dangereux, l'Antril). Véronique multiplie les leçons de morale et les reproches déguisés.",
                "exam_point": "Le contraste burlesque entre le banal (la recette du clafoutis) et le cynisme brutal (un médicament qui provoque une ataxie) annonce l'explosion.",
            },
            {
                "title": "Le vomissement : la chute brutale des masques",
                "pages": "Pages 29 à 45",
                "jump_index": chapters[2]["start_index"],
                "summary": "Écœurée par l'hypocrisie de la situation et la pression morale, Annette vomit sur la table basse et souille le catalogue d'exposition de Kokoschka. Véronique est horrifiée pour son livre d'art plus que pour son invitée. Quand les Reille reviennent, Annette cesse d'être polie et accuse Bruno d'être aussi en tort.",
                "exam_point": "Symbole clé : le corps et les pulsions (le vomi) détruisent littéralement la culture (les livres d'art). La civilisation est impuissante.",
            },
            {
                "title": "L'affaire Grignote, le rhum et la guerre des sexes",
                "pages": "Pages 46 à 61",
                "jump_index": chapters[3]["start_index"],
                "summary": "Véronique révèle que Michel a jeté dehors le hamster de leur fille (Grignote). Michel se rebelle contre sa femme (« ma femme m'a déguisé en type de gauche ») et sert du rhum. L'alcool désinhibe tout le monde : les deux hommes s'allient contre leurs femmes, tandis qu'Alain expose sa philosophie du « dieu du carnage ».",
                "exam_point": "Les alliances sont totalement versatiles : le conflit passe d'un conflit entre familles à un conflit conjugal, puis à un affrontement hommes/femmes.",
            },
            {
                "title": "Le chaos physique et le silence final",
                "pages": "Pages 62 à 78",
                "jump_index": chapters[5]["start_index"],
                "summary": "La violence devient physique : Véronique frappe Michel et vide le sac d'Annette par terre ; Annette jette le portable d'Alain dans le vase d'eau et décapite les tulipes. Alain est anéanti comme un enfant privé de son jouet. Finalement, Camille appelle pour son hamster, et tout retombe dans un silence pathétique (« Qu'est-ce qu'on sait ? »).",
                "exam_point": "Régression totale : les adultes censés éduquer leurs enfants finissent plus violents et infantiles qu'eux. Fin ouverte et désenchantée.",
            },
        ],
        "characters": [
            {
                "name": "Véronique Houllié",
                "role": "Mère de Bruno · Écrivaine engagée (faussement pacifiste)",
                "summary": "Elle travaille dans une librairie d'art et écrit un livre sur le Darfour. Elle se présente comme la gardienne de la culture, de la tolérance et des « valeurs occidentales », mais se montre moralisatrice, contrôlante et profondément agressive.",
                "evolution": "Son vernis humaniste craque vite : elle se soucie plus de son livre de Kokoschka que d'Annette, frappe son mari Michel et jette le sac d'Annette par terre.",
                "quote": "Il existe encore un art de vivre ensemble, non ?",
            },
            {
                "name": "Michel Houllié",
                "role": "Père de Bruno · Quincaillier (faux gentil pacificateur)",
                "summary": "Au début, il joue le rôle d'hôte accueillant et de mari soumis qui acquiesce à tout ce que dit Véronique, proposant café, clafoutis et sèche-cheveux pour apaiser les tensions.",
                "evolution": "Dès que le secret du hamster Grignote éclate et que le rhum fait effet, il rejette son masque de « type de gauche », se revendique « un vrai rustre » et critique férocement le mariage.",
                "quote": "Le couple, la plus terrible épreuve que Dieu puisse nous infliger.",
            },
            {
                "name": "Annette Reille",
                "role": "Mère de Ferdinand · Conseillère en patrimoine (colère refoulée)",
                "summary": "D'abord réservée, polie et presque effacée face à la culpabilité de son fils, elle souffre en silence de l'indifférence de son mari Alain qui ne vit que pour son travail.",
                "evolution": "Son vomissement marque la rupture : elle libère toute sa rancœur, devient vulgaire et explosive, noie le portable d'Alain dans le vase et massacre les tulipes avant de s'effondrer en pleurs.",
                "quote": "C'est le pire jour de ma vie aussi.",
            },
            {
                "name": "Alain Reille",
                "role": "Père de Ferdinand · Avocat d'affaires cynique",
                "summary": "Opportuniste, brillant, sans scrupules (il défend un laboratoire cachant les effets toxiques d'un médicament) et totalement accro à son téléphone portable. Il assume son cynisme sans hypocrisie.",
                "evolution": "Porte-parole de la thèse du « dieu du carnage », il domine verbalement la pièce… jusqu'à ce qu'Annette noie son portable : privé de son objet-fétiche, il s'effondre comme un petit garçon.",
                "quote": "Je crois au dieu du carnage. C'est le seul qui gouverne, sans partage, depuis la nuit des temps.",
            },
            {
                "name": "Bruno & Ferdinand (absents)",
                "role": "Les deux fils de 11 ans · Catalyseurs invisibles",
                "summary": "Ils n'apparaissent jamais sur scène mais déclenchent toute l'intrigue : Bruno a exclu Ferdinand de sa « bande » en le traitant de « balance », et Ferdinand lui a cassé deux dents avec un bâton.",
                "evolution": "Ironie dramatique : alors que les parents s'entre-déchirent, on comprend que les enfants sont bien plus directs — et que les adultes ne valent pas mieux qu'eux.",
                "quote": "Votre fils est un sauvage… et le vôtre est une balance !",
            },
            {
                "name": "Grignote (le hamster)",
                "role": "Animal de Camille · Double symbolique des humains",
                "summary": "Hamster de la petite fille des Houllié que Michel, dégoûté par son bruit la nuit, a abandonné dehors dans le caniveau en prétendant qu'il serait « libre ».",
                "evolution": "Mentionné à la fin par Véronique (« omnivore comme nous ») et Michel (« cette bête festoie à l'heure qu'il est »), il incarne l'instinct de survie qui survit au naufrage de la civilisation.",
                "quote": "Si ça se trouve, cette bête festoie à l'heure qu'il est.",
            },
        ],
        "symbols_and_themes": [
            {
                "category": "TITRE & THÈSE",
                "title": "Le « Dieu du carnage »",
                "meaning": "Expression prononcée par Alain : il désigne la pulsion de violence, la loi du plus fort qui gouverne l'humanité « depuis la nuit des temps ». Au fil de la pièce, chacun des quatre adultes devient à son tour un « dieu du carnage ».",
                "exam_use": "Idéal pour expliquer l'ambiguïté du titre : on croit d'abord qu'il vise Ferdinand, puis il vise toute l'espèce humaine sous son vernis civilisé.",
            },
            {
                "category": "SYMBOLE MAJEUR",
                "title": "Le hamster Grignote",
                "meaning": "Animal « ni sauvage ni domestique » et « omnivore comme nous ». C'est une métaphore directe de l'homme moderne : domestiqué en apparence, mais toujours habité par une part sauvage indomptable.",
                "exam_use": "Explique la dernière réplique de Michel : si la bête « festoie », c'est que l'instinct primaire triomphe sur la civilité détruite.",
            },
            {
                "category": "CULTURE vs PULSION",
                "title": "Les livres d'art (Kokoschka) & le vomi",
                "meaning": "Les beaux livres sur la table basse incarnent la haute culture, le bon goût bourgeois et la pacification par l'art. Le vomi d'Annette qui les recouvre symbolise l'échec brutal de la culture face aux nerfs et aux pulsions organiques.",
                "exam_use": "Cite l'analyse de Jana Hesselfeld : le vomissement matérialise l'impuissance de la civilisation face aux affects incontrôlables.",
            },
            {
                "category": "ALIÉNATION MODERNE",
                "title": "Le téléphone portable d'Alain",
                "meaning": "Alain y met « toute sa vie », au détriment de sa femme et de son fils. Ses sonneries hachent la conversation et empêchent toute vraie communication. Quand Annette le noie dans le vase, Alain perd toute identité.",
                "exam_use": "Illustre l'incommunicabilité moderne et la dépendance aux objets qui remplacent les vrais liens humains.",
            },
            {
                "category": "CIVILITÉ DÉTRUITE",
                "title": "Les tulipes (et le sac à main)",
                "meaning": "Complimentées au début pour combler les silences, les tulipes symbolisent la courtoisie et l'harmonie du foyer. Lorsqu'Annette les décapite furieusement, les derniers restes de politesse volent en éclats.",
                "exam_use": "S'attaquer aux objets de l'autre (livres, sac, portable, tulipes) devient une façon détournée de le blesser physiquement.",
            },
            {
                "category": "RÔLE DRAMATIQUE",
                "title": "Clafoutis, café, sèche-cheveux, Kouros & rhum",
                "meaning": "Le clafoutis, le café et le sèche-cheveux jouent un rôle temporisateur (calmer les esprits). À l'inverse, le parfum Kouros pulvérisé névrotiquement par Véronique sert d'arme d'effacement, et le rhum désinhibe les instincts primaires.",
                "exam_use": "Montre comment Yasmina Reza transforme des objets banals du quotidien en véritables ressorts dramatiques.",
            },
            {
                "category": "PHILOSOPHIE",
                "title": "Droit, morale et violence (Freud)",
                "meaning": "La pièce débute par un constat quasi juridique. Comme Freud le montre, le droit n'élimine pas la violence : il la prolonge sous une forme policée. Véronique croit au progrès moral ; Alain n'y voit qu'une illusion hypocrite.",
                "exam_use": "Parfait pour une partie philosophique sur « Nature vs Culture » ou « La justice peut-elle supprimer la violence ? ».",
            },
            {
                "category": "REGISTRES",
                "title": "Comique, burlesque, satire et pathétique",
                "meaning": "On rit du décalage entre les grands discours humanistes et les comportements puérils (comique de situation, de mots et de caractère), mais les personnages inspirent aussi la pitié : derrière la violence se cachent la solitude et le mal-être conjugal.",
                "exam_use": "Rappelle le mélange des registres propre au théâtre contemporain : une « comédie tragique » ou « comédie grinçante ».",
            },
        ],
        "quotes": [
            {
                "speaker": "ALAIN",
                "theme": "Le titre & la nature humaine",
                "quote": "Je crois au dieu du carnage. C'est le seul qui gouverne, sans partage, depuis la nuit des temps.",
                "analysis": "Formule clé qui donne son titre à la pièce : pour Alain, la violence primordiale règne éternellement derrière nos discours civilisés.",
            },
            {
                "speaker": "VÉRONIQUE",
                "theme": "L'illusion de la civilité",
                "quote": "Par chance il existe encore un art de vivre ensemble, non ?",
                "analysis": "Prononcée dès le début (p. 10), cette phrase devient profondément ironique à mesure que la rencontre tourne au pugilat.",
            },
            {
                "speaker": "MICHEL",
                "theme": "Hypocrisie bourgeoise",
                "quote": "Ma femme m'a déguisé en type de gauche.",
                "analysis": "Révèle le masque social que Michel portait pour plaire à Véronique et l'explosion de sa colère refoulée.",
            },
            {
                "speaker": "MICHEL",
                "theme": "Désinhibition par l'alcool",
                "quote": "Un petit coup de gnôle et hop le vrai visage apparaît.",
                "analysis": "Résume la fonction dramatique du rhum : faire tomber les convenances pour dévoiler la brutalité cachée.",
            },
            {
                "speaker": "MICHEL",
                "theme": "Crise du couple",
                "quote": "Le couple, la plus terrible épreuve que Dieu puisse nous infliger.",
                "analysis": "Montre que le conflit entre familles n'est qu'un révélateur des tensions profondes qui rongent déjà chaque mariage.",
            },
            {
                "speaker": "ALAIN",
                "theme": "Droit et violence",
                "quote": "Il faut un certain apprentissage pour substituer le droit à la violence.",
                "analysis": "Écho direct à la pensée de Freud : la civilisation est un dressage fragile et jamais totalement acquis.",
            },
            {
                "speaker": "MICHEL",
                "theme": "Contradiction de Véronique",
                "quote": "Battre son mari doit faire partie des codes.",
                "analysis": "Ironie mordante quand Véronique, qui défendait les « valeurs occidentales », se met à frapper son propre époux.",
            },
            {
                "speaker": "ANNETTE",
                "theme": "Solitude conjugale & portable",
                "quote": "Ce qui se passe à distance est toujours plus important.",
                "analysis": "Dénonce l'aliénation professionnelle d'Alain et la rupture de communication au sein du foyer moderne.",
            },
            {
                "speaker": "VÉRONIQUE",
                "theme": "Symbole du hamster",
                "quote": "Elle est omnivore comme nous.",
                "analysis": "Établit explicitement le parallèle entre le hamster Grignote (à la fois domestique et sauvage) et la condition humaine.",
            },
            {
                "speaker": "YASMINA REZA (Entretien)",
                "theme": "Définition de la pièce",
                "quote": "C'est un théâtre de dérapage. La morale s'arrête là où les nerfs commencent.",
                "analysis": "Citation critique en or pour ton introduction ou ta conclusion : résume toute la mécanique dramatique de l'œuvre.",
            },
        ],
        "essay_plans": [
            {
                "subject": "En quoi « Le Dieu du carnage » montre-t-il que la civilisation n'est qu'un vernis fragile ?",
                "problematique": "Comment Yasmina Reza met-elle en scène l'effondrement progressif des codes sociaux pour révéler la violence inhérente à la nature humaine ?",
                "parts": [
                    {
                        "title": "I. Un vernis de politesse et de culture solidement affiché au départ",
                        "details": "Décor bourgeois (livres d'art, tulipes), vocabulaire juridique et conciliant (« art de vivre ensemble »), volonté affichée de régler un conflit d'enfants « en adultes civilisés ».",
                    },
                    {
                        "title": "II. Un dérapage progressif qui fait tomber tous les masques",
                        "details": "Les tensions latentes (appels d'Alain, moralisme de Véronique), le basculement brutal du vomi sur le Kokoschka, puis le rhum qui libère injures, violences physiques et régression infantile.",
                    },
                    {
                        "title": "III. Une réflexion universelle sur la condition humaine",
                        "details": "Opposition civilisation/sauvagerie (Freud, le « dieu du carnage »), métaphore du hamster Grignote (« ni sauvage ni domestique »), et pessimisme lucide : les adultes ne valent pas mieux que leurs enfants.",
                    },
                ],
            },
            {
                "subject": "« Le Dieu du carnage » est-il seulement une comédie destinée à faire rire ?",
                "problematique": "Comment Yasmina Reza mêle-t-elle le rire burlesque et la férocité pathétique pour dresser un portrait sans concession de notre société ?",
                "parts": [
                    {
                        "title": "I. Une comédie efficace aux ressorts variés",
                        "details": "Comique de situation (le vomi, le portable dans le vase, le sèche-cheveux), comique de mots (décalage entre langue soutenue et vulgarité soudaine), comique de caractère (hypocrisie, névroses).",
                    },
                    {
                        "title": "II. Une satire grinçante de la bourgeoisie contemporaine",
                        "details": "Critique de la bien-pensance hypocrite (Véronique), du cynisme capitaliste (Alain et son médicament toxique), de la lâcheté (Michel) et de la communication artificielle.",
                    },
                    {
                        "title": "III. Une dimension tragique et pathétique sous le rire",
                        "details": "Huis clos étouffant inspiré de la tragédie classique (trois unités), solitude profonde de chaque personnage (« C'est le pire jour de ma vie aussi ») et fin silencieuse sans rédemption.",
                    },
                ],
            },
            {
                "subject": "Quel rôle jouent les objets du quotidien dans « Le Dieu du carnage » ?",
                "problematique": "Comment des objets en apparence banals deviennent-ils les véritables moteurs symboliques et dramatiques du conflit ?",
                "parts": [
                    {
                        "title": "I. Les objets comme instruments de convivialité et d'apaisement",
                        "details": "Le clafoutis, le café, les tulipes et le sèche-cheveux de Michel servent d'abord à maintenir l'harmonie et à calmer les tensions.",
                    },
                    {
                        "title": "II. Les objets comme armes de revanche et catalyseurs de violence",
                        "details": "Le rhum désinhibe, le parfum Kouros devient arme d'effacement, le sac vidé, le portable noyé et les tulipes décapitées permettent de blesser l'autre indirectement.",
                    },
                    {
                        "title": "III. Les objets comme révélateurs psychologiques et symboliques",
                        "details": "Le catalogue de Kokoschka souillé (échec de la culture), le portable (aliénation d'Alain qui s'effondre sans lui) et la cage vide du hamster Grignote.",
                    },
                ],
            },
        ],
        "quiz": [
            {
                "question": "Quel incident précis déclenche la rencontre entre les deux couples au début de la pièce ?",
                "options": [
                    "Bruno a cassé le téléphone portable de Ferdinand à l'école",
                    "Ferdinand Reille a frappé Bruno Houllié avec un bâton et lui a cassé deux incisives",
                    "Ferdinand a volé le hamster de la sœur de Bruno au parc Montsouris",
                    "Les deux enfants se sont battus dans le salon des Houllié",
                ],
                "answer": 1,
                "explanation": "Au square de l'Aspirant-Dunant, Ferdinand Reille (11 ans) a frappé Bruno Houllié au visage avec un bâton, cassant deux incisives dont une avec atteinte du nerf.",
            },
            {
                "question": "Quelle est la particularité de la structure théâtrale du « Dieu du carnage » ?",
                "options": [
                    "Elle est divisée en 5 actes classiques en alexandrins",
                    "Elle se déroule dans 4 lieux différents sur une semaine",
                    "C'est un huis clos continu sans actes ni scènes, respectant les trois unités",
                    "Elle alterne entre des scènes d'adultes et des scènes jouées par les enfants",
                ],
                "answer": 2,
                "explanation": "La pièce se joue d'un seul tenant sans découpage en actes ni scènes, dans un seul lieu (le salon des Houllié) et en temps réel, créant une tension croissante étouffante.",
            },
            {
                "question": "Quel mot de la déclaration rédigée par Véronique provoque le tout premier accrochage avec Alain ?",
                "options": [
                    "Le mot « sauvage »",
                    "Le mot « armé » (d'un bâton), remplacé par « muni »",
                    "Le mot « délit »",
                    "Le mot « agression »",
                ],
                "answer": 1,
                "explanation": "Dès la page 9, Alain tique sur « armé d'un bâton », qu'il trouve trop accusateur : Véronique corrige en « muni d'un bâton ». Le langage révèle déjà un rapport de force.",
            },
            {
                "question": "Quel événement brutal fait définitivement tomber les masques de politesse au milieu de la pièce ?",
                "options": [
                    "Michel renverse son verre de rhum sur Alain",
                    "Annette vomit soudainement sur les livres d'art posés sur la table basse",
                    "La police arrive chez les Houllié",
                    "Ferdinand téléphone pour refuser de s'excuser",
                ],
                "answer": 1,
                "explanation": "Angoissée par l'hypocrisie ambiante, Annette vomit sur les livres d'art de Véronique (dont le catalogue de Kokoschka). Ce moment marque le naufrage symbolique de la culture face aux pulsions.",
            },
            {
                "question": "Pourquoi le hamster Grignote provoque-t-il une violente dispute entre Véronique et Michel ?",
                "options": [
                    "Michel l'a offert à Ferdinand sans demander à sa femme",
                    "Michel, agacé par son bruit la nuit, l'a abandonné dehors dans le caniveau",
                    "Véronique a oublié de le nourrir pendant une semaine",
                    "Alain s'est assis sur sa cage par accident",
                ],
                "answer": 1,
                "explanation": "Michel avoue avoir mis Grignote à la rue en prétendant qu'il préférerait la liberté. Véronique l'accuse de cruauté, ce qui déclenche la rébellion de Michel contre la morale de sa femme.",
            },
            {
                "question": "Dans l'analyse littéraire, que symbolise le hamster Grignote (« ni sauvage ni domestique », « omnivore comme nous ») ?",
                "options": [
                    "La richesse matérielle de la famille Houllié",
                    "La condition humaine : civilisée en surface, mais toujours habitée par la sauvagerie",
                    "La faiblesse d'Alain face à ses clients",
                    "L'innocence absolue de l'enfance",
                ],
                "answer": 1,
                "explanation": "Comme le hamster qui n'est ni vraiment domestique ni totalement sauvage, l'être humain conserve sous son vernis social des instincts primaires qui finissent par ressurgir.",
            },
            {
                "question": "Quel objet Annette détruit-elle pour se venger de l'indifférence permanente de son mari Alain ?",
                "options": [
                    "Son dossier juridique papier",
                    "Son téléphone portable, qu'elle plonge dans le vase d'eau des tulipes",
                    "Ses lunettes de soleil",
                    "Sa montre de luxe",
                ],
                "answer": 1,
                "explanation": "Alain répète qu'il a « toute sa vie » dans son portable et passe la pièce au téléphone. En le noyant dans le vase, Annette brise son armure et le réduit au silence.",
            },
            {
                "question": "Qui prononce la théorie du « dieu du carnage » qui donne son titre à la pièce ?",
                "options": [
                    "Véronique Houllié",
                    "Michel Houllié",
                    "Alain Reille",
                    "Annette Reille",
                ],
                "answer": 2,
                "explanation": "C'est Alain, avocat cynique, qui affirme croire au « dieu du carnage », « le seul qui gouverne, sans partage, depuis la nuit des temps » — une vision sombre de l'humanité.",
            },
            {
                "question": "Quel rôle dramatique joue le rhum servi par Michel dans la seconde moitié de la pièce ?",
                "options": [
                    "Il réconcilie immédiatement les deux couples",
                    "Il agit comme un désinhibiteur qui délie les langues et libère la violence",
                    "Il endort les personnages avant le dénouement",
                    "Il n'est jamais bu car Véronique l'interdit",
                ],
                "answer": 1,
                "explanation": "Contrairement au café et au clafoutis (temporisateurs), le rhum libère les pulsions primaires : « un petit coup de gnôle et hop le vrai visage apparaît ».",
            },
            {
                "question": "Comment Yasmina Reza résume-t-elle son propre théâtre dans un entretien cité dans l'analyse ?",
                "options": [
                    "« Un théâtre purement tragique sans aucun humour »",
                    "« C'est un théâtre de dérapage. La morale s'arrête là où les nerfs commencent. »",
                    "« Un théâtre réaliste qui défend les valeurs familiales »",
                    "« Un théâtre absurde dépourvu de conflits »",
                ],
                "answer": 1,
                "explanation": "Cette phrase de Yasmina Reza est parfaite à citer dans une dissertation : elle explique exactement comment les nerfs pulvérisent la bienséance bourgeoise.",
            },
        ],
    }

def build_reference_corpus():
    corpus = []
    resume = json.load(open(os.path.join(EXTRACTED_DIR, "resume.json"), encoding="utf-8"))
    for i, txt in enumerate(resume["pages"]):
        corpus.append({"source": f"Résumé (p.{i+1})", "text": txt})

    analyse = json.load(open(os.path.join(EXTRACTED_DIR, "analyse_split.json"), encoding="utf-8"))
    for i, p in enumerate(analyse["pages"]):
        if p["text"].strip():
            corpus.append({"source": f"Analyse lePetitLittéraire (p.{i+1})", "text": p["text"]})

    interp = json.load(open(os.path.join(EXTRACTED_DIR, "interpretation_split.json"), encoding="utf-8"))
    for i, p in enumerate(interp["pages"]):
        if p["text"].strip():
            corpus.append({"source": f"Interprétation Hesselfeld (p.{i+1})", "text": p["text"]})

    return corpus

if __name__ == "__main__":
    segments = build_play_segments()
    chapters = build_chapters(segments)
    study = build_study_guide(segments, chapters)
    corpus = build_reference_corpus()

    # The play is under copyright: its text is only used here to build the study
    # guide and must never be written to the published book file.
    for phase in study["phases"]:
        phase.pop("jump_index", None)

    book = {
        "id": "le-dieu-du-carnage",
        "title": "Le Dieu du carnage",
        "author": "Yasmina Reza",
        "pdf_file": None,
        "has_pdf": False,
        "is_spread_pdf": False,
        "text_included": False,
        "num_pages": max((s["page"] for s in segments), default=78) - 7,
        "num_segments": 0,
        "chapters": [],
        "segments": [],
        "study": study,
        "reference_corpus": corpus,
        "chat_suggestions": [
            "Résume-moi toute la pièce en 30 secondes",
            "Explique le titre « Le Dieu du carnage »",
            "Quel est le symbole du hamster Grignote ?",
            "Compare Véronique et Annette",
            "Quel est le rôle des objets (vomi, portable, tulipes) ?",
            "Donne-moi 4 citations pour l'examen",
            "Propose un plan de dissertation",
        ],
    }

    out_path = os.path.join(OUT_DIR, "le-dieu-du-carnage.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(book, f, ensure_ascii=False, indent=2)

    print(f"Built {out_path} without the play text. Source: {len(segments)} segments across pages {segments[0]['page']}..{segments[-1]['page']}")
    print("Chapters:", [(c["title"], c["page"], c["start_index"]) for c in chapters])
    print("Sample first 5 segments:")
    for s in segments[:5]:
        print(f"  [{s['id']}] p.{s['page']} {s['speaker'] or 'STAGE'}: {s['text'][:110]}")
