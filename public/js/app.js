import { AnimeVRMStage } from './vrm-stage.js?v=10';
import { NeuralTTSPlayer, VOICE_PRESETS, AmbientStudyAudio, MUSIC_TRACKS } from './tts-player.js?v=14';

const FABLES_ID = 'fables-de-la-fontaine';
const SPEED_STEPS = [0.75, 0.9, 1.0, 1.15, 1.3, 1.5];

const POKE_SCOLD_LINES = [
  { bubble: 'Hé ! Arrête et concentre-toi ! 💢', voice: 'Eh ! Arrête et concentre-toi !' },
  { bubble: 'J’ai dit arrête ! Concentre-toi sur ton examen ! 💢', voice: 'Oh ! J’ai dit arrête ! Concentre-toi sur ton examen !' },
  { bubble: 'Arrête de me toucher et révise un peu ! 😳💢', voice: 'Mais tu le fais exprès ? Arrête de me toucher et révise un peu !' },
  { bubble: 'Hmph ! Concentre-toi, sinon je t’interroge ! 💢✨', voice: 'Hmph ! Concentre-toi un peu, sinon je t’interroge tout de suite !' },
];

const REDUCED_MOTION = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

const DEFAULT_FX = {
  petals: !REDUCED_MOTION,
  sparkles: !REDUCED_MOTION,
  snow: false,
  sunbeams: true,
  aura: true,
  signature: true,
};

const DEFAULT_SIG = {
  text: '✦ Rita',
  style: 'script', // 'script' | 'hanko' | 'minimal'
};

function loadJsonPref(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? { ...fallback, ...JSON.parse(raw) } : { ...fallback };
  } catch {
    return { ...fallback };
  }
}

// ===== Per-Device Private Identity & Persistent Browser Vault (IndexedDB) =====
function getOrCreateClientId() {
  const KEY = 'hana_private_client_id_v1';
  try {
    let cid = localStorage.getItem(KEY);
    if (cid && /^[a-zA-Z0-9_-]{8,64}$/.test(cid)) return cid;
    const bytes = new Uint8Array(12);
    if (window.crypto?.getRandomValues) {
      window.crypto.getRandomValues(bytes);
    } else {
      for (let i = 0; i < bytes.length; i++) bytes[i] = Math.floor(Math.random() * 256);
    }
    cid = 'u_' + Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
    localStorage.setItem(KEY, cid);
    return cid;
  } catch {
    return 'u_session_' + Math.random().toString(36).slice(2, 12);
  }
}

const CLIENT_ID = getOrCreateClientId();

function apiHeaders(extra = {}) {
  return { 'X-Client-Id': CLIENT_ID, ...extra };
}

const PrivateBookVault = (() => {
  const DB_NAME = 'hana_private_books_v1';
  const STORE = 'books';
  let dbPromise = null;

  function openDB() {
    if (typeof indexedDB === 'undefined') return Promise.resolve(null);
    if (!dbPromise) {
      dbPromise = new Promise((resolve) => {
        try {
          const req = indexedDB.open(DB_NAME, 1);
          req.onupgradeneeded = () => {
            const db = req.result;
            if (!db.objectStoreNames.contains(STORE)) {
              db.createObjectStore(STORE, { keyPath: 'id' });
            }
          };
          req.onsuccess = () => resolve(req.result);
          req.onerror = () => resolve(null);
        } catch {
          resolve(null);
        }
      });
    }
    return dbPromise;
  }

  async function runTx(mode, fn) {
    const db = await openDB();
    if (!db) return null;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(STORE, mode);
        const store = tx.objectStore(STORE);
        const req = fn(store);
        // Wait for the commit: a full disk only fails the transaction, not the request
        tx.oncomplete = () => resolve(req.result ?? (mode === 'readwrite' ? true : null));
        tx.onerror = () => resolve(null);
        tx.onabort = () => resolve(null);
      } catch {
        resolve(null);
      }
    });
  }

  return {
    put: (record) => runTx('readwrite', (s) => s.put(record)),
    get: (id) => runTx('readonly', (s) => s.get(id)),
    getAll: async () => (await runTx('readonly', (s) => s.getAll())) || [],
    remove: (id) => runTx('readwrite', (s) => s.delete(id)),
  };
})();

async function restorePrivateBookToServer(record) {
  if (!record?.bookData) return false;
  try {
    const fd = new FormData();
    fd.append('book_json', JSON.stringify(record.bookData));
    if (record.pdfBlob) {
      fd.append('pdf_file', record.pdfBlob, record.fileName || `${record.id}.pdf`);
    }
    const res = await fetch('/api/books/restore', {
      method: 'POST',
      headers: apiHeaders(),
      body: fd,
    });
    return res.ok;
  } catch {
    return false;
  }
}

function getSavedBookPos(bookId) {
  try {
    const v = parseInt(localStorage.getItem(`hana_book_pos_${bookId}`) || '0', 10);
    return Number.isFinite(v) && v >= 0 ? v : 0;
  } catch {
    return 0;
  }
}

function saveBookPos(bookId, idx) {
  if (!bookId) return;
  try {
    localStorage.setItem(`hana_book_pos_${bookId}`, String(Math.max(0, idx)));
  } catch {}
}

function loadBookMastery(bookId) {
  if (!bookId) return { masteredCards: [], bestQuizPct: null };
  try {
    const raw = localStorage.getItem(`hana_mastery_${bookId}`);
    if (!raw) return { masteredCards: [], bestQuizPct: null };
    const parsed = JSON.parse(raw);
    return {
      masteredCards: Array.isArray(parsed.masteredCards) ? parsed.masteredCards : [],
      bestQuizPct: typeof parsed.bestQuizPct === 'number' ? parsed.bestQuizPct : null,
    };
  } catch {
    return { masteredCards: [], bestQuizPct: null };
  }
}

function saveBookMastery(bookId, data) {
  if (!bookId) return;
  try {
    localStorage.setItem(`hana_mastery_${bookId}`, JSON.stringify(data));
  } catch {}
}

function createFreshQuizState(retryPool = null) {
  return {
    index: 0,
    score: 0,
    streak: 0,
    maxStreak: 0,
    wrongIndices: [],
    retryPool,
    answered: false,
  };
}

const state = {
  books: [],
  book: null,
  currentIndex: 0,
  isReadingBook: false,
  autoScroll: true,
  viewMode: 'text', // 'text' | 'split' | 'pdf'
  subtitlesVisible: true,
  subSize: 'md', // 'sm' | 'md' | 'lg'
  studySection: 'overview',
  symbolFilter: 'all',
  flashcardIndex: 0,
  flashcardFlipped: false,
  quizState: createFreshQuizState(),
  summaryQueue: [],
  isPlayingSummary: false,
  charName: 'Hana',
  lastPdfKey: '',
  currentPdfPageIdx: 0,
  sceneTheme: localStorage.getItem('hana_scene_mode_v2') || 'auto', // 'auto' | 'day' | 'sunset' | 'night'
  uiTheme: localStorage.getItem('hana_ui_theme_v1') || 'dark', // 'dark' (Luxe Sombre) | 'light' (Clair Éditorial)
  clockPreviewHour: null, // null = real local system time, number (0..23.5) = live preview
  cinemaMode: false,
  fx: loadJsonPref('hana_fx_v1', DEFAULT_FX),
  signature: loadJsonPref('hana_sig_v1', DEFAULT_SIG),
  fxOpen: false,
  musicOpen: false,
  mobileStageSize: 'default', // 'default' | 'big' | 'mini'
  lanUrl: '',
  chatHistory: [],
  pokeCount: 0,
  lastPokeAt: 0,
  resumeBookAfterPoke: null,
};

// Cached karaoke DOM spans for zero-lag 60 FPS highlighting
let _subSpans = [];
let _lastSubWordIdx = -1;
let _bookSpans = [];
let _bookSpansSegIdx = -1;
let _lastBookSpan = null;

const ambientAudio = new AmbientStudyAudio();

// ===== DOM Helpers =====
const $ = (id) => document.getElementById(id);

function showToast(msg, duration = 2600) {
  const el = $('toast');
  if (!el) return;
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.remove('show'), duration);
}

function escapeHtml(str) {
  return String(str || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function detectEmotion(text, speaker = '') {
  const t = (text || '').toLowerCase();
  if (/💢|arrête|concentre-toi|hmph|exprès|merde|conne|abruti|chier|salope|furieu|colère|sauvage|violent|carnage|tais-toi|ta gueule|frappe|décapite|jette/.test(t)) return { emo: 'angry', val: 0.72 };
  if (/vomi|dégueul|mon dieu|incroyable|quoi\s*\?|hein\s*\?|ah bon|comment\s*\?/.test(t)) return { emo: 'surprised', val: 0.65 };
  if (/pleure|triste|pauvre|hamster|mort|souffre|désolé|solitude|malheur|horrible/.test(t)) return { emo: 'sad', val: 0.58 };
  if (/ha,\s*ha|rire|souri|bravo|super|génial|merci|chouette|contente|excellent|félicitations|coucou|bonjour/.test(t)) return { emo: 'happy', val: 0.68 };
  if (speaker && /ALAIN/.test(speaker.toUpperCase())) return { emo: 'relaxed', val: 0.3 };
  return { emo: 'relaxed', val: 0.35 };
}

function speakerClass(speaker) {
  const s = (speaker || '').toUpperCase();
  if (s.includes('VÉRONIQUE') || s.includes('VERONIQUE')) return 'speaker-veronique';
  if (s.includes('MICHEL')) return 'speaker-michel';
  if (s.includes('ANNETTE')) return 'speaker-annette';
  if (s.includes('ALAIN')) return 'speaker-alain';
  return 'speaker-narrateur';
}

function setStatus(label, mode = 'idle') {
  $('status-text').textContent = label;
  const dot = $('status-dot');
  dot.classList.remove('speaking', 'listening');
  if (mode === 'speaking') dot.classList.add('speaking');
  if (mode === 'listening') dot.classList.add('listening');

  const mobDot = $('mob-pill-dot');
  if (mobDot) {
    mobDot.classList.remove('speaking', 'listening');
    if (mode === 'speaking') mobDot.classList.add('speaking');
    if (mode === 'listening') mobDot.classList.add('listening');
  }
}

// ===== 3D Anime Stage =====
// The book, voice and study tools must keep working on devices without WebGL
function createStage(canvas, opts) {
  try {
    return new AnimeVRMStage(canvas, opts);
  } catch (err) {
    console.warn('3D indisponible :', err);
    $('vrm-loader').classList.add('hidden');
    document.body.classList.add('no-3d');
    showToast('La 3D n’est pas disponible ici, mais la lecture et les révisions fonctionnent.', 5000);
    return new Proxy({}, { get: () => () => {} });
  }
}

const stage = createStage($('vrm-canvas'), {
  onLoadStart: () => {
    $('vrm-loader').classList.remove('hidden');
    $('vrm-loader-text').textContent = `Chargement de ${state.charName} en 3D…`;
  },
  onLoadProgress: (pct) => {
    $('vrm-loader-text').textContent = `Chargement de ${state.charName}… ${pct}%`;
  },
  onLoadDone: () => {
    $('vrm-loader').classList.add('hidden');
    if (!tts.playing) {
      $('subtitle-speaker').textContent = `${state.charName.toUpperCase()} · PRÊTE`;
    }
  },
  onLoadError: (err) => {
    $('vrm-loader').classList.add('hidden');
    showToast(`Erreur de chargement 3D : ${err.message || err}`, 4000);
  },
});

// ===== Neural TTS Player =====
const tts = new NeuralTTSPlayer({
  onStart: (meta, words) => {
    stage.setSpeaking(true, !!meta.isBookLine);
    ambientAudio.setDucking(true);
    $('stage-viewport')?.classList.add('is-speaking');
    $('voice-wave')?.classList.add('active');
    const { emo, val } = detectEmotion(meta.displayText || meta.text, meta.speaker);
    stage.setEmotion(emo, val);
    setStatus(meta.isBookLine ? 'En lecture…' : 'Parle…', 'speaking');
    updatePlayButtonUI();
    renderSubtitles(meta.speakerLabel || state.charName, meta.displayText || meta.text, words);
    if (meta.isBookLine && typeof meta.segIndex === 'number') {
      highlightActiveSegment(meta.segIndex, words);
    }
  },
  onWord: (wordObj, wordIdx) => {
    stage.setCurrentWord(wordObj.text, wordObj.duration / (tts.audio.playbackRate || 1));
    highlightSubtitleWord(wordIdx);
    if (state.isReadingBook) {
      highlightBookWord(state.currentIndex, wordIdx, wordObj.text);
    }
  },
  onAudioLevel: (lvl) => {
    stage.setAudioLevel(lvl);
  },
  onEnd: (meta, hadError) => {
    stage.setSpeaking(false, false);
    stage.setCurrentWord('');
    $('stage-viewport')?.classList.remove('is-speaking');
    $('voice-wave')?.classList.remove('active');
    if (!hadError && meta?.isPokeScold && state.resumeBookAfterPoke !== null) {
      const resumeIdx = state.resumeBookAfterPoke;
      state.resumeBookAfterPoke = null;
      setTimeout(() => {
        if (!tts.playing) startReadingFrom(resumeIdx);
      }, 280);
      return;
    }
    if (!hadError && state.isReadingBook && meta && meta.isBookLine) {
      advanceBookReading();
      return;
    }
    if (!hadError && state.isPlayingSummary && state.summaryQueue.length > 0) {
      playNextSummaryItem();
      return;
    }
    ambientAudio.setDucking(false);
    state.isReadingBook = false;
    state.isPlayingSummary = false;
    updatePlayButtonUI();
    setStatus('Prête à lire', 'idle');
    stage.setEmotion(ambientAudio.enabled ? 'happy' : 'relaxed', ambientAudio.enabled ? 0.42 : 0.25);
  },
  onError: (err) => {
    showToast(err.message || 'Problème audio', 3000);
  },
});

// ===== Subtitles Rendering & Zero-Lag Karaoke Sync =====
// The voice engine returns bare words: take each one from the text with the punctuation that follows it
function withPunctuation(words, text) {
  let from = 0;
  const starts = words.map((w) => {
    const at = text.indexOf(w.text, from);
    if (at >= 0) from = at + w.text.length;
    return at;
  });
  if (starts.includes(-1)) return words.map((w) => w.text);
  return starts.map((at, i) => text.slice(i ? at : 0, starts[i + 1] ?? text.length).trim());
}

function renderSubtitles(speakerLabel, text, words) {
  $('subtitle-speaker').textContent = speakerLabel.toUpperCase();
  const container = $('subtitle-text');
  const tokens = (words && words.length > 0)
    ? withPunctuation(words, text || '')
    : (text || '').split(/\s+/).filter(Boolean);

  container.innerHTML = tokens
    .map((tok, i) => `<span class="sub-word" data-wi="${i}">${escapeHtml(tok)}</span>`)
    .join(' ');
  container.scrollTop = 0;
  _subSpans = Array.from(container.querySelectorAll('.sub-word'));
  _lastSubWordIdx = -1;
}

function highlightSubtitleWord(wordIdx) {
  if (!_subSpans.length || wordIdx === _lastSubWordIdx) return;
  const container = $('subtitle-text');

  if (_lastSubWordIdx >= 0 && wordIdx > _lastSubWordIdx) {
    for (let i = _lastSubWordIdx; i < Math.min(wordIdx, _subSpans.length); i++) {
      _subSpans[i].classList.remove('active');
      _subSpans[i].classList.add('spoken');
    }
  } else {
    for (let i = 0; i < _subSpans.length; i++) {
      const sp = _subSpans[i];
      if (i < wordIdx) {
        sp.classList.add('spoken');
        sp.classList.remove('active');
      } else {
        sp.classList.remove('active', 'spoken');
      }
    }
  }

  const cur = _subSpans[wordIdx];
  if (cur) {
    cur.classList.add('active');
    cur.classList.remove('spoken');
    const top = cur.offsetTop;
    if (top > container.scrollTop + container.clientHeight - 28) {
      container.scrollTop = Math.max(0, top - 24);
    }
  }
  _lastSubWordIdx = wordIdx;
}

// ===== Book Loading & Rendering (Shared Classics + Per-User Persistent Private Vault) =====
async function loadBookList() {
  let serverBooks = [];
  try {
    const res = await fetch('/api/books', { headers: apiHeaders() });
    if (res.ok) {
      const data = await res.json();
      serverBooks = data.books || [];
      state.ai = data.ai || '';
      updateAiNotice();
    }
  } catch {}

  const localRecords = await PrivateBookVault.getAll();
  const mergedMap = new Map();
  serverBooks.forEach((b) => mergedMap.set(b.id, b));

  // Merge any personal PDFs stored in this browser's IndexedDB (even if Render restarted!)
  for (const rec of localRecords) {
    if (!rec?.id || !rec?.bookData) continue;
    if (!mergedMap.has(rec.id)) {
      const bd = rec.bookData;
      mergedMap.set(rec.id, {
        id: rec.id,
        title: bd.title || rec.id,
        author: bd.author || 'Mon PDF privé',
        num_pages: bd.num_pages || 1,
        num_segments: (bd.segments || []).length,
        has_pdf: !!rec.pdfBlob || !!bd.has_pdf,
        is_private: true,
        localOnly: true,
      });
    } else {
      const existing = mergedMap.get(rec.id);
      existing.is_private = true;
    }
  }

  state.books = Array.from(mergedMap.values()).sort((a, b) => {
    if (a.id === 'le-dieu-du-carnage') return -1;
    if (b.id === 'le-dieu-du-carnage') return 1;
    return (a.title || '').localeCompare(b.title || '', 'fr');
  });
  renderBookSelectors();
}

async function deletePrivateBook(bookId) {
  if (!bookId || bookId === 'le-dieu-du-carnage') return;
  await PrivateBookVault.remove(bookId);
  try {
    localStorage.removeItem(`hana_book_pos_${bookId}`);
    if (localStorage.getItem('hana_last_book_id') === bookId) {
      localStorage.removeItem('hana_last_book_id');
    }
  } catch {}
  try {
    await fetch(`/api/books/${encodeURIComponent(bookId)}`, {
      method: 'DELETE',
      headers: apiHeaders(),
    });
  } catch {}

  await loadBookList();
  if (state.book?.id === bookId) {
    const fallback = state.books[0]?.id || 'le-dieu-du-carnage';
    await openBook(fallback);
  }
  showToast('PDF supprimé de ta bibliothèque');
}

function renderBookSelectors() {
  const sel = $('book-select');
  sel.innerHTML = state.books
    .map((b) => `<option value="${escapeHtml(b.id)}">${b.is_private ? '🔒 ' : ''}${escapeHtml(b.title)}${b.author ? ' — ' + escapeHtml(b.author) : ''}</option>`)
    .join('');
  if (state.book) sel.value = state.book.id;

  const list = $('book-list');
  list.innerHTML = state.books.map((b) => `
    <div class="book-row ${state.book && state.book.id === b.id ? 'active' : ''}">
      <div style="min-width:0;">
        <div style="font-weight:700;font-size:13.5px;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <span>${escapeHtml(b.title)}</span>
          ${b.is_private ? '<span class="book-priv-badge">🔒 Privé</span>' : ''}
        </div>
        <div style="font-size:12px;color:var(--ink-muted);">${escapeHtml(b.author || 'Document PDF')} · ${b.num_segments ? `${b.num_pages} pages · ${b.num_segments} passages` : 'Fiches, flashcards et quiz'}</div>
      </div>
      <div style="display:flex;align-items:center;gap:6px;flex-shrink:0;">
        <button class="btn-pill ${state.book && state.book.id === b.id ? 'primary' : ''}" data-open-book="${escapeHtml(b.id)}">
          ${state.book && state.book.id === b.id ? 'Ouvert' : 'Ouvrir'}
        </button>
        ${b.is_private ? `<button type="button" class="btn-del-book" data-del-book="${escapeHtml(b.id)}" title="Supprimer ce PDF" aria-label="Supprimer « ${escapeHtml(b.title)} »">🗑️</button>` : ''}
      </div>
    </div>
  `).join('');

  list.querySelectorAll('[data-open-book]').forEach((btn) => {
    btn.addEventListener('click', () => openBook(btn.dataset.openBook));
  });
  list.querySelectorAll('[data-del-book]').forEach((btn) => {
    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const title = state.books.find((b) => b.id === btn.dataset.delBook)?.title || 'ce PDF';
      if (window.confirm(`Supprimer « ${title} » ? Le PDF et ta progression seront effacés définitivement.`)) {
        deletePrivateBook(btn.dataset.delBook);
      }
    });
  });
}

// ===== Real notes, written by the AI in the background =====
function updateAiNotice() {
  const el = $('ai-notice');
  if (!el) return;
  el.hidden = !state.ai;
  el.textContent = `Pour rédiger le résumé et le quiz, le texte du document est envoyé à une IA (${state.ai}). N’importe pas de document confidentiel.`;
}

async function callStudyApi(bookId, method) {
  const call = () => fetch(`/api/books/${encodeURIComponent(bookId)}/study`, { method, headers: apiHeaders() });
  let res = await call();
  if (res.status === 404) {
    // The hosted server forgets private books when it restarts
    const rec = await PrivateBookVault.get(bookId);
    if (rec && await restorePrivateBookToServer(rec)) res = await call();
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `Erreur ${res.status}`);
  return data;
}

async function rememberStudy(bookId, study) {
  const rec = await PrivateBookVault.get(bookId);
  if (rec?.bookData && !rec.bookData.study?.complete) {
    rec.bookData.study = study;
    await PrivateBookVault.put(rec);
  }
}

let _studyRun = 0;
async function writeStudyWithAi() {
  const book = state.book;
  if (!state.ai || !book?.is_private) return;
  const run = ++_studyRun;
  const show = (job) => {
    state.studyJob = job;
    renderStudyBanner();
  };
  show({ status: 'running', step: 0, total: 0 });
  try {
    let job = await callStudyApi(book.id, 'POST');
    for (;;) {
      if (run !== _studyRun || state.book !== book) return;
      const isNew = job.study && (book.study?.source !== 'ia' || (job.study.complete && !book.study.complete));
      if (isNew) {
        book.study = job.study;
        if (job.study.complete) state.quizState = createFreshQuizState();
        renderStudySection();
      }
      if (job.status !== 'running') break;
      show(job);
      await new Promise((resolve) => setTimeout(resolve, 2500));
      job = await callStudyApi(book.id, 'GET');
    }
    if (job.status === 'done') {
      await rememberStudy(book.id, book.study);
      showToast('Ton résumé est prêt. Appuie sur « Écouter le résumé ».', 3600);
      show(null);
    } else {
      show({ status: 'error', error: job.error || 'L’écriture s’est interrompue.' });
    }
  } catch (err) {
    if (run === _studyRun && state.book === book) show({ status: 'error', error: err.message });
  }
}

function renderStudyBanner() {
  let el = $('study-ai-banner');
  if (!el) {
    el = document.createElement('div');
    el.id = 'study-ai-banner';
    el.setAttribute('role', 'status');
    $('study-content').before(el);
  }
  const { book, studyJob: job } = state;
  const study = book?.study;
  el.hidden = !study || !book.is_private;
  if (el.hidden) return;

  el.className = 'study-ai-banner';
  if (job?.status === 'running') {
    const where = job.total ? ` Étape ${Math.min(job.step + 1, job.total)} sur ${job.total}.` : '';
    el.innerHTML = `<span class="spinner" aria-hidden="true"></span><span>${escapeHtml(state.charName)} lit le document et écrit ton résumé…${where} Tu peux continuer pendant ce temps.</span>
      <progress max="${job.total || 1}" ${job.total ? `value="${job.step}"` : ''} aria-label="Avancement du résumé"></progress>`;
    return;
  }
  let text = 'Ces fiches reprennent les phrases clés du document.';
  let action = state.ai ? 'Écrire un vrai résumé' : '';
  if (job?.status === 'error') {
    text = `Le résumé n’a pas pu être terminé : ${job.error}`;
    action = 'Réessayer';
  } else if (study.complete) {
    el.className = 'source-note';
    text = `Résumé écrit par une IA (${study.provider}) à partir de ${study.coverage} % du texte. Vérifie les points importants dans le document.`;
    action = '';
  } else if (!state.ai) {
    text += ' La rédaction par IA n’est pas activée sur ce site.';
  }
  el.innerHTML = `<span>${escapeHtml(text)}</span>${action ? `<button type="button" class="btn-pill primary" id="btn-write-study">${action}</button>` : ''}`;
  $('btn-write-study')?.addEventListener('click', writeStudyWithAi);
}

let _openBookToken = 0;

async function openBook(bookId) {
  const token = ++_openBookToken;
  stopAllSpeech();
  let loadedBook = null;
  let restoredFromVault = false;
  const metaEntry = state.books.find((b) => b.id === bookId);

  if (!metaEntry?.localOnly) {
    try {
      const res = await fetch(`/api/books/${encodeURIComponent(bookId)}`, { headers: apiHeaders() });
      if (res.ok) {
        loadedBook = await res.json();
      }
    } catch {}
  }

  // If server no longer has it (e.g. Render restarted!), load INSTANTLY from this device's IndexedDB vault & re-sync silently!
  if (!loadedBook) {
    const rec = await PrivateBookVault.get(bookId);
    if (rec?.bookData) {
      loadedBook = rec.bookData;
      restoredFromVault = true;
      restorePrivateBookToServer(rec).then((ok) => {
        if (ok && state.book?.id === bookId) {
          if (metaEntry) metaEntry.localOnly = false;
          state.lastPdfKey = '';
          syncPdfToSegment(state.currentIndex);
        }
      });
    }
  }

  if (token !== _openBookToken) return; // another book was picked meanwhile

  if (!loadedBook) {
    showToast('Impossible de charger ce livre.');
    if (bookId !== 'le-dieu-du-carnage') {
      await openBook('le-dieu-du-carnage');
    } else {
      renderLoadError();
    }
    return;
  }

  state.book = loadedBook;
  state.studyJob = null;
  if (!restoredFromVault && loadedBook.study?.complete) rememberStudy(loadedBook.id, loadedBook.study);
  const maxIdx = Math.max(0, (state.book.segments?.length || 1) - 1);
  const savedIdx = Math.min(maxIdx, getSavedBookPos(state.book.id));
  state.currentIndex = savedIdx;
  state.lastPdfKey = '';
  state.symbolFilter = 'all';
  state.flashcardIndex = 0;
  state.flashcardFlipped = false;
  state.quizState = createFreshQuizState();

  try {
    localStorage.setItem('hana_last_book_id', state.book.id);
  } catch {}

  document.title = `${state.book.title} · Hana Studio`;
  $('book-search-input').value = '';
  const phaseCount = state.book.study?.phases?.length || 0;
  $('subpill-phases').textContent = phaseCount > 1 ? `Les ${phaseCount} phases` : 'Les phases';
  updatePdfAvailability();
  $('active-book-subtitle').textContent = `${state.book.title}${state.book.author ? ' · ' + state.book.author : ''}`;
  $('book-select').value = state.book.id;
  renderBookSelectors();
  renderBookSegments();
  renderPhaseJump();
  renderStudySection();
  initChatWelcome();
  updateProgressUI(savedIdx);
  updateReadingControls();
  updatePlayButtonUI();
  renderSubtitles(`${state.charName} · Prête`, isStudyOnly()
    ? `« ${state.book.title} » est ouvert. Appuie sur Lire et je te fais le résumé.`
    : `« ${state.book.title} » est ouvert. Appuie sur Lire et je commence.`);
  if (savedIdx > 0) scrollToSegment(savedIdx, 'auto');
  if (!restoredFromVault) {
    syncPdfToSegment(savedIdx);
  }
  // Pre-warm next 5 passages from current reading spot into browser RAM for instant 0ms Play!
  setTimeout(() => prefetchAhead(savedIdx - 1, 5), 600);
}

function renderLoadError() {
  $('book-content').innerHTML = `
    <div class="load-error">
      <h2>Le livre n’a pas pu être chargé</h2>
      <p>Le serveur de Hana ne répond pas. Il se met parfois en veille : attends une minute, puis réessaie.</p>
      <button type="button" class="btn-pill primary" id="btn-retry-load">Réessayer</button>
    </div>
  `;
  $('btn-retry-load').addEventListener('click', () => {
    $('book-content').innerHTML = '<p style="color:var(--ink-muted);">Chargement du livre…</p>';
    loadLibrary();
  });
}

// Study-only book: fiches, flashcards and quiz, but no text to read aloud
function isStudyOnly() {
  return !!state.book && !state.book.segments?.length && !!state.book.study;
}

function renderStudyOnlyNotice(container) {
  container.innerHTML = `
    <div class="load-error">
      <h2>${escapeHtml(state.book.title)}</h2>
      <p>Le texte de l’œuvre est protégé par le droit d’auteur : il n’est pas inclus ici. Les fiches, les flashcards et le quiz sont tous là. Pour écouter le livre, ajoute ton propre PDF.</p>
      <div class="notice-actions">
        <button type="button" class="btn-pill primary" id="btn-notice-study">Ouvrir les fiches</button>
        <button type="button" class="btn-pill" id="btn-notice-upload">Ajouter mon document</button>
        ${state.books.some((b) => b.id === FABLES_ID) ? '<button type="button" class="btn-pill" id="btn-notice-fables">Écouter une fable</button>' : ''}
      </div>
    </div>
  `;
  $('btn-notice-study').addEventListener('click', () => switchTab('study'));
  $('btn-notice-upload').addEventListener('click', () => $('btn-quick-upload').click());
  $('btn-notice-fables')?.addEventListener('click', async () => {
    await openBook(FABLES_ID);
    startReadingFrom(0);
  });
}

function updateReadingControls() {
  const off = isStudyOnly();
  for (const id of ['btn-prev', 'btn-next', 'mob-btn-prev', 'mob-btn-next', 'book-scrubber', 'mob-scrubber', 'phase-jump-select', 'book-search-input', 'btn-autoscroll']) {
    if ($(id)) $(id).disabled = off;
  }
  if (off) {
    $('current-phase-label').textContent = 'Fiches de révision';
    $('progress-stats').textContent = '';
    $('search-status').textContent = '';
  }
  $('mob-page-badge')?.classList.toggle('hidden', off);
}

function updatePdfAvailability() {
  const hasPdf = !!state.book?.has_pdf;
  for (const id of ['view-split', 'view-pdf']) {
    $(id).disabled = !hasPdf;
    $(id).title = hasPdf ? '' : 'Pas de PDF original pour ce livre';
  }
  if (!hasPdf && state.viewMode !== 'text') setReaderView('text');
}

// Scrolls only the reading pane (scrollIntoView would also shift the off-screen mobile sheet)
function scrollToSegment(idx, behavior = 'smooth') {
  const pane = $('book-scroll');
  const el = $(`seg-${idx}`);
  if (!pane || !el) return;
  const go = (b) => {
    const p = pane.getBoundingClientRect();
    const e = el.getBoundingClientRect();
    const offset = Math.max(12, (p.height - e.height) / 2);
    pane.scrollTo({ top: pane.scrollTop + e.top - p.top - offset, behavior: b });
  };
  if (behavior === 'auto' || REDUCED_MOTION) {
    go('instant');
    // Row heights are estimates until rendered (content-visibility): settle once laid out
    requestAnimationFrame(() => requestAnimationFrame(() => go('instant')));
  } else {
    go('smooth');
  }
}

function markMatches(text, q) {
  if (!q) return escapeHtml(text);
  const low = text.toLowerCase();
  let out = '';
  let from = 0;
  for (let at = low.indexOf(q); at !== -1; at = low.indexOf(q, from)) {
    out += `${escapeHtml(text.slice(from, at))}<mark>${escapeHtml(text.slice(at, at + q.length))}</mark>`;
    from = at + q.length;
  }
  return out + escapeHtml(text.slice(from));
}

function renderBookSegments(filterQuery = '') {
  const container = $('book-content');
  if (isStudyOnly()) {
    renderStudyOnlyNotice(container);
    return;
  }
  if (!state.book || !state.book.segments?.length) {
    container.innerHTML = '<p style="color:var(--ink-muted);">Aucun texte trouvé dans ce livre.</p>';
    return;
  }

  const q = filterQuery.trim().toLowerCase();
  let lastPage = null;
  let matchCount = 0;
  const htmlParts = [];

  const showCoverSig = state.fx.signature && (state.signature.text || '').trim().length > 0;
  htmlParts.push(`
    <header class="book-cover-banner">
      <div class="book-cover-kicker">${state.book.segments.length} ${state.book.id === 'le-dieu-du-carnage' ? 'répliques' : 'passages'}</div>
      <h2 class="book-cover-title">${escapeHtml(state.book.title)}</h2>
      <div class="book-cover-meta">${escapeHtml(state.book.author || '')} · Choisis un passage : ${escapeHtml(state.charName)} lit à partir de là</div>
      <div class="book-cover-sig" id="book-cover-sig" style="${showCoverSig ? '' : 'display:none;'}">${escapeHtml((state.signature.text || '').trim())}</div>
    </header>
  `);

  state.book.segments.forEach((seg, idx) => {
    if (q && !seg.text.toLowerCase().includes(q) && !(seg.speaker || '').toLowerCase().includes(q)) {
      return;
    }
    matchCount++;

    if (seg.page !== lastPage) {
      lastPage = seg.page;
      htmlParts.push(`<div class="page-divider">Page ${seg.page}${seg.phase ? ' · ' + escapeHtml(seg.phase) : ''}</div>`);
    }

    const isStage = seg.type === 'stage_direction';
    const speakerBadge = seg.speaker
      ? `<span class="speaker-pill ${speakerClass(seg.speaker)}">${escapeHtml(seg.speaker)}</span>`
      : (isStage ? `<span class="speaker-pill speaker-narrateur">Didascalie</span>` : '');

    const footnotesHtml = (seg.footnotes && seg.footnotes.length)
      ? `<div class="footnote-bar"><strong>Lexique :</strong> ${seg.footnotes.map(escapeHtml).join(' · ')}</div>`
      : '';

    htmlParts.push(`
      <div class="segment-item ${isStage ? 'stage-dir' : ''} ${idx === state.currentIndex ? 'active' : ''}" data-idx="${idx}" id="seg-${idx}">
        <div class="segment-header">
          <div>${speakerBadge}</div>
          <button type="button" class="segment-page-tag" tabindex="${idx === state.currentIndex ? 0 : -1}">p. ${seg.page} · Lire ici</button>
        </div>
        <div class="segment-text" id="seg-text-${idx}">${markMatches(seg.text, q)}</div>
        ${footnotesHtml}
      </div>
    `);
  });

  if (htmlParts.length === 1) {
    htmlParts.push(`<p style="color:var(--ink-muted);padding:20px 0;">Aucun passage ne correspond à « ${escapeHtml(filterQuery)} ».</p>`);
  }

  container.innerHTML = htmlParts.join('');
  $('search-status').textContent = q ? `${matchCount} passage${matchCount > 1 ? 's' : ''}` : '';
}

function renderPhaseJump() {
  const sel = $('phase-jump-select');
  const chapters = state.book?.chapters || [];
  sel.innerHTML = '<option value="">Aller à un moment clé…</option>' + chapters
    .map((c) => `<option value="${c.start_index}">p. ${c.page} — ${escapeHtml(c.title)}</option>`)
    .join('');
}

function highlightActiveSegment(idx, words) {
  document.querySelectorAll('.segment-item.active').forEach((el) => {
    el.classList.remove('active');
    const prevIdx = Number(el.dataset.idx);
    const prevSeg = state.book?.segments?.[prevIdx];
    const prevTextEl = $(`seg-text-${prevIdx}`);
    if (prevSeg && prevTextEl) {
      prevTextEl.textContent = prevSeg.text;
    }
    el.querySelector('.segment-page-tag')?.setAttribute('tabindex', '-1');
  });

  _bookSpans = [];
  _bookSpansSegIdx = -1;
  _lastBookSpan = null;

  const el = $(`seg-${idx}`);
  if (!el) return;
  el.classList.add('active');
  el.querySelector('.segment-page-tag')?.setAttribute('tabindex', '0');

  // Wrap tokens for word-by-word highlight inside the book itself!
  const seg = state.book.segments[idx];
  const textEl = $(`seg-text-${idx}`);
  if (seg && textEl) {
    const rawTokens = seg.text.split(/(\s+)/);
    let wCounter = 0;
    textEl.innerHTML = rawTokens.map((tok) => {
      if (/^\s+$/.test(tok)) return tok;
      return `<span class="book-word" data-bwi="${wCounter++}">${escapeHtml(tok)}</span>`;
    }).join('');
    _bookSpans = Array.from(textEl.querySelectorAll('.book-word'));
    _bookSpansSegIdx = idx;
  }

  if (state.autoScroll) {
    scrollToSegment(idx);
  }
}

function highlightBookWord(segIdx, wordIdx, spokenWord) {
  if (_bookSpansSegIdx !== segIdx || !_bookSpans.length) {
    const textEl = $(`seg-text-${segIdx}`);
    if (!textEl) return;
    _bookSpans = Array.from(textEl.querySelectorAll('.book-word'));
    _bookSpansSegIdx = segIdx;
    _lastBookSpan = null;
  }
  const spans = _bookSpans;
  if (!spans.length) return;

  // Find best matching span near wordIdx (tolerant of punctuation / speaker prefix)
  const cleanSpoken = (spokenWord || '').toLowerCase().replace(/[^a-zàâäéèêëïîôöùûüç0-9]/g, '');
  let target = null;
  if (cleanSpoken) {
    for (let offset = 0; offset <= 6; offset++) {
      for (const candidateIdx of [wordIdx + offset, wordIdx - offset]) {
        if (candidateIdx >= 0 && candidateIdx < spans.length) {
          const cleanSpan = spans[candidateIdx].textContent.toLowerCase().replace(/[^a-zàâäéèêëïîôöùûüç0-9]/g, '');
          if (cleanSpan && (cleanSpan === cleanSpoken || cleanSpan.includes(cleanSpoken) || cleanSpoken.includes(cleanSpan))) {
            target = spans[candidateIdx];
            break;
          }
        }
      }
      if (target) break;
    }
  }
  if (!target) {
    target = spans[Math.min(wordIdx, spans.length - 1)];
  }
  if (target && target !== _lastBookSpan) {
    if (_lastBookSpan) _lastBookSpan.classList.remove('active-word');
    target.classList.add('active-word');
    _lastBookSpan = target;
  }
}

function updateProgressUI(idx) {
  const segs = state.book?.segments || [];
  const total = segs.length;
  const seg = segs[idx];
  const pct = total > 1 ? Math.round((idx / (total - 1)) * 100) : 0;

  const maxIdx = Math.max(0, total - 1);
  const scrubber = $('book-scrubber');
  scrubber.max = maxIdx;
  scrubber.value = idx;

  const mobScrubber = $('mob-scrubber');
  if (mobScrubber) {
    mobScrubber.max = maxIdx;
    mobScrubber.value = idx;
  }

  $('progress-stats').textContent = `${idx + 1} / ${total} · ${pct}%`;
  if (seg) {
    saveBookPos(state.book.id, idx);
    $('current-phase-label').textContent = `Page ${seg.page}${seg.phase ? ' · ' + seg.phase : ''}`;
    const mobPage = $('mob-page-badge');
    if (mobPage) mobPage.textContent = `p. ${seg.page}`;
  }
}

function syncPdfToSegment(idx) {
  const seg = state.book?.segments?.[idx];
  if (!seg || !state.book?.has_pdf) return;
  const sheet = seg.sheet ?? (seg.page - 1);
  const side = seg.side || 'full';
  const key = `${state.book.id}:${sheet}:${side}`;
  if (key === state.lastPdfKey) return;
  state.lastPdfKey = key;
  state.currentPdfPageIdx = idx;

  const url = `/api/pdf/${encodeURIComponent(state.book.id)}/page/${sheet}?side=${encodeURIComponent(side)}&cid=${encodeURIComponent(CLIENT_ID)}`;
  $('pdf-page-img').src = url;
  $('pdf-page-title').textContent = `Page ${seg.page} du livre original`;
  $('pdf-caption').textContent = seg.phase
    ? `Page ${seg.page} · ${seg.phase}`
    : `Page ${seg.page} · Synchronisée avec la lecture`;
}

// ===== Playback Control =====
function getSpeakableText(seg) {
  if (!seg) return '';
  if (seg.type === 'stage_direction' && !tts.settings.readStageDirections) {
    return '';
  }
  return seg.tts_text || seg.text || '';
}

function prefetchAhead(fromIdx, count = 5) {
  const segs = state.book?.segments || [];
  let queued = 0;
  for (let i = 1; i <= count + 3 && queued < count; i++) {
    const next = segs[fromIdx + i];
    if (!next) break;
    const txt = getSpeakableText(next);
    if (txt) {
      tts.prefetch(txt, next.speaker, next.type === 'stage_direction');
      queued++;
    }
  }
}

function startReadingFrom(idx, step = 1) {
  if (!state.book || !state.book.segments?.length) return;
  const total = state.book.segments.length;
  let targetIdx = Math.max(0, Math.min(total - 1, idx));

  // Skip stage directions if user disabled them
  while (targetIdx >= 0 && targetIdx < total && !getSpeakableText(state.book.segments[targetIdx])) {
    targetIdx += step;
  }
  if (targetIdx < 0) {
    startReadingFrom(0);
    return;
  }
  if (targetIdx >= total) {
    stopAllSpeech();
    showToast('Tu as terminé le livre. Bravo !');
    return;
  }

  state.isPlayingSummary = false;
  state.summaryQueue = [];
  state.isReadingBook = true;
  state.currentIndex = targetIdx;

  const seg = state.book.segments[targetIdx];
  updateProgressUI(targetIdx);
  syncPdfToSegment(targetIdx);

  const textToRead = getSpeakableText(seg);
  const reader = seg.type === 'stage_direction' ? `${state.charName} (didascalie)` : state.charName;
  const speakerLabel = `${seg.speaker || reader} · p. ${seg.page}`;

  tts.speak(textToRead, {
    isBookLine: true,
    segIndex: targetIdx,
    speaker: seg.speaker,
    isNarration: seg.type === 'stage_direction',
    speakerLabel,
    displayText: seg.text,
  });
  updatePlayButtonUI();

  prefetchAhead(targetIdx);
}

function readPrevious() {
  startReadingFrom(Math.max(0, state.currentIndex - 1), -1);
}

function advanceBookReading() {
  if (!state.book) return;
  const nextIdx = state.currentIndex + 1;
  if (nextIdx < state.book.segments.length) {
    startReadingFrom(nextIdx);
  } else {
    state.isReadingBook = false;
    updatePlayButtonUI();
    setStatus('Lecture terminée ✨', 'idle');
    stage.setEmotion('happy', 0.72);
    showToast('Tu as terminé la lecture du livre !');
  }
}

function stopAllSpeech() {
  state.isReadingBook = false;
  state.isPlayingSummary = false;
  state.resumeBookAfterPoke = null;
  state.summaryQueue = [];
  tts.stop();
  ambientAudio.setDucking(false);
  stage.setSpeaking(false, false);
  $('stage-viewport')?.classList.remove('is-speaking');
  $('voice-wave')?.classList.remove('active');
  setStatus('Prête à lire', 'idle');
  updatePlayButtonUI();
}

function togglePlayPause() {
  if (tts.playing && tts._currentMeta?.isPokeScold) {
    state.resumeBookAfterPoke = null;
    startReadingFrom(state.currentIndex);
    return;
  }
  if (tts.playing && !tts.paused) {
    tts.pause();
    ambientAudio.setDucking(false);
    stage.setSpeaking(false, false);
    $('stage-viewport')?.classList.remove('is-speaking');
    $('voice-wave')?.classList.remove('active');
    setStatus('En pause', 'idle');
    updatePlayButtonUI();
    return;
  }
  if (tts.paused) {
    tts.resume();
    ambientAudio.setDucking(true);
    stage.setSpeaking(true, state.isReadingBook);
    $('stage-viewport')?.classList.add('is-speaking');
    $('voice-wave')?.classList.add('active');
    setStatus(state.isReadingBook ? 'En lecture…' : 'Parle…', 'speaking');
    updatePlayButtonUI();
    return;
  }
  if (isStudyOnly()) {
    startFullAudioSummary();
    return;
  }
  startReadingFrom(state.currentIndex);
}

const ICON_PLAY = '<svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor" aria-hidden="true"><path d="M7 4.5v15a1 1 0 0 0 1.53.85l12-7.5a1 1 0 0 0 0-1.7l-12-7.5A1 1 0 0 0 7 4.5Z"/></svg>';
const ICON_PAUSE = '<svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor" aria-hidden="true"><rect x="5" y="4" width="5" height="16" rx="1.5"/><rect x="14" y="4" width="5" height="16" rx="1.5"/></svg>';

function updatePlayButtonUI() {
  const isPlaying = tts.playing && !tts.paused;
  const started = tts.paused || state.currentIndex > 0;
  for (const [prefix, idle] of [['', isStudyOnly() ? 'Lire le résumé' : 'Lire le livre'], ['mob-', 'Lire']]) {
    $(`${prefix}play-icon`).innerHTML = isPlaying ? ICON_PAUSE : ICON_PLAY;
    $(`${prefix}play-label`).textContent = isPlaying ? 'Pause' : (started ? 'Reprendre' : idle);
  }
}

function speakStandalone(text, label = null, emotionHint = null) {
  state.isReadingBook = false;
  state.isPlayingSummary = false;
  state.summaryQueue = [];
  updatePlayButtonUI();
  tts.speakStreamed(text, {
    isBookLine: false,
    isNarration: true,
    speakerLabel: label || `${state.charName} · Explication`,
    displayText: text,
  });
  if (emotionHint) stage.setEmotion(emotionHint, 0.65);
}

// ===== Guided Audio Summary Mode =====
function startFullAudioSummary() {
  const study = state.book?.study;
  if (!study) return;
  stopAllSpeech();

  const items = [];
  if (study.audio_summary_script && study.audio_summary_script.length) {
    study.audio_summary_script.forEach((step) => items.push(step));
  } else if (study.overview) {
    items.push({ title: 'Résumé express', text: study.overview.pitch });
    (study.overview.bullets || []).forEach((b, i) => items.push({ title: `Étape ${i + 1}`, text: b }));
  }

  if (!items.length) {
    showToast('Aucun résumé disponible pour ce livre.');
    return;
  }

  state.summaryQueue = [...items];
  state.isPlayingSummary = true;
  if (window.innerWidth <= 920) {
    openMobileTab('stage');
  } else {
    switchTab('study');
  }
  playNextSummaryItem();
}

function playNextSummaryItem() {
  const item = state.summaryQueue.shift();
  if (!item) {
    state.isPlayingSummary = false;
    setStatus('Résumé terminé ✨', 'idle');
    stage.setEmotion('happy', 0.7);
    updatePlayButtonUI();
    return;
  }
  updatePlayButtonUI();
  tts.speakStreamed(item.text, {
    isBookLine: false,
    isNarration: true,
    speakerLabel: `${state.charName} · ${item.title}`,
    displayText: item.text,
  });
  // Prefetch opening sentence of next summary step
  if (state.summaryQueue[0]) {
    const firstSent = (state.summaryQueue[0].text || '').split(/(?<=[.!?…])\s+/)[0];
    if (firstSent) tts.prefetch(firstSent, null, true);
  }
}

// ===== Study & Exam Mastery Studio (Flagship Edition) =====
async function copyTextToClipboard(text, successMsg = 'Copié dans le presse-papiers ! 📋') {
  try {
    await navigator.clipboard.writeText(text);
    showToast(successMsg);
  } catch {
    showToast('Copie non disponible sur ce navigateur.');
  }
}

// Source bullets already start with "1. ": the list adds its own numbers
const stripNumber = (text) => String(text).replace(/^\d+[.)]\s*/, '');

function buildExamCheatSheetText(book) {
  const s = book?.study || {};
  const ov = s.overview || {};
  const lines = [
    `═══ FICHE EXAMEN : ${book?.title || 'Document'} ═══`,
    '',
    '▶ EN BREF :',
    ov.pitch || '',
    '',
    '▶ REPÈRES CLÉS :',
    ...(ov.facts || []).map((f) => `• ${f}`),
    '',
    '▶ DÉROULEMENT ESSENTIEL :',
    ...(ov.bullets || []).map((b, i) => `${i + 1}. ${stripNumber(b)}`),
  ];
  if (ov.exam_tip) {
    lines.push('', '▶ THÈSE À DÉFENDRE :', ov.exam_tip);
  }
  if ((s.quotes || []).length) {
    lines.push('', '▶ CITATIONS CLÉS :');
    s.quotes.slice(0, 5).forEach((q) => {
      lines.push(`• « ${q.quote} » (${q.speaker}) — ${q.analysis}`);
    });
  }
  return lines.join('\n');
}

function buildFlashcardsForBook(book) {
  const study = book?.study;
  if (!study) return [];
  const cards = [];

  (study.characters || []).forEach((c, i) => {
    cards.push({
      id: `char_${i}`,
      tag: `🎭 PERSONNAGE · ${c.role || 'Figure'}`,
      front: `Qui est ${c.name} et quel est son rôle clé ?`,
      back: `${c.summary}${c.evolution ? `\n\n📈 Évolution : ${c.evolution}` : ''}${c.quote ? `\n\n💬 « ${c.quote} »` : ''}`,
      speak: `${c.name}. ${c.summary} ${c.evolution || ''}`,
    });
  });

  (study.symbols_and_themes || []).forEach((s, i) => {
    cards.push({
      id: `sym_${i}`,
      tag: `🔑 ${s.category || 'THÈME'}`,
      front: `Que symbolise ou signifie « ${s.title} » ?`,
      back: `${s.meaning}${s.exam_use ? `\n\n✍️ En copie : ${s.exam_use}` : ''}`,
      speak: `${s.title}. ${s.meaning} ${s.exam_use || ''}`,
    });
  });

  (study.quotes || []).slice(0, 6).forEach((q, i) => {
    cards.push({
      id: `quo_${i}`,
      tag: `💬 CITATION · ${q.theme || 'Analyse'}`,
      front: `« ${q.quote} »\n\nQui parle et comment l’analyser à l’examen ?`,
      back: `🗣️ ${q.speaker}\n\n🎯 Analyse : ${q.analysis}`,
      speak: `${q.speaker} dit : ${q.quote}. Analyse : ${q.analysis}`,
    });
  });

  if (!cards.length && (study.overview?.bullets || []).length) {
    study.overview.bullets.forEach((b, i) => {
      cards.push({
        id: `bul_${i}`,
        tag: `⚡ POINT CLÉ ${i + 1}`,
        front: `Quel est le point essentiel n°${i + 1} de « ${book.title} » ?`,
        back: b,
        speak: b,
      });
    });
  }
  return cards;
}

function selectStudySubSection(section) {
  state.studySection = section;
  document.querySelectorAll('.subpill').forEach((p) => {
    p.classList.toggle('active', p.dataset.section === section);
  });
  revealActiveSubpill();
  renderStudySection();
  $('study-content').scrollTop = 0;
}

function revealActiveSubpill() {
  const nav = $('study-subnav');
  const pill = nav.querySelector('.subpill.active');
  if (!pill) return;
  const left = pill.offsetLeft - nav.offsetLeft - (nav.clientWidth - pill.offsetWidth) / 2;
  nav.scrollTo({ left, behavior: REDUCED_MOTION ? 'instant' : 'smooth' });
}

function renderStudySection() {
  renderStudyBanner();
  const container = $('study-content');
  const study = state.book?.study;
  if (!study) {
    container.innerHTML = '<div class="study-card"><p>Aucun résumé généré pour ce livre.</p></div>';
    return;
  }

  const sec = state.studySection;
  const bookId = state.book.id;
  const mastery = loadBookMastery(bookId);
  const allCards = buildFlashcardsForBook(state.book);
  const masteredCount = allCards.filter((c) => mastery.masteredCards.includes(c.id)).length;
  const cardsPct = allCards.length ? Math.round((masteredCount / allCards.length) * 100) : 0;

  if (sec === 'overview') {
    const ov = study.overview || {};
    const bestQuizStr = mastery.bestQuizPct !== null ? `${mastery.bestQuizPct}%` : '—';
    container.innerHTML = `
      <div class="study-hero">
        <div class="study-hero-copy">
          <span class="hero-kicker">${escapeHtml(state.book.title)}</span>
          <h2>L’essentiel à savoir</h2>
          <p>${escapeHtml(ov.pitch || '')}</p>
        </div>
        <div class="study-hero-actions">
          <button class="btn-pill primary" id="btn-hero-summary"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><polygon points="6 3 20 12 6 21 6 3"/></svg><span>Écouter le résumé</span></button>
          <button class="btn-pill" id="btn-hero-flashcards"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="14" height="14" rx="2"/><path d="M7 3h11a2 2 0 0 1 2 2v11"/></svg><span>Flashcards (${masteredCount}/${allCards.length})</span></button>
          <button class="btn-pill" id="btn-hero-quiz"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9H4.5a2.5 2.5 0 0 1 0-5H6"/><path d="M18 9h1.5a2.5 2.5 0 0 0 0-5H18"/><path d="M4 22h16"/><path d="M10 14.66V17c0 .55-.47.98-.97 1.21C7.85 18.75 7 20.24 7 22"/><path d="M14 14.66V17c0 .55.47.98.97 1.21C16.15 18.75 17 20.24 17 22"/><path d="M18 2H6v7a6 6 0 0 0 12 0V2Z"/></svg><span>Quiz</span></button>
          <button class="btn-pill" id="btn-hero-copy"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg><span>Copier la fiche</span></button>
        </div>
      </div>

      <div class="exam-kpi-strip">
        <div class="exam-kpi">
          <span class="kpi-val">${state.book.num_pages || 1}</span>
          <span class="kpi-lbl">Pages</span>
        </div>
        <div class="exam-kpi">
          <span class="kpi-val">${(study.quotes || []).length}</span>
          <span class="kpi-lbl">Citations clés</span>
        </div>
        <div class="exam-kpi">
          <span class="kpi-val">${cardsPct}%</span>
          <span class="kpi-lbl">Flashcards</span>
        </div>
        <div class="exam-kpi">
          <span class="kpi-val">${bestQuizStr}</span>
          <span class="kpi-lbl">Meilleur quiz</span>
        </div>
      </div>

      <div class="study-stack">
        <div class="study-card">
          <div class="study-card-head">
            <div>
              <span class="study-tag">Fiche d’identité</span>
              <h3>À placer dans ton introduction</h3>
            </div>
            <button class="speak-card-btn" data-speak="${escapeHtml(ov.intro_speech || ov.pitch || '')}">🔊 Écouter</button>
          </div>
          <ul class="luxury-list">
            ${(ov.facts || []).map((f) => `<li>${escapeHtml(f)}</li>`).join('')}
          </ul>
        </div>

        <div class="study-card">
          <div class="study-card-head">
            <div>
              <span class="study-tag">Synthèse</span>
              <h3>Les ${(ov.bullets || []).length} points clés à retenir</h3>
            </div>
            <button class="speak-card-btn" data-speak="${escapeHtml((ov.bullets || []).join(' '))}">🔊 Écouter</button>
          </div>
          <ol class="numbered-timeline">
            ${(ov.bullets || []).map((b, i) => `
              <li>
                <span class="tl-num">${i + 1}</span>
                <span>${escapeHtml(stripNumber(b))}</span>
              </li>
            `).join('')}
          </ol>
        </div>

        ${ov.exam_tip ? `
        <div class="study-card study-thesis-card">
          <div class="study-card-head">
            <div>
              <span class="study-tag" style="background:var(--sage-soft);color:var(--sage);">Pour l’examen</span>
              <h3>La thèse à défendre</h3>
            </div>
            <button class="speak-card-btn" data-speak="${escapeHtml(ov.exam_tip)}">🔊 Écouter</button>
          </div>
          <p class="thesis-text">${escapeHtml(ov.exam_tip)}</p>
        </div>` : ''}
      </div>
    `;
    $('btn-hero-summary')?.addEventListener('click', startFullAudioSummary);
    $('btn-hero-flashcards')?.addEventListener('click', () => selectStudySubSection('flashcards'));
    $('btn-hero-quiz')?.addEventListener('click', () => selectStudySubSection('quiz'));
    $('btn-hero-copy')?.addEventListener('click', () => {
      copyTextToClipboard(buildExamCheatSheetText(state.book), 'Fiche copiée. Colle-la dans tes notes.');
    });
  } else if (sec === 'flashcards') {
    renderFlashcards(container, allCards, mastery);
  } else if (sec === 'phases') {
    const phases = study.phases || [];
    if (!phases.length) {
      container.innerHTML = '<div class="study-card"><p>Aucune phase détaillée détectée pour ce document. Demande à Hana un découpage dans <strong>Parler à Hana</strong> !</p></div>';
    } else {
      container.innerHTML = `
        <div class="phases-timeline">
          ${phases.map((p, i) => `
            <div class="study-card phase-card">
              <div class="phase-step-badge">${i + 1}</div>
              <div class="study-card-head">
                <div>
                  <span class="study-tag">PHASE ${i + 1} · ${escapeHtml(p.pages || '')}</span>
                  <h3>${escapeHtml(p.title)}</h3>
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap;">
                  ${typeof p.jump_index === 'number' ? `<button class="speak-card-btn secondary" data-jump-idx="${p.jump_index}">📖 Voir</button>` : ''}
                  <button class="speak-card-btn" data-speak="${escapeHtml(p.title + '. ' + p.summary + ' ' + (p.exam_point || ''))}">🔊 Écouter</button>
                </div>
              </div>
              <p>${escapeHtml(p.summary)}</p>
              ${p.exam_point ? `<div class="exam-callout">🎯 <strong>Pour l’examen :</strong> ${escapeHtml(p.exam_point)}</div>` : ''}
            </div>
          `).join('')}
        </div>
      `;
    }
  } else if (sec === 'characters') {
    const chars = study.characters || [];
    if (!chars.length) {
      container.innerHTML = `
        <div class="study-card" style="text-align:center;padding:28px;">
          <div style="font-size:32px;margin-bottom:6px;">🎭</div>
          <h3 style="margin-bottom:6px;">Aucune figure principale isolée</h3>
          <p>Ce document semble être un cours ou un texte théorique sans personnages récurrents. Regarde <strong>Thèmes &amp; Symboles</strong> ou pose ta question dans <strong>Parler à Hana</strong>.</p>
        </div>
      `;
    } else {
      container.innerHTML = `
        <div class="study-grid">
          ${chars.map((c) => {
            const initials = (c.name || '?').trim().split(/\s+/).map((w) => w[0]).join('').slice(0, 2).toUpperCase();
            return `
            <div class="study-card char-card">
              <div class="study-card-head">
                <div style="display:flex;align-items:center;gap:11px;min-width:0;">
                  <div class="char-monogram">${escapeHtml(initials)}</div>
                  <div style="min-width:0;">
                    <span class="study-tag">${escapeHtml(c.role)}</span>
                    <h3>${escapeHtml(c.name)}</h3>
                  </div>
                </div>
                <button class="speak-card-btn" aria-label="Écouter la fiche de ${escapeHtml(c.name)}" data-speak="${escapeHtml(c.name + ', ' + c.role + '. ' + c.summary + ' ' + (c.evolution || ''))}">🔊</button>
              </div>
              <p>${escapeHtml(c.summary)}</p>
              ${c.evolution ? `<div class="exam-callout soft">📈 <strong>Évolution :</strong> ${escapeHtml(c.evolution)}</div>` : ''}
              ${c.quote ? `<div class="quote-box">« ${escapeHtml(c.quote)} »</div>` : ''}
            </div>
          `;
          }).join('')}
        </div>
      `;
    }
  } else if (sec === 'symbols') {
    const items = study.symbols_and_themes || [];
    if (!items.length) {
      container.innerHTML = '<div class="study-card"><p>Aucun thème isolé pour le moment. Pose une question à Hana dans <strong>💬 Parler</strong> !</p></div>';
    } else {
      const cats = Array.from(new Set(items.map((s) => (s.category || 'THÈME').split('·')[0].trim())));
      const activeCat = state.symbolFilter === 'all' || cats.includes(state.symbolFilter) ? state.symbolFilter : 'all';
      const filtered = activeCat === 'all'
        ? items
        : items.filter((s) => (s.category || 'THÈME').split('·')[0].trim() === activeCat);
      container.innerHTML = `
        ${cats.length > 1 ? `
          <div class="filter-chip-row">
            <button type="button" class="filter-chip ${activeCat === 'all' ? 'active' : ''}" data-sym-cat="all">✨ Tous (${items.length})</button>
            ${cats.map((cat) => `<button type="button" class="filter-chip ${activeCat === cat ? 'active' : ''}" data-sym-cat="${escapeHtml(cat)}">${escapeHtml(cat)}</button>`).join('')}
          </div>
        ` : ''}
        <div class="study-grid">
          ${filtered.map((s) => `
            <div class="study-card">
              <div class="study-card-head">
                <div>
                  <span class="study-tag">${escapeHtml(s.category || 'SYMBOLE')}</span>
                  <h3>${escapeHtml(s.title)}</h3>
                </div>
                <button class="speak-card-btn" data-speak="${escapeHtml(s.title + '. ' + s.meaning + ' ' + (s.exam_use || ''))}">🔊 Écouter</button>
              </div>
              <p>${escapeHtml(s.meaning)}</p>
              ${s.exam_use ? `<div class="exam-callout sage">✍️ <strong>En copie :</strong> ${escapeHtml(s.exam_use)}</div>` : ''}
            </div>
          `).join('')}
        </div>
      `;
      container.querySelectorAll('[data-sym-cat]').forEach((btn) => {
        btn.addEventListener('click', () => {
          state.symbolFilter = btn.dataset.symCat;
          renderStudySection();
        });
      });
    }
  } else if (sec === 'quotes') {
    const quotes = study.quotes || [];
    if (!quotes.length) {
      container.innerHTML = '<div class="study-card"><p>Aucune citation extraite pour ce document.</p></div>';
    } else {
      container.innerHTML = `
        <div class="study-stack">
          ${quotes.map((q, idx) => `
            <div class="study-card">
              <div class="study-card-head">
                <div>
                  <span class="study-tag">${escapeHtml(q.speaker)} · ${escapeHtml(q.theme)}</span>
                  <h3>Citation ${idx + 1}</h3>
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap;">
                  <button class="speak-card-btn secondary" data-copy-quote="${escapeHtml(`« ${q.quote} » (${q.speaker})`)}">📋 Copier</button>
                  <button class="speak-card-btn" data-speak="${escapeHtml(q.speaker + ' dit : ' + q.quote + '. Analyse : ' + q.analysis)}">🔊 Écouter</button>
                </div>
              </div>
              <div class="quote-box">« ${escapeHtml(q.quote)} »</div>
              <p><strong>🎯 Comment l’analyser :</strong> ${escapeHtml(q.analysis)}</p>
            </div>
          `).join('')}
        </div>
      `;
      container.querySelectorAll('[data-copy-quote]').forEach((btn) => {
        btn.addEventListener('click', () => copyTextToClipboard(btn.dataset.copyQuote, 'Citation copiée ! 📋'));
      });
    }
  } else if (sec === 'essays') {
    const plans = study.essay_plans || [];
    if (!plans.length) {
      container.innerHTML = '<div class="study-card"><p>Aucun plan de dissertation enregistré pour ce document.</p></div>';
    } else {
      container.innerHTML = `
        <div class="study-stack">
          ${plans.map((ep, idx) => {
            const copyTxt = `SUJET : ${ep.subject}\nPROBLÉMATIQUE : ${ep.problematique}\n\n` +
              ep.parts.map((pt) => `${pt.title}\n  → ${pt.details}`).join('\n');
            return `
            <div class="study-card essay-card">
              <div class="study-card-head">
                <div>
                  <span class="study-tag">SUJET EXAMEN #${idx + 1}</span>
                  <h3>${escapeHtml(ep.subject)}</h3>
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap;">
                  <button class="speak-card-btn secondary" data-copy-plan="${escapeHtml(copyTxt)}">📋 Copier</button>
                  <button class="speak-card-btn" data-speak="${escapeHtml('Sujet : ' + ep.subject + '. Problématique : ' + ep.problematique + '. ' + ep.parts.map((pt) => pt.title + ' : ' + pt.details).join(' '))}">🔊 Écouter</button>
                </div>
              </div>
              <div class="exam-callout">🧭 <strong>Problématique :</strong> ${escapeHtml(ep.problematique)}</div>
              <div class="essay-parts">
                ${ep.parts.map((pt) => `
                  <div class="essay-part-row">
                    <div class="essay-part-title">${escapeHtml(pt.title)}</div>
                    <div class="essay-part-desc">${escapeHtml(pt.details)}</div>
                  </div>
                `).join('')}
              </div>
            </div>
          `;
          }).join('')}
        </div>
      `;
      container.querySelectorAll('[data-copy-plan]').forEach((btn) => {
        btn.addEventListener('click', () => copyTextToClipboard(btn.dataset.copyPlan, 'Plan complet copié ! 📋'));
      });
    }
  } else if (sec === 'quiz') {
    renderQuiz(container, study.quiz || []);
  }

  container.querySelectorAll('[data-speak]').forEach((btn) => {
    btn.addEventListener('click', () => {
      speakStandalone(btn.dataset.speak, `${state.charName} · Révision Examen`);
    });
  });

  container.querySelectorAll('[data-jump-idx]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const idx = Number(btn.dataset.jumpIdx);
      navigateTab('reader');
      startReadingFrom(idx);
    });
  });
}

function renderFlashcards(container, cards, mastery) {
  if (!cards.length) {
    container.innerHTML = '<div class="study-card"><p>Aucune flashcard disponible pour ce livre.</p></div>';
    return;
  }
  const idx = Math.max(0, Math.min(cards.length - 1, state.flashcardIndex));
  state.flashcardIndex = idx;
  const card = cards[idx];
  const isMastered = mastery.masteredCards.includes(card.id);
  const masteredCount = cards.filter((c) => mastery.masteredCards.includes(c.id)).length;
  const pct = Math.round((masteredCount / cards.length) * 100);

  container.innerHTML = `
    <div class="fc-shell">
      <div class="fc-top-bar">
        <div class="fc-progress-info">
          <span class="study-tag" style="margin:0;">CARTE ${idx + 1} / ${cards.length}</span>
          <span class="fc-mastered-pill">✅ ${masteredCount} / ${cards.length} maîtrisées (${pct}%)</span>
        </div>
        <div class="fc-bar-track"><div class="fc-bar-fill" style="width:${pct}%"></div></div>
      </div>

      <div class="fc-scene" id="fc-scene">
        <div class="fc-card ${state.flashcardFlipped ? 'flipped' : ''} ${isMastered ? 'mastered' : ''}" id="fc-card">
          <div class="fc-face fc-front" ${state.flashcardFlipped ? 'inert' : ''}>
            <div class="fc-face-head">
              <span class="study-tag" style="margin:0;">${escapeHtml(card.tag)}</span>
              ${isMastered ? '<span class="fc-check-badge">✅ Maîtrisée</span>' : ''}
            </div>
            <div class="fc-front-text">${escapeHtml(card.front).replace(/\n/g, '<br>')}</div>
            <button type="button" class="fc-tap-cue" data-flip>Voir la réponse</button>
          </div>
          <div class="fc-face fc-back" ${state.flashcardFlipped ? '' : 'inert'}>
            <div class="fc-face-head">
              <span class="study-tag" style="margin:0;background:var(--sage-soft);color:var(--sage);">RÉPONSE &amp; ANALYSE</span>
              <button type="button" class="speak-card-btn" id="btn-fc-speak">🔊 Écouter</button>
            </div>
            <div class="fc-back-text">${escapeHtml(card.back).replace(/\n/g, '<br>')}</div>
            <button type="button" class="fc-tap-cue" data-flip>Revoir la question</button>
          </div>
        </div>
      </div>

      <div class="fc-controls">
        <button type="button" class="btn-pill" id="btn-fc-prev">← Précédente</button>
        <button type="button" class="btn-pill fc-btn-review" id="btn-fc-review">🔁 À revoir</button>
        <button type="button" class="btn-pill primary fc-btn-know" id="btn-fc-know">${isMastered ? '✅ Maîtrisée' : '✅ Je maîtrise !'}</button>
        <button type="button" class="btn-pill" id="btn-fc-next">Suivante →</button>
      </div>
    </div>
  `;

  const flipCard = () => {
    state.flashcardFlipped = !state.flashcardFlipped;
    const cardEl = $('fc-card');
    const hadFocus = cardEl.contains(document.activeElement);
    cardEl.classList.toggle('flipped', state.flashcardFlipped);
    const front = cardEl.querySelector('.fc-front');
    const back = cardEl.querySelector('.fc-back');
    front.inert = state.flashcardFlipped;
    back.inert = !state.flashcardFlipped;
    if (hadFocus) (state.flashcardFlipped ? back : front).querySelector('[data-flip]').focus({ preventScroll: true });
  };
  $('fc-scene')?.addEventListener('click', (e) => {
    if (e.target.closest('#btn-fc-speak')) return;
    flipCard();
  });
  $('btn-fc-speak')?.addEventListener('click', (e) => {
    e.stopPropagation();
    speakStandalone(card.speak, `${state.charName} · Flashcard ${idx + 1}`);
  });
  $('btn-fc-prev')?.addEventListener('click', () => {
    state.flashcardIndex = (idx - 1 + cards.length) % cards.length;
    state.flashcardFlipped = false;
    renderStudySection();
  });
  $('btn-fc-next')?.addEventListener('click', () => {
    state.flashcardIndex = (idx + 1) % cards.length;
    state.flashcardFlipped = false;
    renderStudySection();
  });
  $('btn-fc-review')?.addEventListener('click', () => {
    const m = loadBookMastery(state.book.id);
    m.masteredCards = m.masteredCards.filter((id) => id !== card.id);
    saveBookMastery(state.book.id, m);
    state.flashcardIndex = (idx + 1) % cards.length;
    state.flashcardFlipped = false;
    renderStudySection();
  });
  $('btn-fc-know')?.addEventListener('click', () => {
    const m = loadBookMastery(state.book.id);
    if (!m.masteredCards.includes(card.id)) m.masteredCards.push(card.id);
    saveBookMastery(state.book.id, m);
    showToast('Carte maîtrisée', 1400);
    state.flashcardIndex = (idx + 1) % cards.length;
    state.flashcardFlipped = false;
    renderStudySection();
  });
}

function renderQuiz(container, allQuestions) {
  if (!allQuestions.length) {
    container.innerHTML = '<div class="study-card"><p>Quiz bientôt disponible pour ce livre.</p></div>';
    return;
  }
  const qs = state.quizState;
  const activePool = Array.isArray(qs.retryPool) && qs.retryPool.length
    ? qs.retryPool.map((origIdx) => ({ origIdx, q: allQuestions[origIdx] })).filter((x) => x.q)
    : allQuestions.map((q, origIdx) => ({ origIdx, q }));

  if (qs.index >= activePool.length) {
    const pct = Math.round((qs.score / activePool.length) * 100);
    if (!qs.retryPool) {
      const m = loadBookMastery(state.book.id);
      if (m.bestQuizPct === null || pct > m.bestQuizPct) {
        m.bestQuizPct = pct;
        saveBookMastery(state.book.id, m);
      }
    }
    const verdict = pct >= 85
      ? 'Bravo, tu connais très bien ce livre. Entraîne-toi maintenant à rédiger un plan de dissertation.'
      : pct >= 55
        ? 'Bonne base ! Revois tes erreurs et quelques flashcards pour consolider.'
        : 'Pas de panique. Écoute le résumé de Hana, puis revois tes erreurs juste en dessous.';
    const ringDash = Math.round((pct / 100) * 264);
    container.innerHTML = `
      <div class="study-card quiz-result-card">
        <div class="quiz-ring-wrap">
          <svg viewBox="0 0 100 100" class="quiz-ring-svg">
            <circle cx="50" cy="50" r="42" class="quiz-ring-bg"></circle>
            <circle cx="50" cy="50" r="42" class="quiz-ring-fg" style="stroke-dasharray:${ringDash} 264"></circle>
          </svg>
          <div class="quiz-ring-center">
            <div class="quiz-ring-pct">${pct}%</div>
            <div class="quiz-ring-sub">${qs.score}/${activePool.length}</div>
          </div>
        </div>
        <h2 style="margin:0 0 6px;font-family:var(--font-display);font-size:26px;">${pct >= 80 ? 'Très bien !' : 'Résultat du quiz'}</h2>
        ${qs.maxStreak >= 2 ? `<div class="quiz-streak-pill" style="margin:0 auto 10px;">🔥 Meilleure série : ${qs.maxStreak} bonnes réponses d’affilée</div>` : ''}
        <p style="max-width:460px;margin:0 auto 18px;">${escapeHtml(verdict)}</p>
        <div style="display:flex;gap:10px;justify-content:center;flex-wrap:wrap;">
          ${qs.wrongIndices.length ? `<button class="btn-pill primary" id="btn-quiz-retry-wrong">🎯 Revoir mes erreurs (${qs.wrongIndices.length})</button>` : ''}
          <button class="btn-pill ${qs.wrongIndices.length ? '' : 'primary'}" id="btn-quiz-restart">🔄 Recommencer tout le quiz</button>
        </div>
      </div>
    `;
    $('btn-quiz-retry-wrong')?.addEventListener('click', () => {
      state.quizState = createFreshQuizState([...qs.wrongIndices]);
      renderStudySection();
    });
    $('btn-quiz-restart')?.addEventListener('click', () => {
      state.quizState = createFreshQuizState();
      renderStudySection();
    });
    return;
  }

  const { origIdx, q } = activePool[qs.index];
  const progressPct = Math.round(((qs.index) / activePool.length) * 100);
  container.innerHTML = `
    <div class="study-card quiz-card-pro">
      <div class="quiz-progress-head">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <span class="study-tag" style="margin:0;">${qs.retryPool ? '🎯 RÉVISION ERREURS · ' : ''}QUESTION ${qs.index + 1} / ${activePool.length}</span>
          <span class="quiz-score-chip">Score : ${qs.score}</span>
          ${qs.streak >= 2 ? `<span class="quiz-streak-pill">🔥 Série ×${qs.streak}</span>` : ''}
        </div>
        <button class="speak-card-btn" id="btn-quiz-read">🔊 Lire</button>
      </div>
      <div class="fc-bar-track" style="margin:10px 0 14px;"><div class="fc-bar-fill" style="width:${progressPct}%"></div></div>
      <h3 style="font-size:16.5px;line-height:1.45;margin-bottom:6px;">${escapeHtml(q.question)}</h3>
      <div id="quiz-options">
        ${q.options.map((opt, oi) => `
          <button class="quiz-option" data-oi="${oi}">
            <span class="quiz-opt-letter">${String.fromCharCode(65 + oi)}</span>
            <span>${escapeHtml(opt)}</span>
          </button>
        `).join('')}
      </div>
      <div id="quiz-feedback" style="margin-top:14px;"></div>
    </div>
  `;

  $('btn-quiz-read').addEventListener('click', () => {
    speakStandalone(q.question, `${state.charName} · Question ${qs.index + 1}`);
  });

  container.querySelectorAll('.quiz-option').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (qs.answered) return;
      qs.answered = true;
      const chosen = Number(btn.dataset.oi);
      const ok = chosen === q.answer;
      if (ok) {
        qs.score++;
        qs.streak++;
        qs.maxStreak = Math.max(qs.maxStreak, qs.streak);
      } else {
        qs.streak = 0;
        if (!qs.wrongIndices.includes(origIdx)) qs.wrongIndices.push(origIdx);
      }

      container.querySelectorAll('.quiz-option').forEach((b, i) => {
        b.disabled = true;
        if (i === q.answer) b.classList.add('correct');
        else if (i === chosen) b.classList.add('wrong');
      });

      $('quiz-feedback').setAttribute('role', 'status');
      const fbText = ok
        ? `Bravo ! ${q.explanation}`
        : `Presque ! ${q.explanation}`;

      $('quiz-feedback').innerHTML = `
        <div class="quiz-fb-box ${ok ? 'ok' : 'ko'}">
          <strong>${ok ? '✅ Exact !' : '💡 Explication :'}</strong> ${escapeHtml(q.explanation)}
        </div>
        <button class="btn-pill primary" id="btn-quiz-next">${qs.index + 1 < activePool.length ? 'Question suivante →' : 'Voir mon résultat 🏆'}</button>
      `;

      speakStandalone(fbText, `${state.charName} · Correction`, ok ? 'happy' : 'surprised');

      $('btn-quiz-next').addEventListener('click', () => {
        qs.index++;
        qs.answered = false;
        renderStudySection();
      });
    });
  });
}

// ===== Chat & Voice Q&A with Hana =====
function initChatWelcome() {
  const box = $('chat-messages');
  const title = state.book?.title || 'ce livre';
  state.chatHistory = [];
  box.innerHTML = '';
  appendChatBubble(
    'hana',
    `Coucou, je suis ${state.charName} 🌸 Pose-moi une question sur « ${title} », au clavier ou au micro. Je peux résumer, expliquer un passage ou t’interroger.`,
    null,
    true
  );

  const chips = state.book?.id === 'le-dieu-du-carnage'
    ? [
        '🎯 Interroge-moi !',
        '⚡ Résume en 30s',
        '🤮 Pourquoi Annette vomit ?',
        '🐹 Symbole du hamster',
        '🎭 Tous les personnages',
        '📝 Plan d’examen',
      ]
    : (state.book?.chat_suggestions || [
        'Résume-moi ce livre simplement',
        'Quels sont les points importants pour un examen ?',
      ]);

  const suggBox = $('chat-suggestions');
  suggBox.innerHTML = chips.map((c) => `<button type="button" class="sugg-chip">${escapeHtml(c)}</button>`).join('');
  suggBox.querySelectorAll('.sugg-chip').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (window.innerWidth <= 920) $('chat-input')?.blur();
      sendChatMessage(btn.textContent);
    });
  });
}

function appendChatBubble(role, text, speakText = null, skipHistory = false) {
  if (!skipHistory && (role === 'user' || role === 'hana')) {
    state.chatHistory.push({ role, text });
    if (state.chatHistory.length > 16) {
      state.chatHistory = state.chatHistory.slice(-16);
    }
  }
  const box = $('chat-messages');
  const div = document.createElement('div');
  div.className = `chat-msg ${role}`;
  const formatted = escapeHtml(text)
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/\*(.+?)\*/g, '<em>$1</em>')
    .replace(/\n/g, '<br>');
  div.innerHTML = `
    <div class="chat-msg-head">
      <span>${role === 'hana' ? `🌸 ${escapeHtml(state.charName)}` : '👤 Toi'}</span>
      ${role === 'hana' ? `<button type="button" class="speak-card-btn" style="padding:2px 8px;font-size:11px;">🔊 Réécouter</button>` : ''}
    </div>
    <div>${formatted}</div>
  `;
  if (role === 'hana') {
    div.querySelector('.speak-card-btn')?.addEventListener('click', () => {
      speakStandalone(speakText || text.replace(/[*_]+/g, ''), `${state.charName} · Réponse`);
    });
  }
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
  requestAnimationFrame(() => { box.scrollTop = box.scrollHeight; });
}

function showChatTyping(show) {
  const existing = $('chat-typing-bubble');
  if (existing) existing.remove();
  if (!show) return;
  const box = $('chat-messages');
  if (!box) return;
  const div = document.createElement('div');
  div.id = 'chat-typing-bubble';
  div.className = 'chat-msg hana';
  div.innerHTML = `
    <div class="chat-msg-head"><span>🌸 ${escapeHtml(state.charName)}</span></div>
    <div class="chat-typing-dots" aria-label="Hana écrit"><span></span><span></span><span></span></div>
  `;
  box.appendChild(div);
  box.scrollTop = box.scrollHeight;
}

function setChatPending(pending) {
  state.chatPending = pending;
  $('btn-chat-send').disabled = pending;
  $('chat-suggestions').querySelectorAll('button').forEach((b) => { b.disabled = pending; });
}

async function sendChatMessage(rawText) {
  const msg = (rawText || '').trim();
  if (!msg || !state.book || state.chatPending) return;
  const askedBook = state.book;
  setChatPending(true);
  const input = $('chat-input');
  if (input) input.value = '';

  const historySnapshot = state.chatHistory.slice(-8);
  appendChatBubble('user', msg);
  showChatTyping(true);

  stage.setThinking(true);
  setStatus('Réfléchit…', 'listening');

  try {
    const seg = state.book.segments?.[state.currentIndex];
    const payload = JSON.stringify({
      book_id: state.book.id,
      message: msg,
      current_page: seg?.page || 1,
      current_text: seg?.text || '',
      char_name: state.charName,
      history: historySnapshot,
    });
    let resp = await fetch('/api/chat', {
      method: 'POST',
      headers: apiHeaders({ 'Content-Type': 'application/json' }),
      body: payload,
    });
    if (resp.status === 404 && state.book.is_private) {
      const rec = await PrivateBookVault.get(state.book.id);
      if (rec && await restorePrivateBookToServer(rec)) {
        resp = await fetch('/api/chat', {
          method: 'POST',
          headers: apiHeaders({ 'Content-Type': 'application/json' }),
          body: payload,
        });
      }
    }
    if (resp.status === 429) {
      const { detail } = await resp.json().catch(() => ({}));
      throw new Error(detail || 'Tu vas trop vite pour moi !', { cause: 'limit' });
    }
    if (!resp.ok) throw new Error(`Chat HTTP ${resp.status}`);
    const data = await resp.json();
    stage.setThinking(false);
    showChatTyping(false);
    if (state.book !== askedBook) return; // the user moved on to another book

    const reply = data.reply || 'Je n’ai pas bien compris, peux-tu reformuler ?';
    const spoken = data.spoken_reply || reply.replace(/[*_]+/g, '');
    appendChatBubble('hana', reply, spoken);
    setStatus('Parle…', 'speaking');
    speakStandalone(spoken, `${state.charName} · Discussion`, data.emotion || 'happy');
  } catch (err) {
    stage.setThinking(false);
    showChatTyping(false);
    setStatus('Prête à lire', 'idle');
    if (state.book === askedBook) {
      appendChatBubble('hana', err.cause === 'limit' ? err.message : 'Je n’arrive pas à joindre le serveur. Ta question est toujours dans le champ : réessaie dans un instant.', null, true);
      if (input && !input.value) input.value = msg;
    }
  } finally {
    setChatPending(false);
  }
}

// Speech Recognition (Microphone)
let recognition = null;
let isMicRecording = false;

function toggleMicrophone() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) {
    showToast('La dictée vocale n’est pas supportée par ce navigateur — écris ta question ci-dessous !', 3600);
    return;
  }

  if (isMicRecording && recognition) {
    recognition.stop();
    return;
  }

  stopAllSpeech();
  recognition = new SR();
  recognition.lang = 'fr-FR';
  recognition.interimResults = true;
  recognition.maxAlternatives = 1;

  const showLiveVoicePill = (visible, txt = 'Je t’écoute… parle-moi !') => {
    const pill = $('live-voice-pill');
    const lbl = $('live-voice-text');
    if (lbl) lbl.textContent = txt;
    if (pill) pill.classList.toggle('show', !!visible);
  };

  recognition.onstart = () => {
    isMicRecording = true;
    $('btn-mic')?.classList.add('recording');
    $('mob-btn-mic')?.classList.add('recording');
    stage.setListening(true);
    setStatus('Je t’écoute… 🎙️', 'listening');
    showLiveVoicePill(true, 'Je t’écoute… parle-moi !');
  };

  let finalTranscript = '';
  let heard = false;
  recognition.onresult = (e) => {
    let interim = '';
    for (let i = e.resultIndex; i < e.results.length; i++) {
      const tr = e.results[i][0].transcript;
      if (e.results[i].isFinal) finalTranscript += tr;
      else interim += tr;
    }
    const live = (finalTranscript || interim).trim();
    $('chat-input').value = live;
    if (live) {
      heard = true;
      showLiveVoicePill(true, `« ${live} »`);
    }
  };

  recognition.onerror = (e) => {
    showLiveVoicePill(false);
    const reasons = {
      'not-allowed': 'Autorise le micro dans les réglages de ton navigateur.',
      'no-speech': 'Je n’ai rien entendu. Réessaie en parlant plus près du micro.',
      'audio-capture': 'Aucun micro détecté.',
      network: 'La dictée vocale a besoin d’Internet.',
    };
    if (e.error !== 'aborted') showToast(reasons[e.error] || 'Le micro ne répond pas. Écris ta question.', 3600);
  };

  recognition.onend = () => {
    isMicRecording = false;
    $('btn-mic')?.classList.remove('recording');
    $('mob-btn-mic')?.classList.remove('recording');
    stage.setListening(false);
    setStatus('Prête à lire', 'idle');
    showLiveVoicePill(false);
    const q = $('chat-input').value.trim();
    if (heard && q) sendChatMessage(q); // never send a half-typed message by accident
  };

  recognition.start();
}

// ===== Voice Customization UI =====
const pitchLabel = (val) => (val === 0 ? 'Normale' : (val > 0 ? `+${val}, plus aiguë` : `${val}, plus grave`));

function syncVoiceControls() {
  const v = tts.settings;
  $('slider-rate').value = v.rate;
  $('val-rate').textContent = `${v.rate.toFixed(2)}×`;
  $('btn-speed-cycle').textContent = `${v.rate}×`;
  $('slider-pitch').value = v.pitchOffset;
  $('val-pitch').textContent = pitchLabel(v.pitchOffset);
  $('slider-volume').value = v.volume;
  $('val-volume').textContent = `${Math.round(v.volume * 100)}%`;
  $('chk-prosody').checked = v.dynamicProsody;
  $('chk-warmth').checked = v.studioWarmth;
  $('chk-cast-mode').checked = v.castMode;
  $('chk-stage-dir').checked = v.readStageDirections;
}

function renderVoiceStudio() {
  const grid = $('voice-grid');
  grid.innerHTML = VOICE_PRESETS.map((p) => `
    <button type="button" class="voice-card ${tts.settings.presetId === p.id ? 'active' : ''}" data-preset="${p.id}">
      <div class="voice-card-top">
        <div class="voice-card-title">${escapeHtml(p.label)}</div>
        ${p.badge ? `<span class="voice-badge">${escapeHtml(p.badge)}</span>` : ''}
      </div>
      <div class="voice-card-desc">${escapeHtml(p.desc)}</div>
    </button>
  `).join('');

  grid.querySelectorAll('.voice-card').forEach((card) => {
    card.addEventListener('click', () => {
      tts.updateSettings({ presetId: card.dataset.preset });
      renderVoiceStudio();
      showToast(`Voix activée : ${tts.getPreset().label}`);
    });
  });
}

function getRealTimePhase(hourFloat) {
  const h = ((hourFloat % 24) + 24) % 24;
  if (h >= 20.25 || h < 5.5) {
    return { theme: 'night', bodyClass: 'night', label: 'Nuit', icon: '🌙', brightness: (h >= 22 || h < 4) ? 0.88 : 0.94 };
  }
  if (h >= 16.75 && h < 20.25) {
    const t = (h - 16.75) / 3.5; // smoothly deepens across evening
    return { theme: 'sunset', bodyClass: 'sunset', label: 'Soir', icon: '🌇', brightness: Number((1.02 - t * 0.16).toFixed(2)) };
  }
  if (h >= 5.5 && h < 8.5) {
    return { theme: 'day', bodyClass: 'dawn', label: 'Aube', icon: '🌅', brightness: 0.96 };
  }
  if (h >= 12.5 && h < 16.75) {
    return { theme: 'day', bodyClass: 'afternoon', label: 'Après-midi', icon: '☀️', brightness: 1.03 };
  }
  return { theme: 'day', bodyClass: '', label: 'Matin', icon: '🌸', brightness: 1.0 };
}

function formatHourClock(hourFloat) {
  const totalMin = Math.round((((hourFloat % 24) + 24) % 24) * 60) % (24 * 60);
  const hh = String(Math.floor(totalMin / 60)).padStart(2, '0');
  const mm = String(totalMin % 60).padStart(2, '0');
  return `${hh}:${mm}`;
}

function applyRealTimeClock(previewHour = state.clockPreviewHour) {
  const now = new Date();
  const realHour = now.getHours() + now.getMinutes() / 60;
  const isPreview = typeof previewHour === 'number';
  const hourFloat = isPreview ? previewHour : realHour;
  const phase = getRealTimePhase(hourFloat);
  const clockStr = formatHourClock(hourFloat);

  document.body.classList.remove('dawn', 'afternoon', 'sunset', 'night');
  if (phase.bodyClass) document.body.classList.add(phase.bodyClass);
  document.documentElement.style.setProperty('--sky-brightness', String(phase.brightness));
  stage.setRealTimeAtmosphere(hourFloat);

  const autoBtn = $('scene-auto');
  if (autoBtn) {
    autoBtn.innerHTML = `${phase.icon} ${clockStr}<span class="scene-lbl"> · ${isPreview ? 'Aperçu' : phase.label}</span>`;
  }
  const mobClock = $('mob-clock-label');
  if (mobClock) {
    mobClock.textContent = `${phase.icon} ${clockStr}`;
  }
  const readout = $('fx-clock-readout');
  if (readout) {
    readout.textContent = isPreview
      ? `${phase.icon} Aperçu ${clockStr} · ${phase.label}`
      : `🕒 Heure réelle ${clockStr} · ${phase.label}`;
  }
  const slider = $('slider-clock-preview');
  if (slider && !isPreview && document.activeElement !== slider) {
    slider.value = String(Math.round(realHour * 2) / 2);
  }
}

function setSceneTheme(mode) {
  state.sceneTheme = mode;
  try { localStorage.setItem('hana_scene_mode_v2', mode); } catch {}
  document.querySelectorAll('[data-scene]').forEach((b) => {
    b.classList.toggle('active', b.dataset.scene === mode);
  });

  if (mode === 'auto') {
    applyRealTimeClock(state.clockPreviewHour);
    return;
  }

  state.clockPreviewHour = null;
  document.body.classList.remove('dawn', 'afternoon', 'sunset', 'night');
  document.documentElement.style.removeProperty('--sky-brightness');
  if (mode === 'sunset') document.body.classList.add('sunset');
  if (mode === 'night') document.body.classList.add('night');
  stage.setSceneTheme(mode);

  const autoBtn = $('scene-auto');
  if (autoBtn) autoBtn.innerHTML = '🕒<span class="scene-lbl"> Temps réel</span>';
  const mobClock = $('mob-clock-label');
  const mobLabels = { day: '🌸 Matin', sunset: '🌇 Soir', night: '🌙 Nuit' };
  if (mobClock) mobClock.textContent = mobLabels[mode] || '🌸 Matin';

  const readout = $('fx-clock-readout');
  if (readout) {
    const names = { day: '🌸 Matin (manuel)', sunset: '🌇 Soir (manuel)', night: '🌙 Nuit (manuel)' };
    readout.textContent = names[mode] || 'Mode manuel';
  }
}

function applyUiTheme(mode = state.uiTheme) {
  const isDark = mode !== 'light';
  state.uiTheme = isDark ? 'dark' : 'light';
  try { localStorage.setItem('hana_ui_theme_v1', state.uiTheme); } catch {}
  document.body.classList.toggle('luxe-dark', isDark);
  document.body.classList.toggle('luxe-light', !isDark);
  document.querySelectorAll('[data-ui-theme]').forEach((b) => {
    b.classList.toggle('active', b.dataset.uiTheme === state.uiTheme);
  });
}

// ===== Visual Effects & Personal Signature Studio =====
function savePrefs() {
  try {
    localStorage.setItem('hana_fx_v1', JSON.stringify(state.fx));
    localStorage.setItem('hana_sig_v1', JSON.stringify(state.signature));
  } catch {}
}

function applyEffects() {
  stage.setEffects({
    petals: !!state.fx.petals,
    sparkles: !!state.fx.sparkles,
    snow: !!state.fx.snow,
  });

  $('stage-sunbeams')?.classList.toggle('fx-off', !state.fx.sunbeams);
  $('stage-aura')?.classList.toggle('fx-off', !state.fx.aura);

  document.querySelectorAll('[data-fx]').forEach((btn) => {
    const key = btn.dataset.fx;
    const isOn = !!state.fx[key];
    btn.classList.toggle('on', isOn);
    const st = btn.querySelector('.fx-state');
    if (st) st.textContent = isOn ? 'ON' : 'OFF';
  });

  applySignature();
  savePrefs();
}

function applySignature() {
  const raw = (state.signature.text || '').trim();
  const visible = !!state.fx.signature && raw.length > 0;
  const style = state.signature.style || 'script';

  for (const [sealId, dispId] of [['stage-signature', 'sig-display-text'], ['mob-stage-signature', 'mob-sig-display-text']]) {
    const seal = $(sealId);
    const display = $(dispId);
    if (seal && display) {
      display.textContent = raw || '✦ Ma Signature';
      seal.classList.remove('style-script', 'style-hanko', 'style-minimal');
      seal.classList.add(`style-${style}`);
      seal.classList.toggle('hidden-sig', !visible);
    }
  }

  const coverSig = $('book-cover-sig');
  if (coverSig) {
    coverSig.textContent = raw;
    coverSig.style.display = visible ? '' : 'none';
  }

  const input = $('sig-input');
  if (input && document.activeElement !== input) {
    input.value = state.signature.text || '';
  }

  document.querySelectorAll('[data-sig-style]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.sigStyle === style);
  });

  savePrefs();
}

function setFxPopoverOpen(open, focusInput = false) {
  if (open) setMusicPopoverOpen(false);
  if (open && window.innerWidth <= 920 && document.body.classList.contains('mob-sheet-open')) {
    document.body.classList.remove('mob-sheet-open', 'mob-sheet-expanded');
    document.querySelectorAll('.mob-nav-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.mobTab === 'stage');
    });
    state.mobileActiveTab = 'stage';
    stage.setMobileSheetPeek(false);
  }
  state.fxOpen = !!open;
  $('fx-popover')?.classList.toggle('hidden', !state.fxOpen);
  $('btn-fx-toggle')?.classList.toggle('active', state.fxOpen);
  $('btn-fx-toggle')?.setAttribute('aria-expanded', String(state.fxOpen));
  $('btn-stage-fx')?.classList.toggle('active', state.fxOpen);
  $('mob-btn-fx')?.classList.toggle('active', state.fxOpen);
  if (state.fxOpen && focusInput) {
    setTimeout(() => {
      const inp = $('sig-input');
      if (inp) {
        inp.focus();
        inp.select();
      }
    }, 60);
  }
}

function setMusicPopoverOpen(open) {
  if (open) {
    state.fxOpen = false;
    $('fx-popover')?.classList.add('hidden');
    $('btn-fx-toggle')?.classList.remove('active');
    $('btn-fx-toggle')?.setAttribute('aria-expanded', 'false');
    $('btn-stage-fx')?.classList.remove('active');
    $('mob-btn-fx')?.classList.remove('active');
    if (window.innerWidth <= 920 && document.body.classList.contains('mob-sheet-open')) {
      document.body.classList.remove('mob-sheet-open', 'mob-sheet-expanded');
      document.querySelectorAll('.mob-nav-btn').forEach((b) => {
        b.classList.toggle('active', b.dataset.mobTab === 'stage');
      });
      state.mobileActiveTab = 'stage';
      stage.setMobileSheetPeek(false);
    }
  }
  state.musicOpen = !!open;
  $('music-popover')?.classList.toggle('hidden', !state.musicOpen);
  $('btn-ambient')?.setAttribute('aria-expanded', String(state.musicOpen));
}

// ===== Phone / iPad Wi-Fi QR Code Modal =====
async function openPhoneModal() {
  const modal = $('phone-modal');
  const qrFrame = $('qr-frame');
  const urlEl = $('lan-url-text');
  if (!modal) return;

  setFxPopoverOpen(false);
  modal.classList.remove('hidden');
  $('btn-close-phone-modal').focus();
  qrFrame.innerHTML = '<div class="spinner"></div>';
  urlEl.textContent = 'Préparation de l’adresse…';

  let url = window.location.origin;
  const isLocalHost = ['localhost', '127.0.0.1', '0.0.0.0'].includes(window.location.hostname);
  modal.classList.toggle('is-hosted', !isLocalHost);
  if (isLocalHost) {
    try {
      const res = await fetch('/api/network-info');
      if (res.ok) {
        const info = await res.json();
        if (info.lan_url) url = info.lan_url;
      }
    } catch {}
  }

  state.lanUrl = url;
  urlEl.textContent = url;

  if (typeof window.qrcode === 'function') {
    try {
      const qr = window.qrcode(0, 'M');
      qr.addData(url);
      qr.make();
      qrFrame.innerHTML = qr.createSvgTag({ cellSize: 6, margin: 4, scalable: true });
    } catch {
      qrFrame.innerHTML = `<div style="font-size:12px;color:var(--ink-muted);padding:12px;">Tape l’adresse ci-dessous sur ton téléphone</div>`;
    }
  } else {
    qrFrame.innerHTML = `<div style="font-size:12px;color:var(--ink-muted);padding:12px;">Tape l’adresse ci-dessous sur ton téléphone</div>`;
  }
}

function closePhoneModal() {
  const modal = $('phone-modal');
  if (!modal || modal.classList.contains('hidden')) return;
  modal.classList.add('hidden');
  $('btn-phone-modal')?.focus();
}

// ===== Native Full-Screen Mobile 5-Tab Sheet Controller =====
const MOB_SHEET_TITLES = {
  reader: 'Livre en direct',
  study: 'Résumé & Examens',
  chat: 'Parler à Hana',
  studio: 'Voix & Livres',
};

function openMobileTab(mobTab) {
  state.mobileActiveTab = mobTab;
  document.body.classList.remove('mob-zen');
  setFxPopoverOpen(false);
  setMusicPopoverOpen(false);
  if (mobTab === 'stage' || mobTab !== 'chat') {
    const ae = document.activeElement;
    if (ae && /^(INPUT|TEXTAREA|SELECT)$/.test(ae.tagName)) ae.blur();
  }

  document.querySelectorAll('.mob-nav-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.mobTab === mobTab);
  });

  if (mobTab === 'stage') {
    document.body.classList.remove('mob-sheet-open', 'mob-sheet-expanded');
    stage.setMobileSheetPeek(false);
    return;
  }

  switchTab(mobTab);
  const titleEl = $('mob-sheet-title');
  if (titleEl) {
    titleEl.textContent = (mobTab === 'reader' && state.book?.title)
      ? state.book.title
      : (MOB_SHEET_TITLES[mobTab] || 'Hana');
  }
  document.body.classList.add('mob-sheet-open');
  stage.setMobileSheetPeek(true);
  if (mobTab === 'chat') {
    requestAnimationFrame(() => {
      const box = $('chat-messages');
      if (box) box.scrollTop = box.scrollHeight;
    });
  }
}

// ===== Tab & View Switchers =====
function switchTab(tabName) {
  document.querySelectorAll('.tab-btn').forEach((b) => {
    const isActive = b.dataset.tab === tabName;
    b.classList.toggle('active', isActive);
    b.setAttribute('aria-selected', String(isActive));
    b.tabIndex = isActive ? 0 : -1;
  });
  document.querySelectorAll('.tab-panel').forEach((p) => p.classList.toggle('active', p.id === `panel-${tabName}`));
}

function navigateTab(tabName) {
  if (window.innerWidth <= 920) {
    openMobileTab(tabName);
  } else {
    switchTab(tabName);
  }
}

function setReaderView(mode) {
  state.viewMode = mode;
  document.querySelectorAll('[data-view]').forEach((b) => b.classList.toggle('active', b.dataset.view === mode));
  const textPane = $('book-scroll');
  const pdfPane = $('pdf-pane');

  if (mode === 'text') {
    textPane.style.display = 'block';
    pdfPane.classList.add('hidden');
    pdfPane.classList.remove('full-width');
  } else if (mode === 'split') {
    textPane.style.display = 'block';
    pdfPane.classList.remove('hidden', 'full-width');
    syncPdfToSegment(state.currentIndex);
  } else {
    textPane.style.display = 'none';
    pdfPane.classList.remove('hidden');
    pdfPane.classList.add('full-width');
    syncPdfToSegment(state.currentIndex);
  }
}

// ===== PDF Book Upload (with Automatic Browser OCR Fallback for Scanned PDFs!) =====
let _tesseractLoader = null;
function loadTesseractJs() {
  if (window.Tesseract) return Promise.resolve(window.Tesseract);
  if (!_tesseractLoader) {
    _tesseractLoader = new Promise((resolve, reject) => {
      const s = document.createElement('script');
      s.src = 'https://cdn.jsdelivr.net/npm/tesseract.js@5/dist/tesseract.min.js';
      s.async = true;
      s.onload = () => (window.Tesseract ? resolve(window.Tesseract) : reject(new Error('Tesseract.js introuvable')));
      s.onerror = () => reject(new Error('Impossible de charger le moteur OCR'));
      document.head.appendChild(s);
    });
  }
  return _tesseractLoader;
}

async function runClientSidePdfOcr(bookId, numPages, statusEl) {
  statusEl.textContent = '🔍 PDF scanné détecté ! Chargement de la lecture optique (OCR français)…';
  const Tesseract = await loadTesseractJs();
  const worker = await Tesseract.createWorker('fra');
  const pages = [];
  try {
    for (let p = 0; p < numPages; p++) {
      statusEl.textContent = `🔍 Lecture optique (OCR) en cours : page ${p + 1} / ${numPages}…`;
      const imgUrl = `/api/pdf/${encodeURIComponent(bookId)}/page/${p}?side=full&cid=${encodeURIComponent(CLIENT_ID)}`;
      const { data: { text } } = await worker.recognize(imgUrl);
      if (text && text.trim()) {
        pages.push({ page: p, text: text.trim() });
      }
    }
  } finally {
    await worker.terminate();
  }

  statusEl.textContent = '✨ Finalisation du livre et création du résumé…';
  const res = await fetch(`/api/books/${encodeURIComponent(bookId)}/ocr-pages`, {
    method: 'POST',
    headers: apiHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify({ pages }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || `Erreur OCR HTTP ${res.status}`);
  }
  return await res.json();
}

const IMPORT_TYPES = /\.(pdf|epub|mobi|fb2|txt|md)$/i;

async function handleFileImport(file) {
  if (!file) return;
  if (!IMPORT_TYPES.test(file.name) && file.type !== 'application/pdf') {
    showToast('Choisis un PDF, un EPUB, un MOBI, un FB2 ou un fichier texte.', 4000);
    return;
  }
  if (file.size > 35 * 1024 * 1024) {
    showToast(`Ce fichier fait ${Math.round(file.size / 1048576)} Mo : la limite est de 35 Mo.`, 4500);
    return;
  }
  const statusEl = $('upload-status');
  statusEl.textContent = `Lecture de « ${file.name} » en cours…`;

  const formData = new FormData();
  formData.append('file', file);

  try {
    const res = await fetch('/api/books/upload', {
      method: 'POST',
      headers: apiHeaders(),
      body: formData,
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      throw new Error(err.detail || `Erreur HTTP ${res.status}`);
    }
    let data = await res.json();

    if (data.needs_client_ocr) {
      data = await runClientSidePdfOcr(data.id, data.ocr_pages || data.num_pages || 1, statusEl);
    }

    // Keep a copy in this browser: the hosted server forgets uploads when it restarts
    let savedLocally = false;
    try {
      const fullRes = await fetch(`/api/books/${encodeURIComponent(data.id)}?include_corpus=1`, {
        headers: apiHeaders(),
      });
      if (fullRes.ok) {
        const fullBookData = await fullRes.json();
        savedLocally = !!await PrivateBookVault.put({
          id: data.id,
          bookData: fullBookData,
          pdfBlob: file,
          fileName: file.name,
          updatedAt: Date.now(),
        });
      }
    } catch {}

    statusEl.textContent = savedLocally
      ? `« ${data.title} » est prêt : ${data.num_pages} pages, ${data.num_segments} passages.${data.read_pages < data.num_pages ? ` Document très long : la lecture s’arrête à la page ${data.read_pages}.` : ''}`
      : `« ${data.title} » est prêt, mais ce navigateur n’a pas pu en garder une copie. Garde ton fichier pour le réimporter plus tard.`;
    showToast(`« ${data.title} » ajouté à ta bibliothèque`, 3000);
    await loadBookList();
    await openBook(data.id);
    if (window.innerWidth <= 920) {
      openMobileTab('reader');
    } else {
      switchTab('reader');
    }
    writeStudyWithAi();
  } catch (err) {
    statusEl.textContent = `❌ ${err.message}`;
    showToast(`Erreur d’import : ${err.message}`, 4500);
  }
}

// ===== Wire All Event Listeners =====
function bindUI() {
  // Desktop Tabs
  const tabBtns = Array.from(document.querySelectorAll('.tab-btn'));
  tabBtns.forEach((btn, i) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
    btn.addEventListener('keydown', (e) => {
      const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabBtns.length - 1 }[e.key];
      if (next === undefined) return;
      e.preventDefault();
      const target = tabBtns[(next + tabBtns.length) % tabBtns.length];
      switchTab(target.dataset.tab);
      target.focus();
    });
  });

  // Read from a passage (one listener for the whole book); selecting text must not start the voice
  $('book-content').addEventListener('click', (e) => {
    const seg = e.target.closest('.segment-item');
    if (!seg || (!e.target.closest('button') && String(window.getSelection()).trim())) return;
    startReadingFrom(Number(seg.dataset.idx));
  });

  // Expose the visual on/off state of toggle buttons to assistive tech
  const syncPressed = (el) => el.setAttribute('aria-pressed', String(el.classList.contains('active') || el.classList.contains('on')));
  const pressedObserver = new MutationObserver((muts) => muts.forEach((m) => syncPressed(m.target)));
  document.querySelectorAll('[data-fx], [data-view], [data-cam], [data-scene], [data-model], [data-sig-style], [data-ui-theme], .subpill, #btn-cinema, #btn-autoscroll, #btn-sub-toggle').forEach((el) => {
    syncPressed(el);
    pressedObserver.observe(el, { attributes: true, attributeFilter: ['class'] });
  });

  // Mobile 5-Tab Floating Glass Dock
  document.querySelectorAll('.mob-nav-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const target = btn.dataset.mobTab;
      if (target !== 'stage' && state.mobileActiveTab === target && document.body.classList.contains('mob-sheet-open')) {
        openMobileTab('stage');
      } else {
        openMobileTab(target);
      }
    });
  });

  // Mobile Sheet Backdrop, Close, Expand & Swipe-down Gesture
  $('mob-sheet-backdrop')?.addEventListener('click', () => openMobileTab('stage'));
  $('btn-mob-sheet-close')?.addEventListener('click', () => openMobileTab('stage'));
  $('btn-mob-sheet-expand')?.addEventListener('click', (e) => {
    e.stopPropagation();
    document.body.classList.toggle('mob-sheet-expanded');
  });
  let sheetTouchY = 0;
  $('mob-sheet-bar')?.addEventListener('touchstart', (e) => {
    sheetTouchY = e.touches[0]?.clientY || 0;
  }, { passive: true });
  $('mob-sheet-bar')?.addEventListener('touchend', (e) => {
    const endY = e.changedTouches[0]?.clientY || 0;
    const dy = endY - sheetTouchY;
    if (dy > 48) {
      openMobileTab('stage');
    } else if (dy < -42) {
      document.body.classList.add('mob-sheet-expanded');
    }
  }, { passive: true });

  // Character switcher (synced across Desktop HUD & Style Popover!)
  const modelBtns = Array.from(document.querySelectorAll('[data-model]'));
  const selectCharacterBtn = (btn) => {
    const chosenUrl = btn.dataset.model;
    modelBtns.forEach((b) => b.classList.toggle('active', b.dataset.model === chosenUrl));
    state.charName = btn.dataset.charName || 'Hana';
    const mobChar = $('mob-char-label');
    if (mobChar) mobChar.textContent = state.charName;
    try { localStorage.setItem('hana_character_v1', chosenUrl); } catch {}
    stage.loadModel(chosenUrl);
  };
  modelBtns.forEach((btn) => {
    btn.addEventListener('click', () => selectCharacterBtn(btn));
  });

  $('mob-btn-char')?.addEventListener('click', () => {
    const curIdx = modelBtns.findIndex((b) => b.classList.contains('active'));
    const nextBtn = modelBtns[(curIdx + 1) % modelBtns.length];
    if (nextBtn) selectCharacterBtn(nextBtn);
  });

  // Anime tsundere scold ("Hé ! Arrête et concentre-toi !") + shockwave ring + manga bubble when touching Hana!
  const spawnTapBurst = (clientX, clientY) => {
    const layer = $('tap-fx-layer');
    if (!layer) return;
    const rect = layer.getBoundingClientRect();
    const x0 = clientX - rect.left;
    const y0 = clientY - rect.top;

    // Expanding glowing anime energy ring right under your finger
    const ring = document.createElement('span');
    ring.className = 'tap-fx-ring';
    ring.style.setProperty('--rx', `${Math.round(x0 - 31)}px`);
    ring.style.setProperty('--ry', `${Math.round(y0 - 31)}px`);
    layer.appendChild(ring);
    setTimeout(() => ring.remove(), 600);

    const glyphs = ['💢', '✦', '🌸', '!', '✨', '💢', '🌸', '✧'];
    const colors = ['#FF5A79', '#FFE49E', '#FFB6CE', '#FF7690', '#FFFFFF', '#FF4D6D', '#FFD0DC', '#FFF0B8'];
    for (let i = 0; i < 8; i++) {
      const p = document.createElement('span');
      p.className = 'tap-fx-particle';
      p.textContent = glyphs[i % glyphs.length];
      const angle = (-Math.PI / 2) + ((i - 3.5) * 0.34) + (Math.random() - 0.5) * 0.22;
      const dist = 56 + Math.random() * 64;
      const dx = Math.cos(angle) * dist;
      const dy = Math.sin(angle) * dist - 18;
      const rot = (Math.random() - 0.5) * 84;
      const dur = 760 + Math.round(Math.random() * 280);
      p.style.color = colors[i % colors.length];
      p.style.fontSize = `${14 + Math.round(Math.random() * 8)}px`;
      p.style.setProperty('--x0', `${Math.round(x0 - 8)}px`);
      p.style.setProperty('--y0', `${Math.round(y0 - 8)}px`);
      p.style.setProperty('--dx', `${Math.round(dx)}px`);
      p.style.setProperty('--dy', `${Math.round(dy)}px`);
      p.style.setProperty('--rot', `${Math.round(rot)}deg`);
      p.style.setProperty('--dur', `${dur}ms`);
      layer.appendChild(p);
      setTimeout(() => p.remove(), dur + 40);
    }
  };

  let pokeBubbleTimer = null;
  let pokeScoldTimer = null;
  const triggerHanaPokeScold = (clientX, clientY) => {
    const idx = state.pokeCount % POKE_SCOLD_LINES.length;
    const line = POKE_SCOLD_LINES[idx];
    state.pokeCount++;

    // 1. Instant 3D scolding animation + expanding shockwave + comic particles
    stage.triggerScoldReaction(idx);
    spawnTapBurst(clientX, clientY);

    const vp = $('stage-viewport');
    vp?.classList.add('is-scolding');
    clearTimeout(pokeScoldTimer);
    pokeScoldTimer = setTimeout(() => vp?.classList.remove('is-scolding'), 2500);

    // 2. Instant floating manga speech bubble above Hana
    const bubble = $('hana-poke-bubble');
    if (bubble) {
      bubble.textContent = line.bubble;
      bubble.classList.remove('show');
      void bubble.offsetWidth; // crisp re-pop bounce on repeat taps
      bubble.classList.add('show');
      clearTimeout(pokeBubbleTimer);
      pokeBubbleTimer = setTimeout(() => bubble.classList.remove('show'), 3400);
    }

    // 3. Instant voiced tsundere line ("Hé ! Arrête et concentre-toi !") with gentle cooldown
    const now = Date.now();
    if (now - state.lastPokeAt >= 1500) {
      state.lastPokeAt = now;
      const wasReading = state.isReadingBook && tts.playing && !tts.paused;
      state.resumeBookAfterPoke = wasReading ? state.currentIndex : null;
      state.isReadingBook = false;
      state.isPlayingSummary = false;
      state.summaryQueue = [];
      updatePlayButtonUI();
      tts.speak(line.voice, {
        isBookLine: false,
        isNarration: true,
        isPokeScold: true,
        speakerLabel: `${state.charName} · Concentre-toi !`,
        displayText: line.bubble,
      });
      stage.setEmotion('angry', 0.72);
      // Warm up the NEXT scold line quietly so repeat pokes are also instant!
      const nextLine = POKE_SCOLD_LINES[state.pokeCount % POKE_SCOLD_LINES.length];
      tts.prefetch(nextLine.voice, null, true);
    }
  };

  let downX = 0;
  let downY = 0;
  $('vrm-canvas').addEventListener('pointerdown', (e) => {
    downX = e.clientX;
    downY = e.clientY;
  });
  $('vrm-canvas').addEventListener('pointerup', (e) => {
    if (Math.hypot(e.clientX - downX, e.clientY - downY) < 8) {
      if (document.body.classList.contains('mob-zen')) {
        document.body.classList.remove('mob-zen');
        return;
      }
      triggerHanaPokeScold(e.clientX, e.clientY);
    }
  });

  // Custom .vrm upload
  $('vrm-file-input').addEventListener('change', (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    const url = URL.createObjectURL(file);
    state.charName = file.name.replace(/\.vrm$/i, '');
    const mobChar = $('mob-char-label');
    if (mobChar) mobChar.textContent = state.charName;
    document.querySelectorAll('[data-model]').forEach((b) => b.classList.remove('active'));
    stage.loadModel(url);
  });

  // Camera presets
  document.querySelectorAll('[data-cam]').forEach((btn) => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('[data-cam]').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      stage.setCameraPreset(btn.dataset.cam, true);
    });
  });

  // 3 Anime Scenery atmospheres + Real-Time Clock
  document.querySelectorAll('[data-scene]').forEach((btn) => {
    btn.addEventListener('click', () => setSceneTheme(btn.dataset.scene));
  });

  // Visual Effects, 24h Clock & Personal Signature Studio Popover
  const toggleFxStudio = (e) => {
    e.stopPropagation();
    setFxPopoverOpen(!state.fxOpen);
  };
  $('btn-fx-toggle')?.addEventListener('click', toggleFxStudio);
  $('btn-stage-fx')?.addEventListener('click', toggleFxStudio);
  $('mob-btn-fx')?.addEventListener('click', toggleFxStudio);
  $('mob-status-pill')?.addEventListener('click', toggleFxStudio);
  $('btn-fx-close')?.addEventListener('click', () => setFxPopoverOpen(false));

  const openSigEditor = (e) => {
    e.stopPropagation();
    setFxPopoverOpen(true, true);
  };
  $('stage-signature')?.addEventListener('click', openSigEditor);
  $('mob-stage-signature')?.addEventListener('click', openSigEditor);

  document.querySelectorAll('[data-fx]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const key = btn.dataset.fx;
      state.fx[key] = !state.fx[key];
      applyEffects();
      const labels = {
        petals: 'Pétales de sakura',
        sparkles: 'Étoiles magiques',
        snow: 'Neige douce',
        sunbeams: 'Rayons de soleil',
        aura: 'Halo lumineux',
        signature: 'Signature personnelle',
      };
      showToast(`${labels[key] || key} : ${state.fx[key] ? 'activé ✨' : 'désactivé'}`, 1800);
    });
  });

  $('sig-input')?.addEventListener('input', (e) => {
    state.signature.text = e.target.value;
    if (!state.fx.signature && e.target.value.trim()) {
      state.fx.signature = true;
      applyEffects();
    } else {
      applySignature();
    }
  });

  document.querySelectorAll('[data-sig-style]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.signature.style = btn.dataset.sigStyle;
      if (!state.fx.signature) {
        state.fx.signature = true;
        applyEffects();
      } else {
        applySignature();
      }
    });
  });

  document.addEventListener('click', (e) => {
    if (state.fxOpen) {
      const pop = $('fx-popover');
      if (pop && !pop.contains(e.target) && !e.target.closest('#btn-fx-toggle, #btn-stage-fx, #stage-signature, #mob-btn-fx, #mob-status-pill, #mob-stage-signature')) {
        setFxPopoverOpen(false);
      }
    }
    if (state.musicOpen) {
      const mpop = $('music-popover');
      if (mpop && !mpop.contains(e.target) && !e.target.closest('#btn-ambient, #mob-btn-lofi')) {
        setMusicPopoverOpen(false);
      }
    }
  });

  // Mobile Zen Pure Wallpaper Mode
  $('mob-btn-zen')?.addEventListener('click', () => {
    setFxPopoverOpen(false);
    setMusicPopoverOpen(false);
    document.body.classList.add('mob-zen');
  });
  $('mob-btn-zen-exit')?.addEventListener('click', () => {
    document.body.classList.remove('mob-zen');
  });

  // Phone QR Code modal
  $('btn-phone-modal')?.addEventListener('click', openPhoneModal);
  $('btn-close-phone-modal')?.addEventListener('click', closePhoneModal);
  $('phone-modal')?.addEventListener('click', (e) => {
    if (e.target === $('phone-modal')) closePhoneModal();
  });
  $('btn-copy-lan')?.addEventListener('click', async () => {
    const text = state.lanUrl || $('lan-url-text')?.textContent || '';
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      showToast('Adresse copiée ! Colle-la sur ton téléphone 📱');
    } catch {
      showToast(`Adresse : ${text}`, 3500);
    }
  });

  // Cinema Mode toggle (Desktop)
  $('btn-cinema').addEventListener('click', () => {
    state.cinemaMode = !state.cinemaMode;
    $('app-shell').classList.toggle('cinema-mode', state.cinemaMode);
    $('btn-cinema').classList.toggle('active', state.cinemaMode);
  });

  // Luxury Dark / Editorial Light Theme Switcher (independent of Hana's real-time 3D sky!)
  $('btn-theme-toggle')?.addEventListener('click', () => {
    applyUiTheme(state.uiTheme === 'dark' ? 'light' : 'dark');
    showToast(state.uiTheme === 'dark' ? 'Thème sombre' : 'Thème clair', 1800);
  });
  document.querySelectorAll('[data-ui-theme]').forEach((btn) => {
    btn.addEventListener('click', () => {
      applyUiTheme(btn.dataset.uiTheme);
    });
  });

  // Multi-Track Luxury Anime Music Studio (4 Studio Tracks + Volume Slider — works on iPhone even in Silent Mode!)
  const syncMusicUI = (isOn = ambientAudio.enabled, err = null) => {
    const cur = ambientAudio.getCurrentTrack();
    $('btn-ambient')?.classList.toggle('active', isOn);
    const ambLbl = $('btn-ambient-label');
    if (ambLbl) {
      ambLbl.textContent = isOn ? cur.name.split(' ')[0] : 'Musique';
    }
    $('mob-btn-lofi')?.classList.toggle('active', isOn);
    $('stage-viewport')?.classList.toggle('is-lofi', isOn);
    stage.setMusicMode(isOn);

    const toggleBtn = $('btn-music-play-toggle');
    if (toggleBtn) {
      toggleBtn.textContent = isOn ? '⏸ Pause' : '▶ Lancer';
      toggleBtn.classList.toggle('playing', isOn);
    }

    document.querySelectorAll('.music-track-item').forEach((el) => {
      const isSelected = el.dataset.trackId === cur.id;
      el.classList.toggle('active', isSelected);
      el.classList.toggle('playing', isSelected && isOn);
    });

    if (err) {
      showToast('Appuie sur une piste pour lancer la musique 🎵', 2800);
    }
  };

  const renderMusicStudio = () => {
    const list = $('music-track-list');
    if (!list) return;
    const cur = ambientAudio.getCurrentTrack();
    list.innerHTML = MUSIC_TRACKS.map((t) => `
      <button type="button" class="music-track-item ${t.id === cur.id ? 'active' : ''} ${t.id === cur.id && ambientAudio.enabled ? 'playing' : ''}" data-track-id="${escapeHtml(t.id)}">
        <span class="music-track-ico">${t.icon}</span>
        <span class="music-track-meta">
          <span class="music-track-name">${escapeHtml(t.name)}</span>
          <span class="music-track-sub">${escapeHtml(t.subtitle)}</span>
        </span>
        <span class="music-track-right">
          <span class="music-eq-bars" aria-hidden="true"><i></i><i></i><i></i></span>
          <span class="music-bpm">${t.bpm} BPM</span>
        </span>
      </button>
    `).join('');

    list.querySelectorAll('.music-track-item').forEach((btn) => {
      btn.addEventListener('click', () => {
        const tid = btn.dataset.trackId;
        const alreadyPlayingThis = ambientAudio.enabled && ambientAudio.trackId === tid;
        if (alreadyPlayingThis) {
          ambientAudio.stop();
          syncMusicUI(false);
          showToast('Musique mise en pause');
        } else {
          ambientAudio.selectTrack(tid, true, syncMusicUI);
          syncMusicUI(true);
          const tr = ambientAudio.getCurrentTrack();
          showToast(`${tr.icon} ${tr.name} activée ✨`, 2000);
        }
      });
    });

    const volSlider = $('slider-music-vol');
    const volVal = $('val-music-vol');
    if (volSlider) volSlider.value = ambientAudio.baseVolume.toFixed(2);
    if (volVal) volVal.textContent = `${Math.round(ambientAudio.baseVolume * 100)}%`;
  };

  renderMusicStudio();

  const toggleMusicPopover = (e) => {
    e.stopPropagation();
    setMusicPopoverOpen(!state.musicOpen);
  };
  $('btn-ambient')?.addEventListener('click', toggleMusicPopover);
  $('mob-btn-lofi')?.addEventListener('click', toggleMusicPopover);
  $('btn-music-close')?.addEventListener('click', () => setMusicPopoverOpen(false));
  $('btn-music-play-toggle')?.addEventListener('click', () => {
    const turningOn = ambientAudio.toggle(syncMusicUI);
    syncMusicUI(turningOn);
    const cur = ambientAudio.getCurrentTrack();
    showToast(turningOn ? `${cur.icon} ${cur.name} activée ✨` : 'Musique mise en pause');
  });
  $('slider-music-vol')?.addEventListener('input', (e) => {
    const v = Number(e.target.value);
    ambientAudio.setVolume(v);
    if ($('val-music-vol')) $('val-music-vol').textContent = `${Math.round(v * 100)}%`;
  });

  // Playback buttons (Desktop + Mobile Floating Capsule)
  $('btn-play').addEventListener('click', togglePlayPause);
  $('btn-prev').addEventListener('click', () => readPrevious());
  $('btn-next').addEventListener('click', () => startReadingFrom(state.currentIndex + 1));
  $('btn-stop').addEventListener('click', stopAllSpeech);

  $('mob-btn-play')?.addEventListener('click', togglePlayPause);
  $('mob-btn-prev')?.addEventListener('click', () => readPrevious());
  $('mob-btn-next')?.addEventListener('click', () => startReadingFrom(state.currentIndex + 1));
  $('mob-btn-mic')?.addEventListener('click', toggleMicrophone);
  $('mob-btn-summary')?.addEventListener('click', startFullAudioSummary);

  // Keyboard shortcuts (Space = Play/Pause, Left/Right = Prev/Next line, Escape = close overlays)
  window.addEventListener('keydown', (e) => {
    if (e.code === 'Escape') {
      if (state.fxOpen) $('btn-fx-toggle')?.focus();
      if (state.musicOpen) $('btn-ambient')?.focus();
      setFxPopoverOpen(false);
      setMusicPopoverOpen(false);
      closePhoneModal();
      document.body.classList.remove('mob-zen');
      return;
    }
    const modal = $('phone-modal');
    if (!modal.classList.contains('hidden')) {
      if (e.key === 'Tab') {
        const items = modal.querySelectorAll('button');
        const edge = e.shiftKey ? items[0] : items[items.length - 1];
        if (document.activeElement === edge || !modal.contains(document.activeElement)) {
          e.preventDefault();
          (e.shiftKey ? items[items.length - 1] : items[0]).focus();
        }
      }
      return;
    }
    // Leave browser shortcuts (Alt+←) and focused controls alone
    if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.target?.closest?.('input, textarea, select')) return;
    if (e.code === 'Space' && e.target?.closest?.('button, a, summary, label, [role="button"]')) return;
    if (e.code === 'Space') {
      e.preventDefault();
      togglePlayPause();
    } else if (e.code === 'ArrowRight') {
      startReadingFrom(state.currentIndex + 1);
    } else if (e.code === 'ArrowLeft') {
      readPrevious();
    }
  });

  // Scrubber (Desktop + Mobile hairline bar)
  const onScrub = (e) => {
    const idx = Number(e.target.value);
    state.currentIndex = idx;
    updateProgressUI(idx);
    syncPdfToSegment(idx);
    if (state.isReadingBook) {
      startReadingFrom(idx);
    } else {
      highlightActiveSegment(idx, []);
    }
  };
  // While dragging, show where the thumb would land
  const previewScrub = (e) => {
    const segs = state.book?.segments || [];
    const seg = segs[Number(e.target.value)];
    if (!seg) return;
    $('current-phase-label').textContent = `Page ${seg.page}${seg.phase ? ' · ' + seg.phase : ''}`;
    $('mob-page-badge').textContent = `p. ${seg.page}`;
    e.target.setAttribute('aria-valuetext', `Page ${seg.page}`);
  };
  $('book-scrubber').addEventListener('input', previewScrub);
  $('mob-scrubber').addEventListener('input', previewScrub);
  $('book-scrubber').addEventListener('change', onScrub);
  $('mob-scrubber')?.addEventListener('change', onScrub);

  // Speed quick cycle (Desktop + Mobile Capsule)
  const cycleSpeed = () => {
    const cur = tts.settings.rate;
    const nextIdx = (SPEED_STEPS.findIndex((s) => Math.abs(s - cur) < 0.04) + 1) % SPEED_STEPS.length;
    const nextRate = SPEED_STEPS[nextIdx];
    tts.updateSettings({ rate: nextRate });
    $('slider-rate').value = nextRate;
    $('val-rate').textContent = `${nextRate.toFixed(2)}×`;
    $('btn-speed-cycle').textContent = `${nextRate}×`;
    if ($('mob-btn-speed')) $('mob-btn-speed').textContent = `${nextRate}×`;
    showToast(`Vitesse : ${nextRate}×`);
  };
  $('btn-speed-cycle').addEventListener('click', cycleSpeed);
  $('mob-btn-speed')?.addEventListener('click', cycleSpeed);

  // Subtitles controls
  const toggleSubs = () => {
    state.subtitlesVisible = !state.subtitlesVisible;
    $('subtitle-overlay').classList.toggle('hidden-sub', !state.subtitlesVisible);
    $('btn-sub-toggle').classList.toggle('active', state.subtitlesVisible);
  };
  $('btn-sub-toggle').addEventListener('click', toggleSubs);
  $('btn-sub-hide').addEventListener('click', toggleSubs);

  const sizes = ['sm', 'md', 'lg'];
  const updateSubSize = (delta) => {
    const cur = sizes.indexOf(state.subSize);
    state.subSize = sizes[Math.max(0, Math.min(2, cur + delta))];
    const el = $('subtitle-text');
    el.classList.remove('size-sm', 'size-lg');
    if (state.subSize === 'sm') el.classList.add('size-sm');
    if (state.subSize === 'lg') el.classList.add('size-lg');
  };
  $('btn-sub-smaller').addEventListener('click', () => updateSubSize(-1));
  $('btn-sub-larger').addEventListener('click', () => updateSubSize(1));

  // Quick shortcuts
  $('btn-open-voice').addEventListener('click', () => navigateTab('studio'));
  $('btn-quick-upload').addEventListener('click', () => {
    navigateTab('studio');
    setTimeout(() => $('pdf-upload-input').click(), 120);
  });
  $('btn-quick-summary-audio').addEventListener('click', startFullAudioSummary);

  // Book select
  $('book-select').addEventListener('change', (e) => openBook(e.target.value));

  // Reader view mode
  document.querySelectorAll('[data-view]').forEach((btn) => {
    btn.addEventListener('click', () => setReaderView(btn.dataset.view));
  });

  // Auto-scroll toggle
  $('btn-autoscroll').addEventListener('click', () => {
    state.autoScroll = !state.autoScroll;
    $('btn-autoscroll').classList.toggle('active', state.autoScroll);
  });

  // Search inside book
  let searchTimer = null;
  $('book-search-input').addEventListener('input', (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      renderBookSegments(e.target.value);
      if (e.target.value.trim()) $('book-scroll').scrollTop = 0;
      else scrollToSegment(state.currentIndex, 'auto');
    }, 160);
  });

  // Phase quick jump
  $('phase-jump-select').addEventListener('change', (e) => {
    if (e.target.value === '') return;
    const idx = Number(e.target.value);
    startReadingFrom(idx);
    e.target.value = '';
  });

  $('pdf-page-img').addEventListener('error', () => {
    state.lastPdfKey = '';
    $('pdf-caption').textContent = 'Cette page n’a pas pu être affichée. Change de page pour réessayer.';
  });

  // PDF Prev / Next page buttons
  $('btn-pdf-prev').addEventListener('click', () => {
    const segs = state.book?.segments || [];
    const curPage = segs[state.currentPdfPageIdx]?.page || 1;
    for (let i = state.currentPdfPageIdx - 1; i >= 0; i--) {
      if (segs[i].page < curPage) {
        syncPdfToSegment(i);
        break;
      }
    }
  });
  $('btn-pdf-next').addEventListener('click', () => {
    const segs = state.book?.segments || [];
    const curPage = segs[state.currentPdfPageIdx]?.page || 1;
    for (let i = state.currentPdfPageIdx + 1; i < segs.length; i++) {
      if (segs[i].page > curPage) {
        syncPdfToSegment(i);
        break;
      }
    }
  });

  // Study sub-tabs
  $('study-subnav').querySelectorAll('.subpill').forEach((btn) => {
    btn.addEventListener('click', () => {
      selectStudySubSection(btn.dataset.section);
    });
  });

  // Chat submit & mic
  $('chat-form').addEventListener('submit', (e) => {
    e.preventDefault();
    sendChatMessage($('chat-input').value);
  });
  $('btn-mic').addEventListener('click', toggleMicrophone);

  // Voice sliders & toggles
  $('slider-rate').addEventListener('input', (e) => {
    const val = parseFloat(e.target.value);
    tts.updateSettings({ rate: val });
    $('val-rate').textContent = `${val.toFixed(2)}×`;
    $('btn-speed-cycle').textContent = `${val}×`;
    if ($('mob-btn-speed')) $('mob-btn-speed').textContent = `${val.toFixed(1)}×`;
  });
  $('slider-pitch').addEventListener('input', (e) => {
    const val = parseInt(e.target.value, 10);
    tts.updateSettings({ pitchOffset: val });
    $('val-pitch').textContent = pitchLabel(val);
  });
  $('slider-volume').addEventListener('input', (e) => {
    const val = parseFloat(e.target.value);
    tts.updateSettings({ volume: val });
    $('val-volume').textContent = `${Math.round(val * 100)}%`;
  });
  $('chk-prosody').addEventListener('change', (e) => {
    tts.updateSettings({ dynamicProsody: e.target.checked });
  });
  $('chk-warmth').addEventListener('change', (e) => {
    tts.updateSettings({ studioWarmth: e.target.checked });
  });
  $('chk-cast-mode').addEventListener('change', (e) => {
    tts.updateSettings({ castMode: e.target.checked });
    showToast(e.target.checked ? 'Chaque personnage a sa voix' : `${state.charName} lit tous les rôles`);
  });
  $('chk-stage-dir').addEventListener('change', (e) => {
    tts.updateSettings({ readStageDirections: e.target.checked });
  });
  $('btn-test-voice').addEventListener('click', () => {
    speakStandalone(
      `Coucou, je m'appelle ${state.charName} ! Voilà ma voix. On lit ${state.book?.title || 'ton livre'} ensemble ?`,
      `${state.charName} · Test vocal`,
      'happy'
    );
  });

  // Real-Time 24h Atmosphere Preview Slider & Live Reset inside FX Popover
  $('slider-clock-preview')?.addEventListener('input', (e) => {
    state.clockPreviewHour = parseFloat(e.target.value);
    state.sceneTheme = 'auto';
    document.querySelectorAll('[data-scene]').forEach((b) => {
      b.classList.toggle('active', b.dataset.scene === 'auto');
    });
    applyRealTimeClock(state.clockPreviewHour);
  });
  $('btn-clock-live')?.addEventListener('click', () => {
    state.clockPreviewHour = null;
    setSceneTheme('auto');
    showToast('Synchronisé sur ton heure réelle ! 🕒');
  });

  // Optional Studio Pro Voice (ElevenLabs / OpenAI)
  if ($('pro-provider')) {
    $('pro-provider').value = tts.settings.provider || 'edge';
    $('pro-apikey').value = tts.settings.apiKey || '';
    $('pro-voiceid').value = tts.settings.customVoiceId || '';
    $('btn-save-pro-voice').addEventListener('click', () => {
      const provider = $('pro-provider').value;
      const apiKey = $('pro-apikey').value.trim();
      const customVoiceId = $('pro-voiceid').value.trim();
      if (provider !== 'edge' && !apiKey) {
        showToast('Entre ta clé API, ou choisis « Voix intégrées ».', 3200);
        return;
      }
      tts.updateSettings({ provider, apiKey, customVoiceId });
      showToast(provider === 'edge' ? 'Voix intégrées activées' : `Voix ${provider === 'openai' ? 'OpenAI' : 'ElevenLabs'} activée`);
    });
  }

  // PDF Upload dropzone
  const dz = $('pdf-dropzone');
  $('btn-paste-import').addEventListener('click', async () => {
    const text = $('paste-text').value.trim();
    if (text.length < 20) {
      showToast('Colle d’abord un texte d’au moins une phrase.');
      $('paste-text').focus();
      return;
    }
    const title = $('paste-title').value.replace(/[\\/:*?"<>|.]+/g, ' ').trim() || text.split(/\s+/).slice(0, 6).join(' ').slice(0, 60);
    const button = $('btn-paste-import');
    button.disabled = true;
    await handleFileImport(new File([text], `${title}.txt`, { type: 'text/plain' }));
    button.disabled = false;
  });

  const fileIn = $('pdf-upload-input');
  dz.addEventListener('click', (e) => { if (e.target !== fileIn) fileIn.click(); });
  dz.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault();
      fileIn.click();
    }
  });
  fileIn.addEventListener('change', (e) => {
    if (e.target.files?.[0]) handleFileImport(e.target.files[0]);
    e.target.value = '';
  });
  dz.addEventListener('dragover', (e) => {
    e.preventDefault();
    dz.classList.add('dragover');
  });
  dz.addEventListener('dragleave', () => dz.classList.remove('dragover'));
  dz.addEventListener('drop', (e) => {
    e.preventDefault();
    dz.classList.remove('dragover');
    if (e.dataTransfer.files?.[0]) handleFileImport(e.dataTransfer.files[0]);
  });

  // Mobile virtual keyboard guard (zero auto-zoom, zero viewport jump, zero overlap)
  bindMobileKeyboardGuard();
}

function bindMobileKeyboardGuard() {
  const isTextField = (el) => {
    if (!el || !el.tagName) return false;
    const tag = el.tagName.toUpperCase();
    if (tag === 'TEXTAREA') return true;
    if (tag === 'INPUT') {
      const t = (el.type || 'text').toLowerCase();
      return !['range', 'checkbox', 'radio', 'file', 'button', 'submit'].includes(t);
    }
    return false;
  };

  let blurTimer = null;

  const syncViewport = () => {
    if (window.innerWidth > 920) {
      document.body.classList.remove('kb-open');
      document.documentElement.style.removeProperty('--vvh');
      document.documentElement.style.removeProperty('--kb-offset');
      return;
    }

    const vv = window.visualViewport;
    const focused = isTextField(document.activeElement);
    const vvHeight = vv ? vv.height : window.innerHeight;
    const vvOffsetTop = vv ? vv.offsetTop : 0;
    const kbHeight = Math.max(0, Math.round(window.innerHeight - vvHeight - vvOffsetTop));
    const kbVisible = focused || kbHeight > 110;

    if (kbVisible) {
      clearTimeout(blurTimer);
      document.documentElement.style.setProperty('--vvh', `${Math.round(vvHeight)}px`);
      document.documentElement.style.setProperty('--kb-offset', `${kbHeight}px`);
      document.body.classList.add('kb-open');
      // Prevent iOS Safari from pushing the fixed full-screen stage upward
      if (window.scrollY !== 0) window.scrollTo(0, 0);
      const box = $('chat-messages');
      if (box && document.activeElement?.id === 'chat-input') {
        requestAnimationFrame(() => { box.scrollTop = box.scrollHeight; });
      }
    } else {
      const wasOpen = document.body.classList.contains('kb-open');
      document.body.classList.remove('kb-open');
      document.documentElement.style.removeProperty('--vvh');
      document.documentElement.style.removeProperty('--kb-offset');
      if (window.scrollY !== 0) window.scrollTo(0, 0);
      if (wasOpen && $('panel-chat')?.classList.contains('active')) {
        const box = $('chat-messages');
        if (box) {
          requestAnimationFrame(() => { box.scrollTop = box.scrollHeight; });
          setTimeout(() => { box.scrollTop = box.scrollHeight; }, 320);
        }
      }
    }
  };

  document.addEventListener('focusin', (e) => {
    if (window.innerWidth <= 920 && isTextField(e.target)) {
      clearTimeout(blurTimer);
      syncViewport();
      setTimeout(syncViewport, 120);
      setTimeout(syncViewport, 320);
    }
  });

  document.addEventListener('focusout', (e) => {
    if (window.innerWidth <= 920 && isTextField(e.target)) {
      clearTimeout(blurTimer);
      // Short debounce so tapping Send button doesn't flicker the keyboard layout
      blurTimer = setTimeout(syncViewport, 140);
    }
  });

  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', syncViewport);
    window.visualViewport.addEventListener('scroll', syncViewport);
  }
  window.addEventListener('resize', syncViewport);

  // Tapping the chat thread area on mobile dismisses the keyboard naturally to read easily
  $('chat-messages')?.addEventListener('click', (e) => {
    if (window.innerWidth <= 920 && !e.target.closest('button')) {
      const ae = document.activeElement;
      if (ae && isTextField(ae)) ae.blur();
    }
  });

  // ===== BULLETPROOF iOS SAFARI / MOBILE ANTI-ZOOM FORTRESS =====
  // 1. Block native iOS Safari pinch-to-zoom gestures (Safari ignores user-scalable=no since iOS 10!)
  ['gesturestart', 'gesturechange', 'gestureend'].forEach((evt) => {
    document.addEventListener(evt, (e) => e.preventDefault(), { passive: false });
  });

  // 2. Block any accidental 2-finger pinch zoom anywhere on the screen
  document.addEventListener('touchstart', (e) => {
    if (e.touches && e.touches.length > 1) e.preventDefault();
  }, { passive: false });
  document.addEventListener('touchmove', (e) => {
    if (e.touches && e.touches.length > 1) e.preventDefault();
  }, { passive: false });

  // 3. Block accidental double-tap browser zoom on rapid taps (keeps inputs & skip buttons snappy)
  let lastTouchEnd = 0;
  document.addEventListener('touchend', (e) => {
    const now = Date.now();
    const t = e.target;
    const isTextOrSkip = t && t.closest('input, textarea, select, #btn-prev, #btn-next, #mob-btn-prev, #mob-btn-next');
    if (now - lastTouchEnd <= 300 && !isTextOrSkip) {
      e.preventDefault();
    }
    lastTouchEnd = now;
  }, { passive: false });

  document.addEventListener('dblclick', (e) => {
    if (!e.target?.closest('input, textarea')) {
      e.preventDefault();
    }
  }, { passive: false });
}

// ===== Boot =====
async function init() {
  bindUI();
  renderVoiceStudio();
  syncVoiceControls();
  updatePlayButtonUI();
  applyUiTheme(state.uiTheme);
  setSceneTheme(state.sceneTheme || 'auto');
  applyEffects();

  // Keep sky, 3D lighting, and entire app theme synced to the real clock every 30s
  setInterval(() => {
    if (state.sceneTheme === 'auto' && state.clockPreviewHour === null) {
      applyRealTimeClock(null);
    }
  }, 30000);

  // Warm up the other skies and the first poke line once the essentials are loaded
  setTimeout(() => {
    if (navigator.connection?.saveData) return;
    ['day', 'sunset', 'night'].forEach((sky) => { new Image().src = `/img/bg-${sky}.webp`; });
    tts.prefetch(POKE_SCOLD_LINES[0].voice, null, true);
  }, 4000);

  let savedModel = null;
  try { savedModel = localStorage.getItem('hana_character_v1'); } catch {}
  const modelBtn = Array.from(document.querySelectorAll('[data-model]')).find((b) => b.dataset.model === savedModel);
  if (modelBtn) modelBtn.click();
  else stage.loadModel('/models/AvatarSample_B.vrm');

  await loadLibrary();
}

async function loadLibrary() {
  await loadBookList();
  if (!state.books.length) {
    renderLoadError();
    return;
  }
  let lastId = null;
  try { lastId = localStorage.getItem('hana_last_book_id'); } catch {}
  const target = state.books.find((b) => b.id === lastId) || state.books[0];
  await openBook(target.id);
}

init();
