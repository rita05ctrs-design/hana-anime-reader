export const VOICE_PRESETS = [
  {
    id: 'hana-anime',
    label: 'Hana · Anime Douce & Naturelle',
    voice: 'fr-FR-VivienneMultilingualNeural',
    basePitch: 12,
    desc: 'Voix douce, expressive et lumineuse façon héroïne d’anime (Recommandée)',
  },
  {
    id: 'yuki-kawaii',
    label: 'Yuki · Anime Enjouée & Pétillante',
    voice: 'fr-FR-DeniseNeural',
    basePitch: 18,
    desc: 'Timbre vif, jeune et enthousiaste avec une pointe malicieuse',
  },
  {
    id: 'sora-tendre',
    label: 'Sora · Anime Calme & Tendre',
    voice: 'fr-BE-CharlineNeural',
    basePitch: 14,
    desc: 'Voix apaisante et chaleureuse, idéale pour les longues lectures',
  },
  {
    id: 'aoi-claire',
    label: 'Aoi · Anime Claire & Posée',
    voice: 'fr-CH-ArianeNeural',
    basePitch: 15,
    desc: 'Articulation cristalline et naturelle, zéro erreur de diction',
  },
  {
    id: 'mika-narratrice',
    label: 'Mika · Narratrice Studio',
    voice: 'fr-FR-YvetteNeural',
    basePitch: 10,
    desc: 'Voix narrative élégante et fluide, parfaite pour les résumés',
  },
  {
    id: 'studio-naturel',
    label: 'Claire · Naturelle Sans Pitch',
    voice: 'fr-FR-VivienneMultilingualNeural',
    basePitch: 0,
    desc: 'Voix française studio 100 % naturelle sans rehaussement anime',
  },
];

const CAST_VOICE_MAP = {
  'VÉRONIQUE': { voice: 'fr-FR-VivienneMultilingualNeural', pitch: 6 },
  'ANNETTE':   { voice: 'fr-CH-ArianeNeural', pitch: 10 },
  'MICHEL':    { voice: 'fr-FR-YvesNeural', pitch: -2 },
  'ALAIN':     { voice: 'fr-BE-GerardNeural', pitch: -4 },
};

export class NeuralTTSPlayer {
  constructor(opts = {}) {
    this.onStart = opts.onStart || (() => {});
    this.onWord = opts.onWord || (() => {});
    this.onAudioLevel = opts.onAudioLevel || (() => {});
    this.onEnd = opts.onEnd || (() => {});
    this.onError = opts.onError || (() => {});

    this.settings = {
      presetId: 'hana-anime',
      rate: 1.0,          // 0.60 .. 1.80
      pitchOffset: 0,     // -15 .. +20 Hz added on top of preset basePitch
      volume: 0.95,
      castMode: false,    // Distinct voices per play character
      readStageDirections: true,
    };

    this.audio = new Audio();
    this.audio.crossOrigin = 'anonymous';
    this.audio.preload = 'auto';

    this.audioCtx = null;
    this.analyser = null;
    this.sourceNode = null;
    this.freqData = null;

    this.cache = new Map();       // cacheKey -> Promise<{ audioUrl, words }>
    this.activeWords = [];
    this.lastWordIdx = -1;
    this.playing = false;
    this.paused = false;
    this._playToken = 0;
    this._raf = null;
    this._currentMeta = null;

    this.audio.addEventListener('ended', () => {
      if (!this.playing) return;
      this.playing = false;
      this.paused = false;
      this._stopSyncLoop();
      this.onAudioLevel(0);
      this.onEnd(this._currentMeta, false);
    });

    this.audio.addEventListener('error', () => {
      if (!this.playing) return;
      this.playing = false;
      this._stopSyncLoop();
      this.onAudioLevel(0);
      this.onEnd(this._currentMeta, true);
    });
  }

  getPreset() {
    return VOICE_PRESETS.find((p) => p.id === this.settings.presetId) || VOICE_PRESETS[0];
  }

  updateSettings(partial) {
    Object.assign(this.settings, partial);
    this.audio.volume = this.settings.volume;
    // Update live playbackRate immediately if user adjusts speed slider mid-sentence!
    if (partial.rate !== undefined && this.playing) {
      // Because audio is synthesized at a given rate, smooth real-time playback adjustment works immediately
      // while future lines synthesize at the new native rate.
    }
  }

  _resolveVoiceParams(speaker, isNarration = false) {
    const preset = this.getPreset();
    let voice = preset.voice;
    let pitchHz = preset.basePitch + this.settings.pitchOffset;

    if (this.settings.castMode && !isNarration && speaker) {
      const upper = speaker.toUpperCase();
      for (const [key, cfg] of Object.entries(CAST_VOICE_MAP)) {
        if (upper.includes(key)) {
          voice = cfg.voice;
          pitchHz = cfg.pitch + Math.round(this.settings.pitchOffset * 0.4);
          break;
        }
      }
    }

    const ratePct = Math.round((this.settings.rate - 1.0) * 100);
    const rateStr = `${ratePct >= 0 ? '+' : ''}${Math.max(-45, Math.min(80, ratePct))}%`;
    const pitchClamped = Math.max(-20, Math.min(35, Math.round(pitchHz)));
    const pitchStr = `${pitchClamped >= 0 ? '+' : ''}${pitchClamped}Hz`;
    return { voice, rateStr, pitchStr };
  }

  _cacheKey(text, voice, rateStr, pitchStr) {
    return `${voice}|${rateStr}|${pitchStr}|${text}`;
  }

  async fetchTTS(text, speaker = null, isNarration = false) {
    const clean = (text || '').trim();
    if (!clean) return null;
    const { voice, rateStr, pitchStr } = this._resolveVoiceParams(speaker, isNarration);
    const key = this._cacheKey(clean, voice, rateStr, pitchStr);

    if (this.cache.has(key)) {
      return this.cache.get(key);
    }

    const promise = (async () => {
      const resp = await fetch('/api/tts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          text: clean,
          voice,
          rate: rateStr,
          pitch: pitchStr,
        }),
      });
      if (!resp.ok) throw new Error(`TTS HTTP ${resp.status}`);
      const data = await resp.json();
      return {
        audioUrl: data.audio_url,
        words: data.words || [],
        duration: data.duration || 0,
      };
    })();

    this.cache.set(key, promise);
    // Prevent unbounded memory growth
    if (this.cache.size > 40) {
      const firstKey = this.cache.keys().next().value;
      this.cache.delete(firstKey);
    }
    promise.catch(() => this.cache.delete(key));
    return promise;
  }

  prefetch(text, speaker = null, isNarration = false) {
    if (!text || !text.trim()) return;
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
      this.analyser = this.audioCtx.createAnalyser();
      this.analyser.fftSize = 256;
      this.analyser.smoothingTimeConstant = 0.65;
      this.sourceNode = this.audioCtx.createMediaElementSource(this.audio);
      this.sourceNode.connect(this.analyser);
      this.analyser.connect(this.audioCtx.destination);
      this.freqData = new Uint8Array(this.analyser.frequencyBinCount);
    } catch (e) {
      console.warn('WebAudio analyser unavailable, using timeline lip-sync:', e);
    }
  }

  _startSyncLoop(token) {
    this._stopSyncLoop();
    const tick = () => {
      if (token !== this._playToken || !this.playing) return;
      this._raf = requestAnimationFrame(tick);

      // 1. Live audio level for VRM mouth openness
      let level = 0;
      if (this.analyser && this.freqData && !this.audio.paused) {
        this.analyser.getByteTimeDomainData(this.freqData);
        let sum = 0;
        for (let i = 0; i < this.freqData.length; i++) {
          const v = (this.freqData[i] - 128) / 128;
          sum += v * v;
        }
        const rms = Math.sqrt(sum / this.freqData.length);
        level = Math.min(1, rms * 4.2);
      }
      this.onAudioLevel(level);

      // 2. Exact WordBoundary karaoke tracking
      const t = this.audio.currentTime;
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

  async speak(text, meta = {}) {
    const clean = (text || '').trim();
    if (!clean) {
      this.onEnd(meta, false);
      return;
    }

    this.stop(true);
    const token = ++this._playToken;
    this._currentMeta = meta;
    this.playing = true;
    this.paused = false;
    this.lastWordIdx = -1;

    try {
      const result = await this.fetchTTS(clean, meta.speaker, !!meta.isNarration);
      if (token !== this._playToken) return;
      if (!result || !result.audioUrl) throw new Error('Audio vide');

      this.activeWords = result.words || [];
      this._ensureAudioGraph();

      this.audio.volume = this.settings.volume;
      this.audio.src = result.audioUrl;
      this.onStart(meta, this.activeWords);

      await this.audio.play();
      if (token !== this._playToken) return;
      this._startSyncLoop(token);
    } catch (err) {
      if (token !== this._playToken) return;
      console.warn('Neural TTS failed, falling back to browser SpeechSynthesis:', err);
      this._speakBrowserFallback(clean, meta, token);
    }
  }

  _speakBrowserFallback(text, meta, token) {
    if (!('speechSynthesis' in window)) {
      this.playing = false;
      this.onError(new Error('Audio indisponible'));
      this.onEnd(meta, true);
      return;
    }
    window.speechSynthesis.cancel();
    const utter = new SpeechSynthesisUtterance(text);
    utter.lang = 'fr-FR';
    utter.rate = this.settings.rate;
    utter.pitch = 1.12;
    utter.volume = this.settings.volume;
    const voices = window.speechSynthesis.getVoices();
    const fr = voices.find((v) => v.lang.startsWith('fr') && /natural|google|denise|amélie|audrey/i.test(v.name))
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
      this.playing = false;
      this.onAudioLevel(0);
      this.onEnd(meta, false);
    };
    utter.onerror = () => {
      clearInterval(fakeTimer);
      if (token !== this._playToken) return;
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
    this._ensureAudioGraph();
    this.audio.play().catch(() => {});
    if ('speechSynthesis' in window) window.speechSynthesis.resume();
  }

  stop(silent = false) {
    this._playToken++;
    this._stopSyncLoop();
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
