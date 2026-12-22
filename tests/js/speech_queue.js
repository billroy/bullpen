const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const turn = () => new Promise(resolve => setImmediate(resolve));

function setup() {
  const timers = new Map();
  const played = [], web = [], emitted = [], revoked = [];
  let ducks = 0;
  const context = vm.createContext({
    window: {
      Paradee: {
        voices: [{ value: 'heart_v3' }],
        load: async () => ({ synth: async text => text }),
        wav: samples => samples,
      },
      ambientAudio: { _holdAmbientDuck() { ducks++; return () => ducks--; } },
      speechSynthesis: { speak(u) { web.push(u); }, cancel() {} },
    },
    SpeechSynthesisUtterance: class { constructor(text) { this.text = text; } },
    Audio: class {
      constructor(url) { this.text = url; }
      play() { played.push(this); return Promise.resolve(); }
      pause() { this.paused = true; }
    },
    URL: { createObjectURL: text => text, revokeObjectURL: url => revoked.push(url) },
    setTimeout(fn, ms) { timers.set(fn, ms); return fn; },
    clearTimeout(fn) { timers.delete(fn); },
  });
  for (const script of ['speech-text', 'notification-worker']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../static', script + '.js'), 'utf8'), context);
  }
  const worker = context.window.NotificationWorkers;
  worker.init({ on() {}, emit(name, data) { emitted.push([data.delivery_id, data.status]); } });
  const speak = (text, slot, extra = {}) => worker.speak({ text }, { slot, ...extra });
  function fire(id, slot, engine = 'paradee') {
    worker._lastStart = 0;
    worker.handle({ id, slot, channels: { speech: { engine, enabled: true, text: id } } });
  }
  function expire(ms) {
    const timer = [...timers.keys()].find(fn => ms === 'gap' ? timers.get(fn) <= 250 : timers.get(fn) === ms);
    assert.ok(timer);
    timers.delete(timer);
    timer();
  }
  function idle() {
    assert.equal(ducks, 0);
    assert.equal(worker._speaking, false);
    assert.equal(worker._activeDeliveries.size, 0);
    assert.equal(worker._speechQueue.length, 0);
    assert.equal(timers.size, 0);
    assert.equal(revoked.length, played.length);
  }
  return { context, worker, played, web, emitted, speak, fire, expire, idle };
}

test('bounded FIFO coalesces waiting worker updates but preserves distinct workspaces and MCP calls', async () => {
  const { speak, played, idle } = setup();
  const pending = [speak('active', 1), speak('old', 2), speak('new', 2),
    speak('other', 2, { workspaceId: 'second' }), speak('first', 'mcp', { ephemeral: true })];
  await turn();
  assert.equal(played.length, 1);
  pending.push(speak('last', 'mcp', { ephemeral: true }));
  // Old was superseded, then new was evicted as the oldest of four waiting.
  await Promise.all([pending[1], pending[2]]);
  for (const expected of ['active', 'other', 'first', 'last']) {
    assert.equal(played.at(-1).text, expected);
    played.at(-1).onended();
    await turn();
  }
  await Promise.all(pending);
  idle();
});

test('targeted cancellation covers scheduled, waiting and playing deliveries independently', async () => {
  const { fire, worker, played, emitted, idle } = setup();
  fire('active', 1);
  worker.handle({ id: 'delayed', slot: 2, channels: { speech: { enabled: true, text: 'late' } } });
  worker.cancelDelivery({ delivery_id: 'delayed' });
  fire('queued', 3);
  fire('remaining', 4);
  await turn();
  const lateEnd = played[0].onended;
  worker.cancelDelivery({ delivery_id: 'queued' });
  assert.ok(!played[0].paused);
  worker.cancelDelivery({ delivery_id: 'active' });
  await turn();
  assert.ok(played[0].paused);
  assert.deepEqual(played.map(p => p.text), ['active', 'remaining']);
  lateEnd();
  assert.ok(worker._speaking);
  played[1].onended();
  await turn();
  assert.deepEqual(emitted, [['remaining', 'complete']]);
  idle();
});

test('blocked autoplay falls back once, cancellation settles without browser events', async () => {
  const { context, worker, web, fire, emitted, idle } = setup();
  const play = context.Audio.prototype.play;
  context.Audio.prototype.play = function () {
    play.call(this);
    return Promise.reject(new Error('autoplay denied'));
  };
  fire('fallback', 1, 'default');
  await turn();
  assert.equal(web.length, 1);
  const lateError = web[0].onerror;
  worker.stopSpeech();
  lateError({ error: 'canceled' });
  await turn();
  fire('explicit', 2);
  await turn();
  assert.equal(web.length, 1);
  assert.deepEqual(emitted, [['fallback', 'complete'], ['explicit', 'failed']]);
  idle();
});

test('stalled load, speech errors and missing end events unblock subsequent speech', async () => {
  const { context, worker, web, fire, played, emitted, expire, idle } = setup();
  const models = context.window.Paradee;
  const load = models.load;
  models.load = () => new Promise(() => {});
  fire('slow', 1, 'default');
  fire('retry', 2);
  expire(20000);
  await turn();
  models.load = load;
  web[0].onerror({ error: 'synthesis-failed' });
  await turn();
  assert.equal(played[0].text, 'retry');
  expire(110000);
  await turn();
  assert.ok(played[0].paused);
  assert.deepEqual(emitted, [['slow', 'failed'], ['retry', 'failed']]);
  delete context.window.speechSynthesis;
  await assert.rejects(worker.speak({ engine: 'web-speech', text: 'Unavailable' }, { slot: 3 }), /unavailable/);
  idle();
});

test('stop during loading clears delayed speech and ignores stale failures after restart', async () => {
  const { context, worker, fire, speak, played, web, emitted, idle, expire } = setup();
  const models = context.window.Paradee;
  const load = models.load;
  let fail;
  models.load = () => new Promise((_, reject) => { fail = reject; });
  fire('loading', 1, 'default');
  worker.handle({ id: 'delayed', slot: 2, channels: { speech: { enabled: true, text: 'late' } } });
  worker.stopSpeech();
  await turn();
  assert.deepEqual(emitted, [['loading', 'complete']]);
  models.load = load;
  models.voices.push({ value: 'heart_v4' });
  const resumed = worker.speak({ text: 'new', voice: 'heart_v4' }, { slot: 3 });
  fail(new Error('network disconnected'));
  await turn();
  assert.equal(web.length, 0);
  assert.equal(played[0].text, 'new');
  played[0].onended();
  await resumed;
  expire('gap');
  await turn();
  assert.equal(played.length, 1);
  assert.deepEqual(emitted[1], ['delayed', 'complete']);
  const retry = speak('retry', 4);
  await turn();
  assert.equal(played[1].text, 'retry');
  played[1].onended();
  await retry;
  idle();
});

test('a late synthesis cannot start audio after the master switch is turned off', async () => {
  const { context, worker, speak, played, idle } = setup();
  let finish;
  context.window.Paradee.load = async () => ({
    synth: () => new Promise(resolve => { finish = resolve; }),
  });
  worker.renderToasts = () => {};
  const active = speak('active', 1);
  const waiting = speak('waiting', 2);
  await turn();
  worker.setFlag('enabled', false);
  await Promise.all([active, waiting]);
  finish('stale audio');
  await turn();
  assert.equal(played.length, 0);
  idle();
});

test('offline Web Audio recovery preserves rate and volume and closes on stop', async () => {
  const { context, worker, played, idle } = setup();
  let closed = false;
  const source = { playbackRate: {}, connect() {}, start() {}, stop() { this.stopped = true; } };
  const gain = { gain: {}, connect() {} };
  context.window.AudioContext = class {
    createBufferSource() { return source; }
    createBuffer() { return { copyToChannel() {} }; }
    createGain() { return gain; }
    resume() { return Promise.resolve(); }
    async close() { closed = true; }
  };
  const pending = worker.speak({ text: 'offline', rate: 1.3, volume: 0.25 }, { slot: 1 });
  await turn();
  const lateEnd = played[0].onended;
  played[0].error = { code: 4 };
  played[0].onerror();
  await turn();
  lateEnd();
  assert.equal(source.playbackRate.value, 1.3);
  assert.equal(gain.gain.value, 0.25);
  assert.equal(closed, false);
  worker.stopSpeech();
  await pending;
  await turn();
  assert.ok(closed && source.stopped);
  idle();
});
