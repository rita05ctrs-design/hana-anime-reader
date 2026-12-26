"""Run with: python -m pytest test_hana.py   (needs pytest and httpx; no network, the AI is a local stand-in)"""
import io
import json
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

import hana_ai
import hana_books
import server

TEXT = "\n\n".join(
    f"Chapitre {n}\n\nLe jardinier Marcel arrose chaque matin les tomates du village numéro {n}. "
    "La photosynthèse transforme la lumière du soleil en énergie pour la plante verte. "
    "Pourtant, dit Marcel avec tristesse, la sécheresse menace toutes les récoltes de la vallée !"
    for n in range(1, 6)
)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "USERS_DIR", tmp_path)
    monkeypatch.setattr(server, "_BOOK_CACHE", {})
    monkeypatch.setattr(server, "_VISITS", {})
    monkeypatch.setattr(server, "STUDY_JOBS", {})

    async def silent():
        pass

    monkeypatch.setattr(server, "_prewarm_core_audio", silent)  # it voices lines over the network
    for p in hana_ai.PROVIDERS:
        monkeypatch.delenv(p.key_var, raising=False)
    with TestClient(server.app, headers={"X-Client-Id": "visiteur-test-1"}) as c:
        yield c


def send(client, name, raw):
    return client.post("/api/books/upload", files={"file": (name, raw)})


def epub() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="b.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("b.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0"><metadata/><manifest><item id="a" href="a.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="a"/></spine></package>')
        body = "".join(f"<p>{p}</p>" for p in TEXT.split("\n\n"))
        z.writestr("a.xhtml", f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{body}</body></html>')
    return out.getvalue()


@pytest.mark.parametrize("name,raw", [("Mon jardin.txt", TEXT.encode()), ("Mon jardin.epub", epub())])
def test_import_gives_honest_notes(client, name, raw):
    sent = send(client, name, raw)
    assert sent.status_code == 200, sent.text
    book = client.get(f"/api/books/{sent.json()['id']}").json()
    everything = " ".join(s["text"] for s in book["segments"])
    assert "photosynthèse" in everything and book["chapters"][0]["title"].startswith("Chapitre 1")
    study = book["study"]
    assert study["source"] == "extraits" and study["quiz"]
    for step in study["audio_summary_script"][1:]:
        assert step["text"] in everything
    for q in study["quiz"]:
        assert len(set(q["options"])) == 4
        assert q["options"][q["answer"]] in q["explanation"].lower()
    assert client.get(f"/api/pdf/{book['id']}/page/0").status_code == 200


def test_import_refuses_other_files(client):
    assert send(client, "photo.png", b"\x89PNG....").status_code == 400
    assert send(client, "faux.pdf", b"bonjour").status_code == 400
    assert send(client, "vide.txt", b"  \n ").status_code == 400


def test_a_private_book_stays_private_and_survives_a_restart(client):
    book_id = send(client, "Mon jardin.txt", TEXT.encode()).json()["id"]
    saved = client.get(f"/api/books/{book_id}?include_corpus=1").json()
    assert client.get(f"/api/books/{book_id}", headers={"X-Client-Id": "un-autre-visiteur"}).status_code == 404
    client.delete(f"/api/books/{book_id}")
    assert client.get(f"/api/books/{book_id}").status_code == 404
    back = client.post("/api/books/restore", data={"book_json": json.dumps(saved)}, files={"pdf_file": ("Mon jardin.txt", TEXT.encode())})
    assert back.status_code == 200
    assert client.get(f"/api/books/{book_id}").json()["has_pdf"]


def test_running_headers_and_page_numbers_are_not_read():
    pages = [(n, ["Cours de biologie", f"Le contenu réel de la page, version {'abcdef'[n]}.", f"{n + 1}"]) for n in range(6)]
    kept = [b for _, blocks in hana_books.drop_running_lines(pages) for b in blocks]
    assert len(kept) == 6 and all(b.startswith("Le contenu") for b in kept)


def test_offline_answers_use_the_written_notes(client):
    def answer(message):
        return client.post("/api/chat", json={"book_id": "fables-de-la-fontaine", "message": message, "history": []}).json()["reply"]
    assert answer("Quel est le trésor du laboureur ?").startswith("Le travail.")
    assert "déracine" in answer("Pourquoi le chêne tombe-t-il ?")
    assert "ironique" in answer("Que veut dire la morale du loup et de l’agneau ?")
    assert "trouvé" in answer("Combien coûte un avion supersonique ?")


def test_passages_never_lose_text():
    text = "Une phrase courte. " + "mot " * 400 + "fin. Dernière phrase !"
    parts = hana_books.split_passages(text)
    assert max(map(len, parts)) <= hana_books.MAX_PASSAGE
    assert " ".join(parts).split() == text.split()


# ===== With an AI =====
class FakeAI(BaseHTTPRequestHandler):
    calls: list = []
    busy_once = False
    broken = False

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeAI.calls.append(body)
        if FakeAI.broken or FakeAI.busy_once:
            FakeAI.busy_once = False
            self.send_response(500 if FakeAI.broken else 429)
            self.send_header("Retry-After", "9999" if FakeAI.broken else "1")
            self.end_headers()
            return
        system = body["messages"][0]["content"]
        if '"pitch"' in system:
            answer = json.dumps({
                "pitch": "Un jardinier face à la sécheresse.", "bullets": ["Marcel arrose.", "La plante grandit."],
                "exam_tip": "Retiens la photosynthèse.", "audio": [{"title": "Début", "text": "1. Marcel arrose ses tomates. 2. En 1793. La plante grandit."}],
                "phases": [{"title": "Le jardin", "from_page": 1, "to_page": 99, "summary": "Il arrose."}, {"title": "sans résumé"}],
                "characters": [{"name": "Marcel", "summary": "Le jardinier.", "quote": "Phrase inventée par l'IA."}],
            })
        elif '"quiz"' in system:
            answer = json.dumps({
                "themes": [{"title": "Eau", "meaning": "Elle manque."}],
                "quotes": [
                    {"quote": "la sécheresse menace toutes les récoltes", "analysis": "Le danger."},
                    {"quote": "Citation totalement inventée ici", "analysis": "Faux."},
                ],
                "quiz": [
                    {"question": "Qui arrose ?", "options": ["Marcel", "Julie", "Paul", "Léa"], "answer": 0, "explanation": "C'est lui."},
                    {"question": "Cassée", "options": ["a", "b", "c", "d"], "answer": 9},
                ],
            })
        else:
            answer = "[surprised] Oh, **Marcel** est jardinier !"
        raw = json.dumps({"choices": [{"message": {"content": answer}}]}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.fixture
def ai(client, monkeypatch):
    fake = HTTPServer(("127.0.0.1", 0), FakeAI)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    FakeAI.calls, FakeAI.busy_once, FakeAI.broken = [], False, False
    monkeypatch.setenv("GROQ_API_KEY", "cle-de-test")
    monkeypatch.setenv("HANA_LLM_URL", f"http://127.0.0.1:{fake.server_port}/v1/chat/completions")
    yield FakeAI
    fake.shutdown()


def test_ai_notes_are_checked_against_the_text(client, ai):
    ai.busy_once = True
    book_id = send(client, "Mon jardin.txt", TEXT.encode()).json()["id"]
    state = client.post(f"/api/books/{book_id}/study").json()
    for _ in range(200):
        if state["status"] != "running":
            break
        time.sleep(0.05)
        state = client.get(f"/api/books/{book_id}/study").json()
    assert state["status"] == "done", state
    study = client.get(f"/api/books/{book_id}").json()["study"]
    assert study["complete"] and study["coverage"] == 100 and study["overview"]["pitch"].startswith("Un jardinier")
    assert [q["quote"] for q in study["quotes"]] == ["la sécheresse menace toutes les récoltes"]
    assert study["characters"][0]["quote"] == ""
    assert [a["text"] for a in study["audio_summary_script"]] == ["Marcel arrose ses tomates.", "En 1793. La plante grandit."]
    assert len(study["phases"]) == 1
    assert [q["options"][q["answer"]] for q in study["quiz"]] == ["Marcel"]


def test_chat_uses_the_document_then_falls_back(client, ai):
    book_id = send(client, "Mon jardin.txt", TEXT.encode()).json()["id"]
    question = {"book_id": book_id, "message": "Que fait la photosynthèse ?", "history": [{"role": "user", "text": "Salut"}]}
    answer = client.post("/api/chat", json=question).json()
    assert answer == {"reply": "Oh, **Marcel** est jardinier !", "spoken_reply": "Oh, Marcel est jardinier !", "emotion": "surprised"}
    assert "transforme la lumière du soleil" in ai.calls[-1]["messages"][0]["content"]
    ai.broken = True
    assert "photosynthèse" in client.post("/api/chat", json=question).json()["reply"]


def test_long_books_are_sampled_from_start_to_end():
    segments = [{"id": i, "page": i + 1, "text": f"phrase {i} " + "x" * 90} for i in range(100)]
    parts, share = hana_ai.split_source(segments, 500, max_parts=4)
    assert len(parts) == 4 and "phrase 0 " in parts[0] and "phrase 99 " in parts[-1] and 0 < share < 1
    assert hana_ai.split_source(segments, 50_000)[1] == 1.0
