// Shared by the notification worker and standalone playground. No model
// downloads until a voice is requested.
(() => {
  const voices = [
    { value: 'heart_v3', label: 'Heart v3 · US female', model: 'v3' },
    { value: 'heart_v4', label: 'Heart v4 · US female', model: 'v4' },
    { value: 'wren', label: 'Wren · US female', file: 'default-9a48ecf2', gap: 0.787 },
    { value: 'everly', label: 'Everly · US female', file: 'everly-a3a06359', gap: 0.741 },
    { value: 'hadley', label: 'Hadley · US female', file: 'hadley-585aea65', gap: 0.496 },
    { value: 'bryony', label: 'Bryony · UK female', file: 'bryony-78e91f50', gap: 0.750 },
    { value: 'maeve', label: 'Maeve · UK female', file: 'maeve-ae22f81f', gap: 0.756 },
    { value: 'miles', label: 'Miles · US male', file: 'miles-6a7d64b9', gap: 0.597 },
    { value: 'trevor', label: 'Trevor · US male', file: 'trevor-44423ad1', gap: 0.905 },
    { value: 'edwin', label: 'Edwin · UK male', file: 'edwin-504402db', gap: 0.920 },
    { value: 'hugh', label: 'Hugh · UK male', file: 'hugh-4d6e7ec9', gap: 0.898 },
  ];

  async function readVoice(file) {
    const response = await fetch('/vendor/paradee/voices/' + file + '.pdn.gz');
    if (!response.ok) throw new Error('Voice download failed (' + response.status + ')');
    const bytes = new Uint8Array(await response.arrayBuffer());
    // Some servers already applied Content-Encoding: gzip.
    if (bytes[0] !== 0x1f || bytes[1] !== 0x8b) return bytes;
    if (typeof DecompressionStream !== 'function') {
      throw new Error('This browser cannot decompress this voice. Choose Heart v3, Heart v4 or Web Speech.');
    }
    const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip'));
    return new Uint8Array(await new Response(stream).arrayBuffer());
  }

  async function load(voice) {
    if (typeof WebAssembly === 'undefined') {
      throw new Error('Paradee requires WebAssembly. Choose Web Speech in this browser.');
    }
    const { loadParadee } = await import('./vendor/paradee/paradee.mjs');
    if (voice.model) return loadParadee({ model: voice.model });

    const [model, decoder, flow] = await Promise.all([
      readVoice(voice.file),
      import('./vendor/paradee/pv/engine/pdn.mjs'),
      import('./vendor/paradee/pv/flow.mjs'),
    ]);
    const relaxed = decoder.relaxedSimdSupported();
    const tts = await loadParadee({
      model, relaxed, int8: false, createEngine: decoder.createEngine,
      wasm: '/vendor/paradee/pv/engine/' + (relaxed ? 'pdn_r.wasm' : 'pdn.wasm'),
    });
    const join = flow.normJoin({ gapScale: voice.gap, leadKeepS: 0.02 });
    return {
      sampleRate: tts.sampleRate,
      async synth(text) {
        const plan = await tts.plan(text);
        return flow.joinParts(plan.map(part => tts.engine.synth(part.ids, 1)), join);
      },
    };
  }

  // Encode Paradee's mono float samples as 16-bit PCM for native audio controls.
  function wav(samples, rate) {
    if (!samples?.length || !Number.isFinite(rate) || rate <= 0) {
      throw new Error('Paradee returned invalid audio');
    }
    const buffer = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(buffer);
    const write = (offset, value) => new Uint8Array(buffer, offset, value.length).set(new TextEncoder().encode(value));
    write(0, 'RIFF');
    view.setUint32(4, buffer.byteLength - 8, true);
    write(8, 'WAVEfmt ');
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, rate, true);
    view.setUint32(28, rate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    write(36, 'data');
    view.setUint32(40, samples.length * 2, true);
    samples.forEach((x, i) => {
      if (!Number.isFinite(x)) throw new Error('Paradee returned invalid samples');
      view.setInt16(44 + i * 2, Math.round(Math.max(-1, Math.min(1, x)) * 32767), true);
    });
    return new Blob([buffer], { type: 'audio/wav' });
  }

  window.Paradee = { voices, load, wav };
})();
