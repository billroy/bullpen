const byId = id => document.getElementById(id);
const text = byId('shared-text');
const spoken = byId('spoken-text');
spoken.textContent = window.normalizeSpeechText(text.value);
const sample = byId('sample');
const voice = byId('extra-voice');
const compare = byId('compare');
const { voices, load: loadModel, wav } = window.Paradee;
for (const item of voices.filter(v => v.file)) {
  voice.add(new Option(item.label, item.value));
}

let playbackRequest = 0;
function stopPlayback(except) {
  playbackRequest++;
  window.speechSynthesis?.cancel();
  for (const player of document.querySelectorAll('.models audio')) {
    if (player !== except) {
      player.pause();
      player.currentTime = 0;
    }
  }
}
byId('stop').onclick = () => stopPlayback();
byId('wsa-speak').addEventListener('click', () => stopPlayback(), true);

function modelCard(id) {
  const load = byId(id + '-load');
  const generate = byId(id + '-gen');
  const progress = byId(id + '-prog');
  const status = byId(id + '-status');
  const timings = byId(id).querySelector('.timings');
  const player = byId(id + '-audio');
  player.onplay = () => stopPlayback(player);
  let engine, loadTime;
  function clear() {
    if (player.src) {
      player.pause();
      URL.revokeObjectURL(player.src);
      player.removeAttribute('src');
      player.load();
      player.hidden = true;
    }
    status.className = 'status';
    status.textContent = engine ? 'Ready · WASM' : 'Not loaded';
    timings.textContent = engine ? loadTime : '';
  }
  if (id === 'extra') {
    voice.onchange = () => {
      engine = null;
      load.disabled = false;
      clear();
    };
  }

  async function run(render, autoplay) {
    const request = playbackRequest;
    clear();
    try {
      if (!engine) {
        status.textContent = 'Loading model…';
        progress.removeAttribute('value');
        progress.hidden = false;
        const start = performance.now();
        const selected = id === 'extra' ? voice.value : 'heart_' + id;
        engine = await loadModel(voices.find(item => item.value === selected));
        loadTime = 'Load ' + Math.round(performance.now() - start) + ' ms';
        progress.hidden = true;
        clear();
      }
      if (!render) return;
      status.textContent = 'Generating…';
      const start = performance.now();
      const audio = await engine.synth(spoken.textContent);
      const elapsed = performance.now() - start;
      player.src = URL.createObjectURL(wav(audio, engine.sampleRate));
      player.hidden = false;
      timings.textContent = loadTime + ' · Synthesis ' + elapsed.toFixed(1) + ' ms';
      status.textContent = 'Generated · WASM';
      if (autoplay && request === playbackRequest) {
        try { await player.play(); }
        catch { status.textContent = 'Generated. Press play to listen.'; }
      }
    } catch (error) {
      status.className = 'status err';
      status.textContent = (engine ? 'Generation' : 'Load') + ' failed · ' + error.message;
    } finally {
      progress.hidden = true;
    }
  }

  load.onclick = () => runModels([run], false);
  generate.onclick = () => runModels([run], true);
  return { run, clear, setBusy(busy) {
    load.disabled = busy || !!engine;
    generate.disabled = busy || !spoken.textContent;
  }};
}

const cards = ['extra', 'v3', 'v4'].map(modelCard);
function setBusy(busy) {
  text.disabled = sample.disabled = voice.disabled = busy;
  compare.disabled = busy || !spoken.textContent;
  cards.forEach(card => card.setBusy(busy));
}

async function runModels(runs, render) {
  stopPlayback();
  setBusy(true);
  try {
    // Serialize measurements so the engines don't compete for CPU time.
    for (const run of runs) await run(render, runs.length === 1);
  } finally {
    setBusy(false);
  }
}

compare.onclick = () => runModels(cards.map(card => card.run), true);
text.oninput = () => {
  spoken.textContent = window.normalizeSpeechText(text.value);
  sample.value = text.value;
  if (sample.selectedIndex < 0) sample.value = '';
  cards.forEach(card => card.clear());
  setBusy(false);
};
sample.onchange = () => {
  text.value = sample.value;
  text.oninput();
  if (!text.value) text.focus();
};
