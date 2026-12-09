export const VOICE_PRESETS = [
  {
    id: 'hana-eloise',
    label: 'Hana · Anime Naturelle (Éloïse)',
    voice: 'fr-FR-EloiseNeural',
    basePitch: 0,
    baseRateBoost: 4,
    badge: 'Recommandée',
    desc: 'Vraie voix jeune, vive et expressive façon héroïne d’anime — 100 % française, zéro effet robotique',
  },
  {
    id: 'shino-charline',
    label: 'Shino · Douce & Pétillante',
    voice: 'fr-BE-CharlineNeural',
    basePitch: 2,
    baseRateBoost: 4,
    badge: 'Naturelle',
    desc: 'Timbre doux, souriant et lumineux avec une diction française irréprochable',
  },
  {
    id: 'yui-ariane',
    label: 'Yui · Veloutée & Claire',
    voice: 'fr-CH-ArianeNeural',
    basePitch: 0,
    baseRateBoost: 3,
    badge: 'Apaisante',
    desc: 'Voix fluide, posée et chaleureuse, idéale pour écouter toute la pièce sans fatigue',
  },
  {
    id: 'ava-expressive',
    label: 'Ava HD · Doublage Expressif',
    voice: 'en-US-AvaMultilingualNeural',
    basePitch: 0,
    baseRateBoost: 3,
    badge: 'HD Gen-3',
    desc: 'Voix neuronale nouvelle génération ultra-vivante et très expressive pour les longs récits',
  },
  {
    id: 'emma-cheerful',
    label: 'Emma HD · Enjouée & Vivante',
    voice: 'en-US-EmmaMultilingualNeural',
    basePitch: 0,
    baseRateBoost: 4,
    badge: 'HD Gen-3',
    desc: 'Intonation enthousiaste et naturelle façon doublage animé moderne',
  },
  {
    id: 'sora-sylvie',
    label: 'Sora · Dynamique & Chaleureuse',
    voice: 'fr-CA-SylvieNeural',
    basePitch: 0,
    baseRateBoost: 3,
    badge: 'Spontanée',
    desc: 'Voix dynamique et attachante pour donner du rythme aux dialogues',
  },
];

const CAST_VOICE_MAP = {
  'VÉRONIQUE': { voice: 'fr-CH-ArianeNeural', pitch: 0 },
  'ANNETTE':   { voice: 'fr-BE-CharlineNeural', pitch: 2 },
  'MICHEL':    { voice: 'fr-FR-YvesNeural', pitch: 0 },
  'ALAIN':     { voice: 'fr-BE-GerardNeural', pitch: -1 },
};

export class NeuralTTSPlayer {
  constructor(opts = {}) {
    this.onStart = opts.onStart || (() => {});
    this.onWord = opts.onWord || (() => {});
    this.onAudioLevel = opts.onAudioLevel || (() => {});
    this.onEnd = opts.onEnd || (() => {});
    this.onError = opts.onError || (() => {});

    this.settings = {
      presetId: 'hana-eloise',
      rate: 1.0,            // 0.65 .. 1.65
      pitchOffset: 0,       // -10 .. +12 Hz (gentle range to keep zero metallic artifacts)
      volume: 0.95,
      castMode: false,
      readStageDirections: true,
      dynamicProsody: true, // Subtle animated intonation per punctuation
      studioWarmth: true,   // Warm anime studio EQ chain
    };

    this.audio = new Audio();
    this.audio.crossOrigin = 'anonymous';
    this.audio.preload = 'auto';

    this.audioCtx = null;
    this.analyser = null;
    this.sourceNode = null;
    this.eqLow = null;
    this.eqMid = null;
    this.eqHigh = null;
    this.freqData = null;

    this.cache = new Map();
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
    this._applyStudioEQ();
  }

  _applyStudioEQ() {
    if (!this.eqLow || !this.eqMid || !this.eqHigh) return;
    if (this.settings.studioWarmth) {
      this.eqLow.gain.value = 2.2;
      this.eqMid.gain.value = 1.6;
      this.eqHigh.gain.value = -3.4; // Smooths out synthetic TTS sibilance
    } else {
      this.eqLow.gain.value = 0;
      this.eqMid.gain.value = 0;
      this.eqHigh.gain.value = 0;
    }
  }

  _computeProsody(text, isNarration) {
    if (!this.settings.dynamicProsody) return { rateDelta: 0, pitchDelta: 0 };
    const t = (text || '').trim();
    const low = t.toLowerCase();
    if (isNarration && /silence|flottement|temps|long/.test(low)) {
      return { rateDelta: -6, pitchDelta: -1 };
    }
    if (isNarration) {
      return { rateDelta: -2, pitchDelta: 0 };
    }
    if (/!/.test(t) && /merde|conne|abruti|furieu|hurle|tais-toi|carnage|vomi/.test(low)) {
      return { rateDelta: 6, pitchDelta: 2 };
    }
    if (/!/.test(t)) {
      return { rateDelta: 4, pitchDelta: 2 };
    }
    if (/\?/.test(t)) {
      return { rateDelta: 2, pitchDelta: 2 };
    }
    if (/pleure|triste|pauvre|désolé|malheur/.test(low)) {
      return { rateDelta: -5, pitchDelta: -1 };
    }
    return { rateDelta: 0, pitchDelta: 0 };
  }

  _resolveVoiceParams(text, speaker, isNarration = false) {
    const preset = this.getPreset();
    let voice = preset.voice;
    let pitchHz = (preset.basePitch || 0) + this.settings.pitchOffset;
    let ratePct = Math.round((this.settings.rate - 1.0) * 100) + (preset.baseRateBoost || 0);

    if (this.settings.castMode && !isNarration && speaker) {
      const upper = speaker.toUpperCase();
      for (const [key, cfg] of Object.entries(CAST_VOICE_MAP)) {
        if (upper.includes(key)) {
          voice = cfg.voice;
          pitchHz = cfg.pitch + Math.round(this.settings.pitchOffset * 0.35);
          break;
        }
      }
    }

    const prosody = this._computeProsody(text, isNarration);
    ratePct += prosody.rateDelta;
    pitchHz += prosody.pitchDelta;

    const rateClamped = Math.max(-40, Math.min(75, Math.round(ratePct)));
    const pitchClamped = Math.max(-15, Math.min(16, Math.round(pitchHz)));
    const rateStr = `${rateClamped >= 0 ? '+' : ''}${rateClamped}%`;
    const pitchStr = `${pitchClamped >= 0 ? '+' : ''}${pitchClamped}Hz`;
    return { voice, rateStr, pitchStr };
  }

  _cacheKey(text, voice, rateStr, pitchStr) {
    return `${voice}|${rateStr}|${pitchStr}|${text}`;
  }

  async fetchTTS(text, speaker = null, isNarration = false) {
    const clean = (text || '').trim();
    if (!clean) return null;
    const { voice, rateStr, pitchStr } = this._resolveVoiceParams(clean, speaker, isNarration);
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
    if (this.cache.size > 48) {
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
      this.sourceNode = this.audioCtx.createMediaElementSource(this.audio);

      // Warm Japanese anime studio mastering chain (removes synthetic metallic fizz!)
      this.eqLow = this.audioCtx.createBiquadFilter();
      this.eqLow.type = 'lowshelf';
      this.eqLow.frequency.value = 215;

      this.eqMid = this.audioCtx.createBiquadFilter();
      this.eqMid.type = 'peaking';
      this.eqMid.frequency.value = 3050;
      this.eqMid.Q.value = 1.1;

      this.eqHigh = this.audioCtx.createBiquadFilter();
      this.eqHigh.type = 'highshelf';
      this.eqHigh.frequency.value = 7000;

      const comp = this.audioCtx.createDynamicsCompressor();
      comp.threshold.value = -18;
      comp.knee.value = 18;
      comp.ratio.value = 3;
      comp.attack.value = 0.008;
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

// Cozy Anime Lo-Fi Study Chords (100% Web Audio, zero external files)
export class AmbientStudyAudio {
  constructor() {
    this.ctx = null;
    this.master = null;
    this.enabled = false;
    this._timer = null;
    this._step = 0;
    // Dreamy Makoto-Shinkai / anime lo-fi progression: Fmaj7 -> Em7 -> Dm9 -> Cmaj7
    this.chords = [
      [174.61, 220.00, 261.63, 329.63],
      [164.81, 196.00, 246.94, 293.66],
      [146.83, 220.00, 261.63, 329.63],
      [130.81, 196.00, 246.94, 329.63],
    ];
  }

  toggle() {
    if (this.enabled) {
      this.stop();
      return false;
    }
    this.start();
    return true;
  }

  start() {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return;
    if (!this.ctx) {
      this.ctx = new AC();
      this.master = this.ctx.createGain();
      this.master.gain.value = 0.0001;
      const lp = this.ctx.createBiquadFilter();
      lp.type = 'lowpass';
      lp.frequency.value = 780;
      this.master.connect(lp).connect(this.ctx.destination);
    }
    if (this.ctx.state === 'suspended') this.ctx.resume().catch(() => {});
    this.enabled = true;
    const now = this.ctx.currentTime;
    this.master.gain.cancelScheduledValues(now);
    this.master.gain.linearRampToValueAtTime(0.055, now + 0.9);
    this._playChord();
    this._timer = setInterval(() => this._playChord(), 4200);
  }

  _playChord() {
    if (!this.enabled || !this.ctx) return;
    const freqs = this.chords[this._step % this.chords.length];
    this._step++;
    const now = this.ctx.currentTime;
    freqs.forEach((f, idx) => {
      const osc = this.ctx.createOscillator();
      const g = this.ctx.createGain();
      osc.type = idx === 0 ? 'sine' : 'triangle';
      osc.frequency.value = f;
      g.gain.setValueAtTime(0.0001, now + idx * 0.06);
      g.gain.linearRampToValueAtTime(idx === 0 ? 0.34 : 0.16, now + 0.45 + idx * 0.06);
      g.gain.exponentialRampToValueAtTime(0.0008, now + 4.0);
      osc.connect(g).connect(this.master);
      osc.start(now + idx * 0.06);
      osc.stop(now + 4.15);
    });
  }

  stop() {
    this.enabled = false;
    clearInterval(this._timer);
    if (this.ctx && this.master) {
      const now = this.ctx.currentTime;
      this.master.gain.cancelScheduledValues(now);
      this.master.gain.linearRampToValueAtTime(0.0001, now + 0.4);
    }
  }
}
