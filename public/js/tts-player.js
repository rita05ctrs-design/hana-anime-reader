export const VOICE_PRESETS = [
  {
    id: 'hana-itsuki',
    label: 'Itsuki · Ultra-Mignonne Anime ✨',
    voice: 'en-US-AvaMultilingualNeural',
    tapeFactor: 1.26,
    baseRateBoost: 2,
    badge: 'Style Itsuki 🌸',
    desc: 'Voix d’héroïne d’anime douce, aiguë et ultra-mignonne (style Itsuki Nakano VF), zéro effet robotique',
  },
  {
    id: 'yui-ultra-kawaii',
    label: 'Yui · Super Aiguë & Kawaii 🎀',
    voice: 'en-US-AvaMultilingualNeural',
    tapeFactor: 1.32,
    baseRateBoost: 3,
    badge: 'Ultra Aiguë 💫',
    desc: 'Encore plus aiguë, pétillante et mignonne, façon héroïne kawaii très expressive',
  },
  {
    id: 'emma-anime-joy',
    label: 'Emma · Anime Pétillante & Joyeuse 🌟',
    voice: 'en-US-EmmaMultilingualNeural',
    tapeFactor: 1.25,
    baseRateBoost: 3,
    badge: 'Énergique',
    desc: 'Timbre anime dynamique, joyeux et souriant façon doublage Crunchyroll VF',
  },
  {
    id: 'charline-kawaii-fr',
    label: 'Shino · 100 % Française Kawaii 🇫🇷',
    voice: 'fr-BE-CharlineNeural',
    tapeFactor: 1.25,
    baseRateBoost: 2,
    badge: '100 % FR',
    desc: 'Accent 100 % français natif avec timbre anime aigu, doux et cristallin',
  },
  {
    id: 'eloise-douce-fr',
    label: 'Éloïse · Jeune Fille Douce FR 🌷',
    voice: 'fr-FR-EloiseNeural',
    tapeFactor: 1.07,
    baseRateBoost: 2,
    badge: 'Douce FR',
    desc: 'Voix de jeune fille française naturellement douce, tendre et très apaisante',
  },
  {
    id: 'hana-ava-natural',
    label: 'Ava · Naturelle Posée (Sans Aigu)',
    voice: 'en-US-AvaMultilingualNeural',
    tapeFactor: 1.0,
    baseRateBoost: 3,
    badge: 'Naturelle',
    desc: 'Voix HD naturelle plus posée, si tu préfères une tonalité calme pour réviser',
  },
];

const CAST_VOICE_MAP = {
  'VÉRONIQUE': { voice: 'en-US-EmmaMultilingualNeural', tapeFactor: 1.18 },
  'ANNETTE':   { voice: 'en-US-AvaMultilingualNeural', tapeFactor: 1.26 },
  'MICHEL':    { voice: 'fr-FR-YvesNeural', tapeFactor: 1.0 },
  'ALAIN':     { voice: 'fr-BE-GerardNeural', tapeFactor: 1.0 },
};

export class NeuralTTSPlayer {
  constructor(opts = {}) {
    this.onStart = opts.onStart || (() => {});
    this.onWord = opts.onWord || (() => {});
    this.onAudioLevel = opts.onAudioLevel || (() => {});
    this.onEnd = opts.onEnd || (() => {});
    this.onError = opts.onError || (() => {});

    const savedPreset = localStorage.getItem('hana_voice_preset_v2');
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
    if (partial.presetId !== undefined) localStorage.setItem('hana_voice_preset_v2', this.settings.presetId);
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
    let tapeFactor = preset.tapeFactor ?? 1.26;
    let ratePct = Math.round((this.settings.rate - 1.0) * 100) + (preset.baseRateBoost || 0);

    if (this.settings.castMode && !isNarration && speaker) {
      const upper = speaker.toUpperCase();
      for (const [key, cfg] of Object.entries(CAST_VOICE_MAP)) {
        if (upper.includes(key)) {
          voice = cfg.voice;
          tapeFactor = cfg.tapeFactor;
          break;
        }
      }
    }

    // Smooth analog tape pitch adjustment from user slider (zero robotic buzz!)
    const offset = this.settings.pitchOffset || 0;
    if (offset !== 0) {
      tapeFactor = tapeFactor + offset * 0.024;
    }
    tapeFactor = Number(Math.max(0.88, Math.min(1.42, tapeFactor)).toFixed(3));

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
      tapeFactor,
    };
  }

  _cacheKey(text, p) {
    return `v4|${p.provider}|${p.customVoiceId}|${p.voice}|${p.rateStr}|${p.tapeFactor}|${text}`;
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
          tape_factor: p.tapeFactor,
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

// Cozy Anime Lo-Fi Study Music (HTML5 <audio> MP3 loop — works 100% on iPhone even in Silent Mode!)
export class AmbientStudyAudio {
  constructor() {
    this.audio = new Audio('/audio/lofi-anime.mp3');
    this.audio.loop = true;
    this.audio.preload = 'auto';
    this.audio.playsInline = true;
    this.audio.setAttribute('playsinline', '');
    this.audio.setAttribute('webkit-playsinline', '');
    this.audio.crossOrigin = 'anonymous';
    this.enabled = false;
    this.ducked = false;
    this.baseVolume = 0.78;
    this.duckVolume = 0.32;
    this._fadeRaf = null;
  }

  _targetVolume() {
    return this.ducked ? this.duckVolume : this.baseVolume;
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
      this.audio.volume = 0.08;
    } catch {}
    // Call .play() synchronously inside tap event so iOS Safari unlocks playback immediately!
    const playPromise = this.audio.play();
    this._fadeTo(this._targetVolume(), 700);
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
    this._fadeTo(0.001, 260, () => {
      if (!this.enabled) {
        try { this.audio.pause(); } catch {}
      }
    });
  }
}
