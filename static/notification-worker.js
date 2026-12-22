/**
 * Notification worker client runtime.
 *
 * Handles the server's notification:fire intent with local, best-effort
 * delivery. This module deliberately keeps its own toast stack and settings so
 * workflow-stage notifications cannot flood system toasts.
 */
(function () {
  const STORAGE_KEY = 'bullpen.notificationWorkers';
  const MAX_TOASTS = 20;
  const VISIBLE_TOASTS = 3;
  const GLOBAL_START_GAP_MS = 250;
  const MODEL_LOAD_TIMEOUT_MS = 20000;
  const PLAYBACK_STALL_MS = 110000;

  function workerKeyFor(payload) {
    return JSON.stringify([payload.workspaceId, payload.slot ?? payload.worker?.name]);
  }
  const DEFAULT_FLAGS = {
    enabled: true,
    toasts: true,
    sounds: true,
    speech: true,
    flash: true,
    reducedMotionFlash: false,
  };

  const SOUND_METHODS = {
    toast: 'playToast',
    start: 'playStart',
    done: 'playDone',
    move: 'playMove',
    warning: 'playWarning',
    error: 'playError',
    spawn: 'playSpawn',
    despawn: 'playDespawn',
    success: 'playSuccess',
    confirm: 'playConfirm',
    cancel: 'playCancel',
    attention: 'playAttention',
    alert: 'playAlert',
    critical: 'playCritical',
    ready: 'playReady',
    complete: 'playComplete',
    bell: 'playBell',
    ping: 'playPing',
    pong: 'playPong',
    tick: 'playTick',
    double_tick: 'playDoubleTick',
    pulse: 'playPulse',
    scan: 'playScan',
    sweep: 'playSweep',
    pop: 'playPop',
    zap: 'playZap',
    knock: 'playKnock',
    ripple: 'playRipple',
    upload: 'playUpload',
    download: 'playDownload',
    klaxon: 'playKlaxon',
    siren: 'playSiren',
    pulsed_siren: 'playPulsedSiren',
    euro_siren: 'playEuroSiren',
    air_raid: 'playAirRaid',
    evacuation: 'playEvacuation',
  };

  function loadFlags() {
    try {
      const parsed = JSON.parse(localStorage.getItem(STORAGE_KEY) || '{}');
      return { ...DEFAULT_FLAGS, ...(parsed && typeof parsed === 'object' ? parsed : {}) };
    } catch (_err) {
      return { ...DEFAULT_FLAGS };
    }
  }

  function saveFlags(flags) {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(flags));
    } catch (_err) {}
  }

  const NotificationWorkers = {
    flags: loadFlags(),
    _attached: false,
    _toasts: [],
    _toastRoot: null,
    _flashRoot: null,
    _recent: new Map(),
    _workerCooldowns: new Map(),
    _lastStart: 0,
    _speechQueue: [],
    _activeSpeech: null,
    get _speaking() { return !!this._activeSpeech; },
    _socket: null,
    _activeDeliveries: new Map(),
    _paradeeModels: new Map(),
    _speechGeneration: 0,

    getFlags() {
      return { ...this.flags };
    },

    setFlag(key, value) {
      if (!(key in DEFAULT_FLAGS)) return;
      this.flags[key] = !!value;
      saveFlags(this.flags);
      if ((key === 'speech' || key === 'enabled') && !this.flags[key]) this.stopSpeech();
      this.renderToasts();
    },

    resetFlags() {
      this.flags = { ...DEFAULT_FLAGS };
      saveFlags(this.flags);
      this.renderToasts();
    },

    stopSpeech() {
      // Also invalidate speech scheduled inside the notification start gap.
      this._speechGeneration++;
      for (const item of this._speechQueue.splice(0)) item.resolve();
      if (this._activeSpeech) this._cancelSpeech(this._activeSpeech);
    },

    _cancelSpeech(item) {
      if (this._activeSpeech === item) {
        this._activeSpeech = null;
        item.stopPlayback?.();
      } else {
        this._speechQueue = this._speechQueue.filter(other => other !== item);
      }
      item.resolve();
      this._drainSpeech();
    },

    init(socket) {
      if (!socket || this._attached) return;
      this._attached = true;
      this._socket = socket;
      socket.on('notification:fire', payload => this.handle(payload));
      socket.on('notification:cancel', payload => this.cancelDelivery(payload));
    },

    handle(payload) {
      if (!payload || typeof payload !== 'object') return;
      const id = String(payload.id || payload.delivery_id || '');
      if (id && this._activeDeliveries.has(id)) return;
      if (!this.flags.enabled || this._shouldDedupe(payload)) {
        this.completeDelivery(payload);
        return;
      }
      const generation = this._speechGeneration;
      const delivery = { payload };
      if (id) this._activeDeliveries.set(id, delivery);
      const run = async () => {
        this._lastStart = Date.now();
        let failure;
        try {
          if (this.flags.enabled) await this._deliver(payload, generation);
        } catch (err) {
          failure = err?.message || String(err || 'delivery failed');
        }
        // Worker Stop has already cleared the server's pending delivery.
        if (id && this._activeDeliveries.get(id) !== delivery) return;
        if (id) this._activeDeliveries.delete(id);
        this.completeDelivery(payload, failure ? 'failed' : 'complete', failure);
      };
      const delay = GLOBAL_START_GAP_MS - (Date.now() - this._lastStart);
      if (delay > 0) delivery.timer = setTimeout(run, delay);
      else run();
    },

    completeDelivery(payload, status = 'complete', error = '') {
      if (!this._socket || !payload) return;
      if (payload.ephemeral) return;
      const deliveryId = String(payload.id || payload.delivery_id || '');
      this._socket.emit('notification:complete', {
        workspaceId: payload.workspaceId,
        delivery_id: deliveryId,
        slot: payload.slot,
        task_id: payload.ticket?.id || payload.task_id || '',
        status,
        error,
      });
    },

    cancelDelivery(payload) {
      const deliveryId = String(payload?.delivery_id || payload?.id || '');
      if (!deliveryId) return;
      const delivery = this._activeDeliveries.get(deliveryId);
      if (!delivery) return;
      this._activeDeliveries.delete(deliveryId);
      clearTimeout(delivery.timer);
      const item = [this._activeSpeech, ...this._speechQueue].find(entry => entry?.payload === delivery.payload);
      if (item) this._cancelSpeech(item);
    },

    _shouldDedupe(payload) {
      const policy = payload.policy || {};
      const now = Date.now();
      const workerKey = workerKeyFor(payload);
      const cooldownMs = Math.max(0, Number(policy.cooldown_ms || 0));
      const lastWorker = this._workerCooldowns.get(workerKey) || 0;
      if (cooldownMs && now - lastWorker < cooldownMs) return true;
      this._workerCooldowns.set(workerKey, now);

      const toastText = payload.channels?.toast?.text || '';
      const speechText = payload.channels?.speech?.text || '';
      const dedupeText = toastText || speechText || payload.ticket?.title || '';
      const dedupeKey = `${workerKey}:${payload.ticket?.id || ''}:${dedupeText}`;
      const dedupeWindowMs = Math.max(0, Number(policy.dedupe_window_ms || 0));
      const lastSame = this._recent.get(dedupeKey) || 0;
      if (dedupeWindowMs && now - lastSame < dedupeWindowMs) return true;
      this._recent.set(dedupeKey, now);
      return false;
    },

    async _deliver(payload, generation) {
      const channels = payload.channels || {};
      if (channels.toast?.enabled && this.flags.toasts) this.addToast(payload);
      if (channels.sound?.enabled && this.flags.sounds) this.playSound(channels.sound);
      if (channels.flash?.enabled && this.flags.flash) this.flash(channels.flash);
      if (channels.speech?.enabled && this.flags.speech && generation === this._speechGeneration) {
        await this.speak(channels.speech, payload);
      }
    },

    ensureToastRoot() {
      if (this._toastRoot) return this._toastRoot;
      const root = document.createElement('div');
      root.className = 'notification-worker-toast-container';
      root.setAttribute('aria-live', 'polite');
      root.setAttribute('aria-label', 'Notification worker messages');
      document.body.appendChild(root);
      this._toastRoot = root;
      return root;
    },

    addToast(payload) {
      const toast = payload.channels?.toast || {};
      const id = payload.id || `notification-${Date.now()}-${Math.random().toString(16).slice(2)}`;
      const item = {
        id,
        text: String(toast.text || payload.ticket?.title || 'Notification'),
        worker: String(payload.worker?.name || 'Notification worker'),
        variant: String(toast.variant || 'stage'),
      };
      this._toasts.push(item);
      this._toasts = this._toasts.slice(-MAX_TOASTS);
      this.renderToasts();
      const duration = Math.max(1000, Math.min(Number(toast.duration_ms || 6000), 30000));
      return new Promise(resolve => {
        setTimeout(() => {
          this.dismissToast(id);
          resolve();
        }, duration);
      });
    },

    dismissToast(id) {
      this._toasts = this._toasts.filter(toast => toast.id !== id);
      this.renderToasts();
    },

    renderToasts() {
      const root = this.ensureToastRoot();
      root.innerHTML = '';
      if (!this.flags.enabled || !this.flags.toasts) return;
      for (const toast of this._toasts.slice(-VISIBLE_TOASTS)) {
        const el = document.createElement('div');
        el.className = `notification-worker-toast notification-worker-toast--${toast.variant}`;

        const icon = document.createElement('span');
        icon.className = 'notification-worker-toast-icon';
        icon.textContent = '!';
        el.appendChild(icon);

        const body = document.createElement('span');
        body.className = 'notification-worker-toast-body';
        const title = document.createElement('span');
        title.className = 'notification-worker-toast-title';
        title.textContent = toast.worker;
        const text = document.createElement('span');
        text.className = 'notification-worker-toast-text';
        text.textContent = toast.text;
        body.appendChild(title);
        body.appendChild(text);
        el.appendChild(body);

        const close = document.createElement('button');
        close.type = 'button';
        close.className = 'notification-worker-toast-close';
        close.setAttribute('aria-label', 'Dismiss notification');
        close.textContent = 'x';
        close.addEventListener('click', () => this.dismissToast(toast.id));
        el.appendChild(close);
        root.appendChild(el);
      }
      if (window.renderLucideIcons) window.renderLucideIcons(root);
    },

    playSound(sound) {
      if (!window.ambientAudio) return Promise.resolve();
      const method = SOUND_METHODS[String(sound.effect || 'done')] || 'playDone';
      const rawRepeat = Number(sound.repeat_count ?? 1);
      const rawGap = Number(sound.gap_ms ?? 250);
      const rawVolume = Number(sound.volume ?? 1);
      const repeat = Number.isFinite(rawRepeat) ? Math.max(1, Math.min(rawRepeat, 5)) : 1;
      const gap = Number.isFinite(rawGap) ? Math.max(100, Math.min(rawGap, 2000)) : 250;
      const volume = Number.isFinite(rawVolume) ? Math.max(0, Math.min(rawVolume, 1)) : 1;
      const originalVolume = typeof window.ambientAudio.getVolume === 'function'
        ? window.ambientAudio.getVolume()
        : null;
      for (let i = 0; i < repeat; i += 1) {
        setTimeout(() => {
          try { window.ambientAudio.unlock(); } catch (_err) {}
          try { window.ambientAudio._duckAmbient?.(6, 300); } catch (_err) {}
          try { window.ambientAudio.setVolume?.(volume); } catch (_err) {}
          try { window.ambientAudio[method]?.(); } catch (_err) {}
        }, i * gap);
      }
      return new Promise(resolve => setTimeout(() => {
        if (originalVolume !== null) {
          try { window.ambientAudio.setVolume?.(originalVolume); } catch (_err) {}
        }
        resolve();
      }, ((repeat - 1) * gap) + 350));
    },

    speak(speech, payload) {
      const text = window.normalizeSpeechText(speech.text);
      if (!text) return Promise.resolve();
      const workerKey = workerKeyFor(payload);
      // Only supersede waiting updates from the same worker. Each MCP call
      // is independent even though they share the synthetic "mcp" slot.
      if (!payload.ephemeral) {
        const previous = this._speechQueue.find(item => item.workerKey === workerKey);
        if (previous) this._cancelSpeech(previous);
      }
      return new Promise((resolve, reject) => {
        this._speechQueue.push({ speech: { ...speech, text }, workerKey, payload, resolve, reject });
        if (this._speechQueue.length > 3) this._speechQueue.shift().resolve();
        this._drainSpeech();
      });
    },

    async _drainSpeech() {
      if (this._activeSpeech || !this._speechQueue.length) return;
      const item = this._speechQueue.shift();
      this._activeSpeech = item;
      const { speech } = item;
      try {
        if (speech.engine === 'web-speech') {
          await this._speakWebSpeech(item);
        } else {
          try {
            await this._speakParadee(item);
          } catch (err) {
            if (this._activeSpeech !== item) return;
            if (speech.engine !== 'default') throw err;
            await this._speakWebSpeech(item);
          }
        }
        item.resolve();
      } catch (err) {
        item.reject(err);
      } finally {
        if (this._activeSpeech === item) {
          this._activeSpeech = null;
          this._drainSpeech();
        }
      }
    },

    async loadParadee(id) {
      const { voices, load } = window.Paradee;
      const voice = voices.find(item => item.value === id) || voices[0];
      // Keep two recent models warm without retaining eleven WASM heaps.
      const cache = this._paradeeModels;
      const pending = cache.get(voice.value) || this._loadWithTimeout(load(voice));
      cache.delete(voice.value);
      cache.set(voice.value, pending);
      if (cache.size > 2) cache.delete(cache.keys().next().value);
      try {
        return await pending;
      } catch (err) {
        if (cache.get(voice.value) === pending) cache.delete(voice.value);
        throw err;
      }
    },

    async _loadWithTimeout(promise) {
      let timer;
      try {
        return await Promise.race([promise, new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error('Paradee voice load timed out')), MODEL_LOAD_TIMEOUT_MS);
        })]);
      } finally {
        clearTimeout(timer);
      }
    },

    async _speakParadee(item) {
      const { speech } = item;
      const tts = await this.loadParadee(speech.voice);
      if (this._activeSpeech !== item) return;
      const samples = await tts.synth(speech.text);
      if (this._activeSpeech !== item) return;
      const url = URL.createObjectURL(window.Paradee.wav(samples, tts.sampleRate));
      try {
        const audio = new Audio(url);
        audio.volume = Math.max(0, Math.min(Number(speech.volume ?? 1), 1));
        audio.playbackRate = Math.max(0.5, Math.min(Number(speech.rate ?? 1), 2));
        this._currentAudio = audio;
        try {
          await this._playSpeech(item, audio, 'onended', () => audio.play(), () => audio.pause());
        } catch (err) {
          // WebKit can reject even local blob URLs when the browser is offline.
          // Do not retry autoplay denials or replay partially heard speech.
          if (this._activeSpeech !== item || err.name !== 'NotSupportedError' ||
              audio.currentTime > 0 || !window.AudioContext) throw err;
          await this._playSamples(item, samples, tts.sampleRate, audio);
        }
      } finally {
        URL.revokeObjectURL(url);
      }
    },

    async _playSamples(item, samples, rate, audio) {
      const context = new window.AudioContext();
      try {
        const source = context.createBufferSource();
        source.buffer = context.createBuffer(1, samples.length, rate);
        source.buffer.copyToChannel(samples, 0);
        source.playbackRate.value = audio.playbackRate;
        const gain = context.createGain();
        gain.gain.value = audio.volume;
        source.connect(gain);
        gain.connect(context.destination);
        await this._playSpeech(item, source, 'onended', () => {
          source.start();
          return context.resume();
        }, () => source.stop());
      } finally {
        context.close().catch(() => {});
      }
    },

    // Browser APIs can omit the end event on cancellation. Use a single
    // settlement path for cancellation, errors, late events and duck release.
    _playSpeech(item, player, endEvent, start, stop) {
      return new Promise((resolve, reject) => {
        const releaseDuck = this._startAmbientSpeechDuck();
        let timer;
        const progressEvent = endEvent === 'onended' ? 'ontimeupdate' : 'onboundary';
        const timeout = player.buffer?.duration
          ? Math.max(PLAYBACK_STALL_MS, player.buffer.duration * 1000 / player.playbackRate.value + 10000)
          : PLAYBACK_STALL_MS;
        const finish = (error, cancel = false) => {
          if (item.stopPlayback !== cancelPlayback) return;
          item.stopPlayback = null;
          clearTimeout(timer);
          player[progressEvent] = player[endEvent] = player.onerror = null;
          if (this._currentAudio === player) this._currentAudio = null;
          if (cancel || error) {
            try { stop(); } catch (_err) {}
          }
          try { releaseDuck(); } catch (_err) {}
          if (error) reject(error);
          else resolve();
        };
        const cancelPlayback = () => finish(null, true);
        item.stopPlayback = cancelPlayback;
        const resetTimeout = () => {
          clearTimeout(timer);
          timer = setTimeout(() => finish(new Error('Speech playback timed out')), timeout);
        };
        player[progressEvent] = resetTimeout;
        resetTimeout();
        player[endEvent] = () => finish();
        player.onerror = event => {
          const error = new Error(event?.error || 'Speech playback failed');
          if (player.error?.code === 4) error.name = 'NotSupportedError';
          finish(error);
        };
        try {
          start()?.catch?.(err => finish(err));
        } catch (err) {
          finish(err);
        }
      });
    },

    _startAmbientSpeechDuck() {
      const audio = window.ambientAudio;
      if (!audio || typeof audio._holdAmbientDuck !== 'function') return () => {};
      try {
        return audio._holdAmbientDuck(6);
      } catch (_err) {
        return () => {};
      }
    },

    _speakWebSpeech(item) {
      const { speech } = item;
      const synth = window.speechSynthesis;
      if (!synth || typeof SpeechSynthesisUtterance === 'undefined') throw new Error('Web Speech is unavailable');
      const utterance = new SpeechSynthesisUtterance(speech.text);
      utterance.rate = Math.max(0.5, Math.min(Number(speech.rate ?? 1), 2));
      utterance.volume = Math.max(0, Math.min(Number(speech.volume ?? 1), 1));
      if (speech.engine === 'web-speech' && speech.voice) {
        const voice = synth.getVoices().find(v => v.name === speech.voice || v.voiceURI === speech.voice);
        if (voice) {
          utterance.voice = voice;
          utterance.lang = voice.lang;
        }
      }
      return this._playSpeech(item, utterance, 'onend', () => synth.speak(utterance), () => synth.cancel());
    },

    flash(flash) {
      const prefersReduced = window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches;
      if (prefersReduced && !this.flags.reducedMotionFlash) return Promise.resolve();
      const sequence = Array.isArray(flash.sequence) ? flash.sequence.slice(0, 6) : [];
      if (!sequence.length) return Promise.resolve();
      const opacity = Math.max(0, Math.min(Number(flash.opacity ?? 0.35), 0.5));
      const root = this.ensureFlashRoot();
      let offset = 0;
      for (const step of sequence) {
        const duration = Math.max(50, Math.min(Number(step.duration_ms || 180), 1000));
        const color = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(String(step.color || ''))
          ? String(step.color)
          : '#facc15';
        setTimeout(() => {
          root.style.background = color;
          root.style.opacity = String(opacity);
        }, offset);
        offset += duration;
        setTimeout(() => {
          root.style.opacity = '0';
        }, offset);
        offset += Math.max(120, duration);
        if (offset > 3000) break;
      }
      return new Promise(resolve => setTimeout(resolve, offset));
    },

    ensureFlashRoot() {
      if (this._flashRoot) return this._flashRoot;
      const root = document.createElement('div');
      root.className = 'notification-worker-flash';
      document.body.appendChild(root);
      this._flashRoot = root;
      return root;
    },
  };

  window.NotificationWorkers = NotificationWorkers;
  window.NOTIFICATION_WORKER_FLAGS_DEFAULTS = { ...DEFAULT_FLAGS };
})();
