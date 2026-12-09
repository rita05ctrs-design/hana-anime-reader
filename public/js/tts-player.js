export const VOICE_PRESETS = [
  {
    id: 'hana-ava-pure',
    label: 'Hana · Ultra-Fluide HD (Ava Gen-3)',
    voice: 'en-US-AvaMultilingualNeural',
    animeFx: false,
    formantRatio: 1.0,
    pitchMedian: 225,
    pitchRange: 1.0,
    baseRateBoost: 4,
    badge: 'La + Fluide ✨',
    desc: 'Voix neuronale Gen-3 HD 100 % pure sans aucun filtre : respiration humaine, souriante, ultra-fluide et expressive',
  },
  {
    id: 'hana-ava-anime',
    label: 'Hana · Anime Douce HD',
    voice: 'en-US-AvaMultilingualNeural',
    animeFx: true,
    formantRatio: 1.06,
    pitchMedian: 252,
    pitchRange: 1.13,
    baseRateBoost: 5,
    badge: 'Anime Doux 🌸',
    desc: 'Même fluidité humaine d’Ava HD avec une touche anime douce et lumineuse (zéro effet robotique)',
  },
  {
    id: 'emma-pure',
    label: 'Emma · Pétillante & Naturelle HD',
    voice: 'en-US-EmmaMultilingualNeural',
    animeFx: false,
    formantRatio: 1.0,
    pitchMedian: 225,
    pitchRange: 1.0,
    baseRateBoost: 4,
    badge: 'HD Gen-3 💫',
    desc: 'Voix Gen-3 HD enjouée, claire et très vivante — zéro filtre, zéro grain métallique',
  },
  {
    id: 'emma-anime',
    label: 'Emma · Héroïne Anime HD',
    voice: 'en-US-EmmaMultilingualNeural',
    animeFx: true,
    formantRatio: 1.06,
    pitchMedian: 256,
    pitchRange: 1.14,
    baseRateBoost: 5,
    badge: 'Enjouée',
    desc: 'Intonation enthousiaste d’Emma HD légèrement rehaussée façon héroïne d’anime',
  },
  {
    id: 'yui-kawaii-hd',
    label: 'Yui · Kawaii Lumineuse HD',
    voice: 'en-US-AvaMultilingualNeural',
    animeFx: true,
    formantRatio: 1.10,
    pitchMedian: 270,
    pitchRange: 1.20,
    baseRateBoost: 6,
    badge: 'Kawaii',
    desc: 'Timbre plus jeune et kawaii basé sur l’acting naturel d’Ava Gen-3 HD',
  },
  {
    id: 'shino-fr-pure',
    label: 'Shino · 100 % Française Pure',
    voice: 'fr-BE-CharlineNeural',
    animeFx: false,
    formantRatio: 1.0,
    pitchMedian: 215,
    pitchRange: 1.0,
    baseRateBoost: 4,
    badge: 'Native FR',
    desc: 'Voix française native pure et douce, sans aucune transformation',
  },
];

const CAST_VOICE_MAP = {
  'VÉRONIQUE': { voice: 'en-US-EmmaMultilingualNeural', animeFx: false, formantRatio: 1.0, pitchMedian: 225, pitchRange: 1.0 },
  'ANNETTE':   { voice: 'en-US-AvaMultilingualNeural', animeFx: false, formantRatio: 1.0, pitchMedian: 225, pitchRange: 1.0 },
  'MICHEL':    { voice: 'fr-FR-YvesNeural', animeFx: false, formantRatio: 1.0, pitchMedian: 140, pitchRange: 1.0 },
  'ALAIN':     { voice: 'fr-BE-GerardNeural', animeFx: false, formantRatio: 1.0, pitchMedian: 135, pitchRange: 1.0 },
};

export class NeuralTTSPlayer {
  constructor(opts = {}) {
    this.onStart = opts.onStart || (() => {});
    this.onWord = opts.onWord || (() => {});
    this.onAudioLevel = opts.onAudioLevel || (() => {});
    this.onEnd = opts.onEnd || (() => {});
    this.onError = opts.onError || (() => {});

    this.settings = {
      presetId: 'hana-ava-pure',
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
    if (partial.provider !== undefined) localStorage.setItem('hana_tts_provider', this.settings.provider);
    if (partial.apiKey !== undefined) localStorage.setItem('hana_tts_apikey', this.settings.apiKey);
    if (partial.customVoiceId !== undefined) localStorage.setItem('hana_tts_voiceid', this.settings.customVoiceId);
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

  _computeProsody(text, isNarration) {
    if (!this.settings.dynamicProsody) return { rateDelta: 0 };
    const t = (text || '').trim();
    const low = t.toLowerCase();
    if (isNarration && /silence|flottement|temps|long/.test(low)) return { rateDelta: -6 };
    if (isNarration) return { rateDelta: -2 };
    if (/!/.test(t) && /merde|conne|abruti|furieu|hurle|tais-toi|carnage|vomi/.test(low)) return { rateDelta: 6 };
    if (/!/.test(t)) return { rateDelta: 4 };
    if (/\?/.test(t)) return { rateDelta: 2 };
    if (/pleure|triste|pauvre|désolé|malheur/.test(low)) return { rateDelta: -5 };
    return { rateDelta: 0 };
  }

  _resolveVoiceParams(text, speaker, isNarration = false) {
    const preset = this.getPreset();
    let voice = preset.voice;
    let animeFx = preset.animeFx;
    let formantRatio = preset.formantRatio;
    let pitchMedian = preset.pitchMedian;
    let pitchRange = preset.pitchRange;
    let ratePct = Math.round((this.settings.rate - 1.0) * 100) + (preset.baseRateBoost || 0);

    if (this.settings.castMode && !isNarration && speaker) {
      const upper = speaker.toUpperCase();
      for (const [key, cfg] of Object.entries(CAST_VOICE_MAP)) {
        if (upper.includes(key)) {
          voice = cfg.voice;
          animeFx = cfg.animeFx;
          formantRatio = cfg.formantRatio;
          pitchMedian = cfg.pitchMedian;
          pitchRange = cfg.pitchRange;
          break;
        }
      }
    }

    const offset = this.settings.pitchOffset || 0;
    if (offset !== 0) {
      animeFx = true;
      formantRatio = (preset.animeFx ? formantRatio : 1.0) + offset * 0.008;
      pitchMedian = (preset.animeFx ? pitchMedian : 225) + offset * 4.0;
      pitchRange = (preset.animeFx ? pitchRange : 1.04) + Math.max(0, offset) * 0.015;
    }

    const prosody = this._computeProsody(text, isNarration);
    ratePct += prosody.rateDelta;

    const rateClamped = Math.max(-40, Math.min(75, Math.round(ratePct)));
    const rateStr = `${rateClamped >= 0 ? '+' : ''}${rateClamped}%`;

    const usePro = this.settings.provider !== 'edge' && Boolean((this.settings.apiKey || '').trim());

    return {
      provider: usePro ? this.settings.provider : 'edge',
      apiKey: usePro ? this.settings.apiKey.trim() : '',
      customVoiceId: usePro ? (this.settings.customVoiceId || '').trim() : '',
      voice,
      rateStr,
      pitchStr: '+0Hz',
      animeFx,
      formantRatio: Number(Math.max(0.95, Math.min(1.13, formantRatio)).toFixed(3)),
      pitchMedian: Number(Math.max(185, Math.min(282, pitchMedian)).toFixed(1)),
      pitchRange: Number(Math.max(0.98, Math.min(1.24, pitchRange)).toFixed(2)),
    };
  }

  _cacheKey(text, p) {
    return `${p.provider}|${p.customVoiceId}|${p.voice}|${p.rateStr}|${p.animeFx}|${p.formantRatio}|${p.pitchMedian}|${p.pitchRange}|${text}`;
  }

  async fetchTTS(text, speaker = null, isNarration = false) {
    const clean = (text || '').trim();
    if (!clean) return null;
    const p = this._resolveVoiceParams(clean, speaker, isNarration);
    const key = this._cacheKey(clean, p);

    if (this.cache.has(key)) {
      return this.cache.get(key);
    }

    const promise = (async () => {
      const resp = await fetch('/api/tts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          text: clean,
          voice: p.voice,
          rate: p.rateStr,
          pitch: p.pitchStr,
          anime_fx: p.animeFx,
          formant_ratio: p.formantRatio,
          pitch_median: p.pitchMedian,
          pitch_range: p.pitchRange,
          provider: p.provider,
          api_key: p.apiKey || null,
          custom_voice_id: p.customVoiceId || null,
        }),
      });
      if (!resp.ok) {
        const errObj = await resp.json().catch(() => ({}));
        throw new Error(errObj.detail || `TTS HTTP ${resp.status}`);
      }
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
      console.warn('TTS error:', err);
      this.onError(err);
      this._speakBrowserFallback(clean, meta, token);
    }
  }

  _speakBrowserFallback(text, meta, token) {
    if (!('speechSynthesis' in window)) {
      this.playing = false;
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
