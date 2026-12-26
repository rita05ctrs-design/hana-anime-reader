// Microsoft now serves one same voice under the names Denise, Éloïse, Vivienne and Yvette, so each preset
// uses a really different voice. pitch: raised by the voice engine, in Hz. shift: slight speed-up in the
// browser that also makes the timbre younger (1 = untouched), compensated by a slower synthesis.
// The first preset must match the TTSRequest defaults in server.py, which voices the first lines ahead.
export const VOICE_PRESETS = [
  {
    id: 'hana-itsuki',
    label: 'Hana · Anime, claire et vive',
    voice: 'fr-FR-YvetteNeural',
    pitch: 20,
    shift: 1.08,
    badge: 'Par défaut',
    desc: 'La voix de Hana : jeune, souriante, facile à suivre longtemps',
  },
  {
    id: 'yui-ultra-kawaii',
    label: 'Yui · Très aiguë, kawaii',
    voice: 'fr-BE-CharlineNeural',
    pitch: 35,
    shift: 1.14,
    badge: 'La plus aiguë',
    desc: 'Haute et pétillante, comme dans un dessin animé',
  },
  {
    id: 'eloise-douce-fr',
    label: 'Ariane · Douce et apaisante',
    voice: 'fr-CH-ArianeNeural',
    pitch: 8,
    shift: 1.03,
    badge: 'Douce',
    desc: 'Calme et tendre, bien pour le soir',
  },
  {
    id: 'shino-anime-joy',
    label: 'Sylvie · Chaleureuse, du Québec',
    voice: 'fr-CA-SylvieNeural',
    pitch: 14,
    shift: 1.06,
    badge: 'Accent québécois',
    desc: 'Souriante et énergique, avec un accent d’ailleurs',
  },
  {
    id: 'hana-ava-soft',
    label: 'Ava · Feutrée, cinéma',
    voice: 'en-US-AvaMultilingualNeural',
    pitch: 10,
    shift: 1.05,
    badge: 'Cinéma',
    desc: 'Timbre très doux, un peu plus long à démarrer',
  },
  {
    id: 'hana-natural-calm',
    label: 'Claire · Naturelle et posée',
    voice: 'fr-FR-YvetteNeural',
    pitch: 0,
    shift: 1,
    badge: 'Naturelle',
    desc: 'Voix non modifiée, reposante pour les longues sessions',
  },
];

const CAST_VOICE_MAP = {
  'VÉRONIQUE': { voice: 'fr-CH-ArianeNeural', pitch: 0, shift: 1 },
  'ANNETTE':   { voice: 'fr-BE-CharlineNeural', pitch: 12, shift: 1.04 },
  'MICHEL':    { voice: 'fr-FR-YvesNeural', pitch: 0, shift: 1 },
  'ALAIN':     { voice: 'fr-BE-GerardNeural', pitch: 0, shift: 1 },
};

const clamp = (v, min, max) => Math.max(min, Math.min(max, v));

// The voice engine leaves almost a second of silence after each clip: move on after a short pause instead
// (each clip also starts with 0.2 s of silence)
export function pauseAfter(text) {
  const end = (text || '').replace(/[\s"»”)]+$/, '').slice(-1);
  if ('.!?…'.includes(end) && end) return 0.2;
  return ',;:'.includes(end) && end ? 0.05 : 0.1;
}

// Listening preferences kept between visits
const SETTINGS_KEY = 'hana_voice_settings_v1';
const PERSISTED_SETTINGS = ['rate', 'pitchOffset', 'volume', 'castMode', 'readStageDirections', 'dynamicProsody', 'studioWarmth'];

function loadSavedSettings(defaults) {
  try {
    const saved = JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}');
    const valid = PERSISTED_SETTINGS.filter((k) => typeof saved[k] === typeof defaults[k]);
    return Object.fromEntries(valid.map((k) => [k, saved[k]]));
  } catch {
    return {};
  }
}

export function splitSentencesForStreaming(text) {
  const clean = (text || '').replace(/\s+/g, ' ').trim();
  if (!clean) return [];
  const raw = clean.split(/(?<=[.!?…])\s+/).filter(Boolean);
  if (raw.length <= 1) return [clean];
  // Keep sentence 0 super short & snappy for instant start; merge tiny follow-up fragments cleanly
  const chunks = [];
  for (let i = 0; i < raw.length; i++) {
    const s = raw[i];
    if (chunks.length === 0) {
      chunks.push(s);
    } else if (chunks.length > 1 && (chunks[chunks.length - 1].length + s.length < 220)) {
      chunks[chunks.length - 1] += ' ' + s;
    } else {
      chunks.push(s);
    }
  }
  return chunks;
}

function base64ToBlobUrl(b64, mime = 'audio/mpeg') {
  const bin = atob(b64);
  const len = bin.length;
  const bytes = new Uint8Array(len);
  for (let i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
  const blob = new Blob([bytes], { type: mime });
  return URL.createObjectURL(blob);
}

export class NeuralTTSPlayer {
  constructor(opts = {}) {
    this.onStart = opts.onStart || (() => {});
    this.onWord = opts.onWord || (() => {});
    this.onAudioLevel = opts.onAudioLevel || (() => {});
    this.onEnd = opts.onEnd || (() => {});
    this.onError = opts.onError || (() => {});

    const savedPreset = localStorage.getItem('hana_voice_preset_v3');
    const validPreset = VOICE_PRESETS.some((p) => p.id === savedPreset) ? savedPreset : 'hana-itsuki';

    this.settings = {
      presetId: validPreset,
      rate: 1.0,
      pitchOffset: 0,
      volume: 0.95,
      castMode: false,
      readStageDirections: true,
      dynamicProsody: true,
      studioWarmth: true,
      provider: localStorage.getItem('hana_tts_provider') || 'edge',
      apiKey: localStorage.getItem('hana_tts_apikey') || '',
      customVoiceId: localStorage.getItem('hana_tts_voiceid') || '',
    };
    Object.assign(this.settings, loadSavedSettings(this.settings));

    this.audio = new Audio();
    this.audio.crossOrigin = 'anonymous';
    this.audio.preload = 'auto';
    this.audio.playsInline = true;
    this.audio.setAttribute('playsinline', '');
    this.audio.setAttribute('webkit-playsinline', '');

    this.audioCtx = null;
    this.analyser = null;
    this.sourceNode = null;
    this.eqLow = null;
    this.eqMid = null;
    this.eqHigh = null;
    this.freqData = null;

    this.cache = new Map();
    this.activeWords = [];
    this._clipEnd = null;
    this.lastWordIdx = -1;
    this.playing = false;
    this.paused = false;
    this._playToken = 0;
    this._raf = null;
    this._currentMeta = null;
    this._streamQueue = [];
    this._streamBaseMeta = null;
    this._starting = false; // audio.play() pending: its own rejection handles load errors
    this._usingBrowserVoice = false;
    this._resumeWaiter = null;
    this._errorToken = -1;

    // Backup for the sync loop, which the browser freezes when the tab is hidden
    this.audio.addEventListener('ended', () => this._clipFinished());

    this.audio.addEventListener('error', () => {
      if (!this.playing || this._starting || this._usingBrowserVoice) return;
      this._streamQueue = [];
      this.playing = false;
      this._stopSyncLoop();
      this.onAudioLevel(0);
      this.onEnd(this._currentMeta, true);
    });
  }

  _clipFinished() {
    if (!this.playing) return;
    this._clipEnd = null;
    this._stopSyncLoop();
    this.onAudioLevel(0);
    if (this._streamQueue.length > 0) {
      this._playNextStreamChunk(this._playToken);
      return;
    }
    this.playing = false;
    this.paused = false;
    this.onEnd(this._currentMeta, false);
  }

  getPreset() {
    return VOICE_PRESETS.find((p) => p.id === this.settings.presetId) || VOICE_PRESETS[0];
  }

  updateSettings(partial) {
    Object.assign(this.settings, partial);
    if (partial.presetId !== undefined) localStorage.setItem('hana_voice_preset_v3', this.settings.presetId);
    if (partial.provider !== undefined) localStorage.setItem('hana_tts_provider', this.settings.provider);
    if (partial.apiKey !== undefined) localStorage.setItem('hana_tts_apikey', this.settings.apiKey);
    if (partial.customVoiceId !== undefined) localStorage.setItem('hana_tts_voiceid', this.settings.customVoiceId);
    try {
      localStorage.setItem(SETTINGS_KEY, JSON.stringify(Object.fromEntries(PERSISTED_SETTINGS.map((k) => [k, this.settings[k]]))));
    } catch {}
    this.audio.volume = this.settings.volume;
    this._applyStudioEQ();
  }

  _applyStudioEQ() {
    if (!this.eqLow || !this.eqMid || !this.eqHigh) return;
    if (this.settings.studioWarmth) {
      this.eqLow.gain.value = 1.5;
      this.eqMid.gain.value = 1.4;
      this.eqHigh.gain.value = -1.8;
    } else {
      this.eqLow.gain.value = 0;
      this.eqMid.gain.value = 0;
      this.eqHigh.gain.value = 0;
    }
  }

  _resolveVoiceParams(speaker, isNarration = false) {
    const usePro = this.settings.provider !== 'edge' && Boolean((this.settings.apiKey || '').trim());
    let cfg = this.getPreset();
    if (this.settings.castMode && !isNarration && speaker) {
      const upper = speaker.toUpperCase();
      cfg = Object.entries(CAST_VOICE_MAP).find(([name]) => upper.includes(name))?.[1] || cfg;
    }

    const offset = this.settings.pitchOffset || 0;
    const shift = usePro ? 1 : Number(clamp(cfg.shift + offset * 0.012, 0.92, 1.3).toFixed(3));
    const pitchHz = clamp(cfg.pitch + offset * 4, -40, 50);
    const ratePct = clamp(Math.round(((this.settings.rate * 1.02) / shift - 1) * 100), -40, 75);
    const signed = (v) => `${v >= 0 ? '+' : ''}${v}`;

    return {
      provider: usePro ? this.settings.provider : 'edge',
      apiKey: usePro ? this.settings.apiKey.trim() : '',
      customVoiceId: usePro ? (this.settings.customVoiceId || '').trim() : '',
      voice: cfg.voice,
      rateStr: `${signed(ratePct)}%`,
      pitchStr: `${signed(pitchHz)}Hz`,
      expressive: this.settings.dynamicProsody,
      narration: isNarration,
      shift,
    };
  }

  _cacheKey(text, p) {
    return [p.provider, p.customVoiceId, p.voice, p.rateStr, p.pitchStr, p.expressive, p.narration, p.shift, text].join('|');
  }

  async fetchTTS(text, speaker = null, isNarration = false) {
    const clean = (text || '').trim();
    if (!clean) return null;
    const p = this._resolveVoiceParams(speaker, isNarration);
    const key = this._cacheKey(clean, p);

    if (this.cache.has(key)) {
      return this.cache.get(key);
    }

    const promise = (async () => {
      const resp = await fetch('/api/tts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: AbortSignal.timeout?.(30000),
        body: JSON.stringify({
          text: clean,
          voice: p.voice,
          rate: p.rateStr,
          pitch: p.pitchStr,
          expressive: p.expressive,
          narration: p.narration,
          provider: p.provider,
          api_key: p.apiKey || null,
          custom_voice_id: p.customVoiceId || null,
          inline_audio: true,
        }),
      });
      if (!resp.ok) {
        const errObj = await resp.json().catch(() => ({}));
        throw new Error(errObj.detail || `TTS HTTP ${resp.status}`);
      }
      const data = await resp.json();
      let audioUrl = data.audio_url;
      let isBlob = false;
      if (data.audio_b64) {
        try {
          audioUrl = base64ToBlobUrl(data.audio_b64, data.audio_mime || 'audio/mpeg');
          isBlob = true;
        } catch {}
      }
      return {
        audioUrl,
        isBlob,
        words: data.words || [],
        estimated: !!data.estimated,
        shift: p.shift,
      };
    })();

    this.cache.set(key, promise);
    if (this.cache.size > 64) {
      const firstKey = this.cache.keys().next().value;
      const oldPromise = this.cache.get(firstKey);
      this.cache.delete(firstKey);
      oldPromise?.then((r) => {
        if (r?.isBlob && r.audioUrl) URL.revokeObjectURL(r.audioUrl);
      }).catch(() => {});
    }
    promise.catch(() => this.cache.delete(key));
    return promise;
  }

  prefetch(text, speaker = null, isNarration = false) {
    if (!text || !text.trim()) return;
    // Avoid prefetching paid API calls unnecessarily unless edge
    if (this.settings.provider !== 'edge' && (this.settings.apiKey || '').trim()) return;
    this.fetchTTS(text, speaker, isNarration).catch(() => {});
  }

  _ensureAudioGraph() {
    if (this.audioCtx) {
      if (this.audioCtx.state === 'suspended') {
        this.audioCtx.resume().catch(() => {});
      }
      return;
    }
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      this.audioCtx = new AC();
      this.sourceNode = this.audioCtx.createMediaElementSource(this.audio);

      this.eqLow = this.audioCtx.createBiquadFilter();
      this.eqLow.type = 'lowshelf';
      this.eqLow.frequency.value = 220;

      this.eqMid = this.audioCtx.createBiquadFilter();
      this.eqMid.type = 'peaking';
      this.eqMid.frequency.value = 3100;
      this.eqMid.Q.value = 1.1;

      this.eqHigh = this.audioCtx.createBiquadFilter();
      this.eqHigh.type = 'highshelf';
      this.eqHigh.frequency.value = 7400;

      const comp = this.audioCtx.createDynamicsCompressor();
      comp.threshold.value = -18;
      comp.knee.value = 18;
      comp.ratio.value = 2.6;
      comp.attack.value = 0.01;
      comp.release.value = 0.16;

      this.analyser = this.audioCtx.createAnalyser();
      this.analyser.fftSize = 256;
      this.analyser.smoothingTimeConstant = 0.62;

      this.sourceNode
        .connect(this.eqLow)
        .connect(this.eqMid)
        .connect(this.eqHigh)
        .connect(comp)
        .connect(this.analyser)
        .connect(this.audioCtx.destination);

      this._applyStudioEQ();
      this.freqData = new Uint8Array(this.analyser.frequencyBinCount);
    } catch (e) {
      console.warn('WebAudio studio chain unavailable:', e);
    }
  }

  _startSyncLoop(token) {
    this._stopSyncLoop();
    const tick = () => {
      if (token !== this._playToken || !this.playing) return;
      this._raf = requestAnimationFrame(tick);

      let level = 0;
      if (this.analyser && this.freqData && !this.audio.paused) {
        this.analyser.getByteTimeDomainData(this.freqData);
        let sum = 0;
        for (let i = 0; i < this.freqData.length; i++) {
          const v = (this.freqData[i] - 128) / 128;
          sum += v * v;
        }
        const rms = Math.sqrt(sum / this.freqData.length);
        level = Math.min(1, rms * 4.4);
      }
      this.onAudioLevel(level);

      const t = this.audio.currentTime;
      if (this._clipEnd !== null && t >= this._clipEnd && !this.audio.paused) {
        this.audio.pause();
        this._clipFinished();
        return;
      }
      if (this.activeWords.length > 0) {
        let idx = -1;
        for (let i = 0; i < this.activeWords.length; i++) {
          if (t >= this.activeWords[i].start - 0.04) {
            idx = i;
          } else {
            break;
          }
        }
        if (idx !== -1 && idx !== this.lastWordIdx) {
          this.lastWordIdx = idx;
          this.onWord(this.activeWords[idx], idx, this.activeWords);
        }
      }
    };
    this._raf = requestAnimationFrame(tick);
  }

  _stopSyncLoop() {
    if (this._raf) {
      cancelAnimationFrame(this._raf);
      this._raf = null;
    }
  }

  async speakStreamed(text, meta = {}) {
    const chunks = splitSentencesForStreaming(text);
    if (chunks.length <= 1) {
      return this.speak(text, meta);
    }
    this.stop(true);
    const token = ++this._playToken;
    this._streamBaseMeta = meta;
    this._currentMeta = { ...meta, displayText: chunks[0], text: chunks[0] };
    this._streamQueue = chunks.slice(1);
    this.playing = true;
    this.paused = false;
    this.lastWordIdx = -1;

    // Prefetch chunks 1..3 IN PARALLEL immediately while chunk 0 starts!
    this._streamQueue.slice(0, 3).forEach((ch) => {
      this.prefetch(ch, meta.speaker, !!meta.isNarration);
    });

    await this._playChunkNow(chunks[0], this._currentMeta, token);
  }

  async _playNextStreamChunk(token) {
    if (token !== this._playToken) return;
    const nextText = this._streamQueue.shift();
    if (!nextText) {
      this.playing = false;
      this.paused = false;
      this._stopSyncLoop();
      this.onAudioLevel(0);
      this.onEnd(this._currentMeta, false);
      return;
    }
    // Keep next 2 chunks warm ahead of playback
    this._streamQueue.slice(0, 2).forEach((ch) => {
      this.prefetch(ch, this._streamBaseMeta?.speaker, !!this._streamBaseMeta?.isNarration);
    });
    const chunkMeta = { ...(this._streamBaseMeta || {}), displayText: nextText, text: nextText };
    this._currentMeta = chunkMeta;
    this.lastWordIdx = -1;
    await this._playChunkNow(nextText, chunkMeta, token);
  }

  async _playChunkNow(clean, meta, token) {
    try {
      const result = await this.fetchTTS(clean, meta.speaker, !!meta.isNarration);
      if (token !== this._playToken) return;
      if (!result || !result.audioUrl) throw new Error('Audio vide');

      // Paused while the voice was still loading: hold here until resume() or stop()
      if (this.paused) {
        await new Promise((resolve) => { this._resumeWaiter = resolve; });
        if (token !== this._playToken) return;
      }

      this.activeWords = result.words;
      this._clipEnd = null;
      this._usingBrowserVoice = false;
      this._ensureAudioGraph();

      this.audio.volume = this.settings.volume;
      this._starting = true;
      this.audio.src = result.audioUrl;
      // Loading a clip resets the speed to defaultPlaybackRate
      this.audio.defaultPlaybackRate = result.shift;
      this.audio.playbackRate = result.shift;
      this.audio.preservesPitch = false;
      this.audio.webkitPreservesPitch = false;
      this.onStart(meta, this.activeWords);

      await this.audio.play();
      if (token !== this._playToken) return;
      this._starting = false;
      const last = this.activeWords[this.activeWords.length - 1];
      if (last && result.estimated) {
        // Studio voices give no word timings: stretch the estimate over the real length
        const scale = Number.isFinite(this.audio.duration) ? (this.audio.duration - 0.1) / (last.start + last.duration) : 1;
        result.words = result.words.map((w) => ({ ...w, start: w.start * scale, duration: w.duration * scale }));
        result.estimated = false;
        this.activeWords = result.words;
      } else if (last && result.shift) {
        this._clipEnd = last.start + last.duration + pauseAfter(clean);
      }
      this._startSyncLoop(token);
    } catch (err) {
      if (token !== this._playToken) return;
      this._starting = false;
      if (this.paused && err?.name === 'AbortError') {
        // Paused in the instant between play() and actual playback: resume() takes over
        this._startSyncLoop(token);
        return;
      }
      console.warn('TTS error:', err);
      if (this._errorToken !== token) {
        this._errorToken = token;
        this.onError(err);
      }
      this._speakBrowserFallback(clean, meta, token);
    }
  }

  async speak(text, meta = {}) {
    const clean = (text || '').trim();
    if (!clean) {
      this.onEnd(meta, false);
      return;
    }

    this.stop(true);
    const token = ++this._playToken;
    this._currentMeta = meta;
    this._streamQueue = [];
    this.playing = true;
    this.paused = false;
    this.lastWordIdx = -1;

    await this._playChunkNow(clean, meta, token);
  }

  _speakBrowserFallback(text, meta, token) {
    if (!('speechSynthesis' in window)) {
      this._streamQueue = [];
      this.playing = false;
      this.onEnd(meta, true);
      return;
    }
    this.playing = true;
    this._usingBrowserVoice = true;
    window.speechSynthesis.cancel();
    const utter = new SpeechSynthesisUtterance(text);
    utter.lang = 'fr-FR';
    utter.rate = this.settings.rate;
    utter.pitch = 1.05;
    utter.volume = this.settings.volume;
    const voices = window.speechSynthesis.getVoices();
    const fr = voices.find((v) => v.lang.startsWith('fr') && /natural|online|google|eloise|denise|amélie/i.test(v.name))
      || voices.find((v) => v.lang.startsWith('fr'));
    if (fr) utter.voice = fr;

    const fakeWords = text.split(/\s+/).map((w, i) => ({ text: w, start: i * 0.25, duration: 0.22 }));
    this.activeWords = fakeWords;
    this.onStart(meta, fakeWords);

    let fakeTimer = null;
    let wi = 0;
    utter.onstart = () => {
      if (token !== this._playToken) return;
      fakeTimer = setInterval(() => {
        if (token !== this._playToken) { clearInterval(fakeTimer); return; }
        if (this.paused) return;
        this.onAudioLevel(0.35 + Math.random() * 0.45);
        if (wi < fakeWords.length) {
          this.onWord(fakeWords[wi], wi, fakeWords);
          wi++;
        }
      }, Math.max(120, Math.round(240 / this.settings.rate)));
    };
    utter.onend = () => {
      clearInterval(fakeTimer);
      if (token !== this._playToken) return;
      if (this._streamQueue.length > 0) {
        this._playNextStreamChunk(token); // keep reading the rest of the answer
        return;
      }
      this.playing = false;
      this.onAudioLevel(0);
      this.onEnd(meta, false);
    };
    utter.onerror = () => {
      clearInterval(fakeTimer);
      if (token !== this._playToken) return;
      this._streamQueue = [];
      this.playing = false;
      this.onAudioLevel(0);
      this.onEnd(meta, true);
    };
    window.speechSynthesis.speak(utter);
  }

  pause() {
    if (!this.playing) return;
    this.paused = true;
    this.audio.pause();
    if ('speechSynthesis' in window) window.speechSynthesis.pause();
    this.onAudioLevel(0);
  }

  resume() {
    if (!this.paused) return;
    this.paused = false;
    if (this._resumeWaiter) {
      this._resumeWaiter();
      this._resumeWaiter = null;
      return;
    }
    if (this._usingBrowserVoice) {
      window.speechSynthesis.resume();
      return;
    }
    // Voice still loading: _playChunkNow starts it as soon as it arrives
    if (!this._raf) return;
    this._ensureAudioGraph();
    this.audio.play().catch(() => {});
  }

  stop(silent = false) {
    this._playToken++;
    this._resumeWaiter?.();
    this._resumeWaiter = null;
    this._starting = false;
    this._usingBrowserVoice = false;
    this._stopSyncLoop();
    this._streamQueue = [];
    this.playing = false;
    this.paused = false;
    try {
      this.audio.pause();
      this.audio.currentTime = 0;
    } catch {}
    if ('speechSynthesis' in window) {
      try { window.speechSynthesis.cancel(); } catch {}
    }
    this.onAudioLevel(0);
    if (!silent) {
      this.activeWords = [];
      this.lastWordIdx = -1;
    }
  }
}

// Multi-Track Studio Anime Study Music Library (4 real multi-sampled studio loops — works 100% on iPhone!)
export const MUSIC_TRACKS = [
  {
    id: 'sakura',
    icon: '🌸',
    name: 'Bibliothèque Sakura',
    subtitle: 'Piano & Rhodes Lo-Fi · Doux',
    bpm: 75,
    url: '/audio/lofi-anime.mp3?v=2',
  },
  {
    id: 'tokyo',
    icon: '🌙',
    name: 'Minuit à Tokyo',
    subtitle: 'Jazz Chillhop & Guitare · Nocturne',
    bpm: 78,
    url: '/audio/lofi-tokyo-night.mp3?v=1',
  },
  {
    id: 'ghibli',
    icon: '🎹',
    name: 'Rêverie Ghibli',
    subtitle: 'Piano Solo & Cordes · Concentration',
    bpm: 72,
    url: '/audio/lofi-ghibli-piano.mp3?v=1',
  },
  {
    id: 'rainy',
    icon: '🌧️',
    name: 'Café Pluvieux',
    subtitle: 'Boîte à musique, Harpe & Pluie douce',
    bpm: 74,
    url: '/audio/lofi-rainy-cafe.mp3?v=1',
  },
];

export class AmbientStudyAudio {
  constructor() {
    let savedTrackId = 'sakura';
    let savedVol = 0.52;
    try {
      const tid = localStorage.getItem('hana_music_track_v1');
      if (tid && MUSIC_TRACKS.some((t) => t.id === tid)) savedTrackId = tid;
      const v = parseFloat(localStorage.getItem('hana_music_vol_v1'));
      if (Number.isFinite(v) && v >= 0.08 && v <= 0.95) savedVol = v;
    } catch {}

    this.trackId = savedTrackId;
    const initTrack = this.getCurrentTrack();
    this.audio = new Audio(initTrack.url);
    this.audio.loop = true;
    this.audio.preload = 'metadata';
    this.audio.playsInline = true;
    this.audio.setAttribute('playsinline', '');
    this.audio.setAttribute('webkit-playsinline', '');
    this.audio.crossOrigin = 'anonymous';
    this.enabled = false;
    this.ducked = false;
    this.baseVolume = savedVol;
    this._fadeRaf = null;
  }

  getCurrentTrack() {
    return MUSIC_TRACKS.find((t) => t.id === this.trackId) || MUSIC_TRACKS[0];
  }

  _targetVolume() {
    return this.ducked ? Math.max(0.05, this.baseVolume * 0.34) : this.baseVolume;
  }

  setVolume(vol) {
    const clamped = Math.max(0.08, Math.min(0.95, Number(vol) || 0.52));
    this.baseVolume = clamped;
    try { localStorage.setItem('hana_music_vol_v1', clamped.toFixed(2)); } catch {}
    if (this.enabled) {
      this._fadeTo(this._targetVolume(), 120);
    }
  }

  selectTrack(trackId, autoPlay = true, onStateChange = null) {
    const next = MUSIC_TRACKS.find((t) => t.id === trackId);
    if (!next) return;
    const isSame = next.id === this.trackId;
    this.trackId = next.id;
    try { localStorage.setItem('hana_music_track_v1', next.id); } catch {}

    if (isSame) {
      if (autoPlay && !this.enabled) {
        this.start(onStateChange);
      } else if (onStateChange) {
        onStateChange(this.enabled);
      }
      return;
    }

    if (this._fadeRaf) {
      cancelAnimationFrame(this._fadeRaf);
      this._fadeRaf = null;
    }

    // Swap src immediately inside user tap gesture so iOS Safari keeps audio unlocked!
    try {
      this.audio.pause();
      this.audio.src = next.url;
      this.audio.currentTime = 0;
      this.audio.load();
    } catch {}

    if (autoPlay || this.enabled) {
      this.start(onStateChange);
    } else if (onStateChange) {
      onStateChange(false);
    }
  }

  _fadeTo(target, durationMs = 450, onDone = null) {
    if (this._fadeRaf) {
      cancelAnimationFrame(this._fadeRaf);
      this._fadeRaf = null;
    }
    const startVol = Number.isFinite(this.audio.volume) ? this.audio.volume : target;
    const t0 = performance.now();
    const step = (now) => {
      const p = Math.min(1, (now - t0) / Math.max(1, durationMs));
      const eased = p * (2 - p);
      try {
        this.audio.volume = Math.max(0, Math.min(1, startVol + (target - startVol) * eased));
      } catch {}
      if (p < 1) {
        this._fadeRaf = requestAnimationFrame(step);
      } else {
        this._fadeRaf = null;
        if (onDone) onDone();
      }
    };
    this._fadeRaf = requestAnimationFrame(step);
  }

  setDucking(isSpeaking) {
    this.ducked = !!isSpeaking;
    if (!this.enabled) return;
    this._fadeTo(this._targetVolume(), 380);
  }

  toggle(onStateChange = null) {
    if (this.enabled) {
      this.stop();
      if (onStateChange) onStateChange(false);
      return false;
    }
    this.start(onStateChange);
    return true;
  }

  start(onStateChange = null) {
    this.enabled = true;
    try {
      this.audio.volume = 0.06;
    } catch {}
    // Call .play() synchronously inside tap event so iOS Safari unlocks playback immediately!
    const playPromise = this.audio.play();
    this._fadeTo(this._targetVolume(), 650);
    if (playPromise && typeof playPromise.then === 'function') {
      playPromise
        .then(() => {
          if (onStateChange) onStateChange(true);
        })
        .catch((err) => {
          console.warn('Lo-Fi playback blocked:', err);
          this.enabled = false;
          if (onStateChange) onStateChange(false, err);
        });
    } else if (onStateChange) {
      onStateChange(true);
    }
  }

  stop() {
    this.enabled = false;
    this._fadeTo(0.001, 240, () => {
      if (!this.enabled) {
        try { this.audio.pause(); } catch {}
      }
    });
  }
}
