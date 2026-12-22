const fs = require('fs');
const path = require('path');
const vm = require('vm');

const root = path.resolve(__dirname, '..', '..');
const source = fs.readFileSync(path.join(root, 'static/notification-worker.js'), 'utf8');

const calls = {
  generated: [],
  played: [],
  webSpeech: [],
  imports: [],
  objectUrls: [],
  revoked: [],
  emitted: [],
  ducks: [],
};

class FakeAudio {
  constructor(url) {
    this.url = url;
    this.volume = 1;
    this.playbackRate = 1;
    this.onended = null;
    this.onerror = null;
  }

  play() {
    calls.played.push({ url: this.url, volume: this.volume, playbackRate: this.playbackRate });
    setTimeout(() => {
      if (this.onended) this.onended();
    }, 0);
    return Promise.resolve();
  }

  pause() {}
}

function SpeechSynthesisUtterance(text) {
  this.text = text;
}

const context = {
  console,
  setTimeout,
  clearTimeout,
  navigator: {},
  Audio: FakeAudio,
  SpeechSynthesisUtterance,
  URL: {
    createObjectURL(blob) {
      const url = `blob:${blob.id || calls.objectUrls.length}`;
      calls.objectUrls.push({ url, blob });
      return url;
    },
    revokeObjectURL(url) {
      calls.revoked.push(url);
    },
  },
  document: {
    createElement: () => ({
      className: '',
      style: {},
      children: [],
      appendChild(child) { this.children.push(child); },
      setAttribute() {},
      addEventListener() {},
    }),
    body: { appendChild() {} },
  },
  window: {
    speechSynthesis: {
      getVoices: () => [{ name: 'Samantha', voiceURI: 'samantha-uri', lang: 'en-US' }],
      speak: (utterance) => {
        calls.webSpeech.push(utterance.text);
        if (utterance.onend) setTimeout(utterance.onend, 0);
      },
      cancel() {},
    },
    matchMedia: () => ({ matches: false }),
    localStorage: { getItem: () => null, setItem() {} },
    ambientAudio: {
      _holdAmbientDuck(depth) {
        calls.ducks.push({ type: 'hold', depth });
        let released = false;
        return () => {
          if (released) return;
          released = true;
          calls.ducks.push({ type: 'release', depth });
        };
      },
    },
  },
};
context.globalThis = context;
context.window.window = context.window;
context.window.document = context.document;
context.window.navigator = context.navigator;
context.window.Audio = FakeAudio;
context.window.URL = context.URL;
context.window.SpeechSynthesisUtterance = SpeechSynthesisUtterance;
context.window.Paradee = {
  voices: [{ value: 'heart_v3' }, { value: 'everly' }],
  async load({ value: voice }) {
    calls.imports.push(voice);
    return {
      sampleRate: 24000,
      async synth(text) {
        calls.generated.push({ text, opts: { voice } });
        return { id: voice + text };
      },
    };
  },
  wav: samples => samples,
};

vm.createContext(context);
vm.runInContext(fs.readFileSync(path.join(root, 'static/speech-text.js'), 'utf8'), context);
vm.runInContext(source, context);

const runtime = context.window.NotificationWorkers;

async function waitFor(predicate, timeoutMs = 1000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    if (predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  throw new Error('Timed out waiting for runtime condition');
}

(async () => {
  const original = Object.freeze({
    enabled: true,
    engine: 'paradee',
    voice: 'everly',
    text: 'PR #142 needs CI',
    rate: 1.2,
    volume: 0.42,
  });
  runtime.speak(original, {
    slot: 3,
    worker: { name: 'Paradee Notify' },
  });

  await waitFor(() => calls.generated.length === 1 && calls.played.length === 1 && calls.ducks.length === 2);

  if (calls.imports[0] !== 'everly') {
    throw new Error(`Expected Paradee import, got ${calls.imports[0]}`);
  }
  if (calls.generated[0].text !== 'Pull request one hundred forty two needs C I') {
    throw new Error('Paradee did not receive rendered speech text');
  }
  if (calls.generated[0].opts.voice !== 'everly') {
    throw new Error(`Expected selected Paradee voice everly, got ${calls.generated[0].opts.voice}`);
  }
  if (calls.played[0].volume !== 0.42) {
    throw new Error(`Expected generated audio volume 0.42, got ${calls.played[0].volume}`);
  }
  if (calls.played[0].playbackRate !== 1.2) {
    throw new Error(`Expected generated audio playbackRate 1.2, got ${calls.played[0].playbackRate}`);
  }
  if (calls.webSpeech.length) {
    throw new Error('Paradee engine unexpectedly used Web Speech');
  }
  if (calls.ducks[0].type !== 'hold' || calls.ducks[0].depth !== 6 || calls.ducks[1].type !== 'release') {
    throw new Error('Generated speech did not duck and restore ambient audio');
  }

  runtime.speak({
    enabled: true,
    engine: 'paradee',
    voice: 'not-real',
    text: 'Fallback voice',
    volume: 1,
  }, {
    slot: 3,
    worker: { name: 'Paradee Notify' },
  });

  await waitFor(() => calls.generated.length === 2 && calls.ducks.length === 4);
  if (calls.generated[1].opts.voice !== 'heart_v3') {
    throw new Error(`Expected invalid Paradee voice to fall back to heart_v3, got ${calls.generated[1].opts.voice}`);
  }

  const handlers = {};
  runtime._attached = false;
  runtime.init({
    on(event, handler) { handlers[event] = handler; },
    emit(event, payload) { calls.emitted.push({ event, payload }); },
  });
  handlers['notification:fire']({
    id: 'delivery-1',
    workspaceId: 'ws-test',
    slot: 7,
    worker: { name: 'Paradee Notify' },
    ticket: { id: 'ticket-1', title: 'Ticket 1' },
    channels: {
      toast: { enabled: false },
      sound: { enabled: false },
      flash: { enabled: false },
      speech: {
        enabled: true,
        engine: 'paradee',
        voice: 'everly',
        text: 'Delivery handshake',
        rate: 1,
        volume: 1,
      },
    },
    policy: { cooldown_ms: 0, dedupe_window_ms: 0 },
  });

  await waitFor(() => calls.emitted.length === 1);
  if (calls.emitted[0].event !== 'notification:complete') {
    throw new Error(`Expected notification:complete, got ${calls.emitted[0].event}`);
  }
  if (calls.emitted[0].payload.delivery_id !== 'delivery-1') {
    throw new Error('Completion payload did not include delivery id');
  }
  if (calls.emitted[0].payload.task_id !== 'ticket-1') {
    throw new Error('Completion payload did not include ticket id');
  }
  if (calls.ducks.length !== 6 || calls.ducks.filter(item => item.type === 'hold').length !== 3 || calls.ducks.filter(item => item.type === 'release').length !== 3) {
    throw new Error(`Expected generated speech duck holds to be balanced, got ${JSON.stringify(calls.ducks)}`);
  }

  calls.emitted.length = 0;
  runtime.addToast = () => new Promise(() => {});
  runtime.playSound = () => new Promise(() => {});
  runtime.flash = () => new Promise(() => {});
  handlers['notification:fire']({
    id: 'delivery-2',
    workspaceId: 'ws-test',
    slot: 8,
    worker: { name: 'Nonblocking Notify' },
    ticket: { id: 'ticket-2', title: 'Ticket 2' },
    channels: {
      toast: { enabled: true, text: 'Toast should not block', duration_ms: 30000 },
      sound: { enabled: true, effect: 'done' },
      flash: { enabled: true, sequence: [{ color: '#00ff88', duration_ms: 500 }] },
      speech: { enabled: false },
    },
    policy: { cooldown_ms: 0, dedupe_window_ms: 0 },
  });

  await waitFor(() => calls.emitted.length === 1, 250);
  if (calls.emitted[0].payload.delivery_id !== 'delivery-2') {
    throw new Error('Toast/sound/flash-only delivery did not complete immediately');
  }

  const assert = require('node:assert/strict');
  const speech = { engine: 'paradee', voice: 'heart_v4', text: 'Test MCP recovery' };
  context.window.Paradee.voices.push({ value: 'heart_v4' });
  context.window.Paradee.load = async () => { throw new Error('Voice unavailable'); };
  await assert.rejects(runtime.speak(speech, { slot: 4 }), /Voice unavailable/);
  assert.deepEqual(calls.webSpeech, []);
  await runtime.speak({ ...speech, engine: 'default' }, { slot: 4 });
  assert.deepEqual(calls.webSpeech, ['Test M C P recovery']);
  await runtime.speak({ engine: 'web-speech', text: 'CI failed on codex/fix-tts.' }, { slot: 'mcp' });
  assert.equal(calls.webSpeech[1], 'C I failed on codex slash fix T T S.');

  let finishLoad;
  context.window.Paradee.load = () => new Promise(resolve => { finishLoad = resolve; });
  const pending = runtime.speak(speech, { slot: 4 });
  runtime.stopSpeech();
  finishLoad({ synth: () => assert.fail('Cancelled load must not speak') });
  await pending;
  assert.equal(calls.played.length, 3);
  assert.equal(calls.revoked.length, 3);
  process.stdout.write(JSON.stringify(calls, null, 2));
})().catch(err => {
  console.error(err);
  process.exit(1);
});
