# Speech Generation for Bullpen

## Notification workers and MCP

Enable Speech in the notification worker, choose a voice and click **Preview voice**.
Both workers and MCP `speak_text` send text to connected Bullpen browsers over Socket.IO.
Each client generates 24 kHz mono audio locally and applies its own speech settings.
A successful MCP response confirms dispatch. Playback requires an active client with
speech enabled and permission to play audio.

Example arguments for `speak_text`

```json
{"text": "Pull request 142 is ready.", "engine": "paradee", "voice": "heart_v4", "rate": 1.1, "volume": 0.8}
```

Omit the engine and voice to use Paradee Heart v3. Select `default` for automatic
Web Speech fallback or `web-speech` for a system voice. Rate ranges from 0.5 to 2.
Volume ranges from 0 to 1.

| Voice IDs | Accent | Model size per voice |
|---|---|---|
| `heart_v3`, `heart_v4` | US | 930 KB, 578 KB |
| `wren`, `everly`, `hadley`, `miles`, `trevor` | US | 4.8 MB |
| `bryony`, `maeve`, `edwin`, `hugh` | UK | 4.8 MB or 5.9 MB for Edwin |

Compare voices at `/tts-playground.html`. Bullpen serves [Mesmer's Paradee](https://mesmer.tools/free-tools/tts-generator)
assets from `static/vendor/paradee`. Heart uses pdn v3. The other nine voices use the
Phonon decoder with the same compact English pronunciation dictionary. The browser
needs WebAssembly SIMD and gzip decompression for the compressed voices. The worker
caches two recent models in memory. No cloud API key or GPU is required.

To check the vendored files, run `shasum -a 256 -c SHA256SUMS` inside
`static/vendor/paradee`. Preserve the license and attribution files when distributing.

## Connectivity and recovery

Paradee needs no internet access when the browser can reach Bullpen. Once a voice
is loaded it can synthesize locally in that open tab even if the connection drops.
A new voice or a page reload may require Bullpen. New worker and MCP events also
require a server connection. Browser-provided Web Speech voices may use the network.

The worker allows 20 seconds for model loading and retries failed loads on the
next request. Playback with no progress for 110 seconds releases the queue.
Automatic mode tries Web Speech once on failure. Explicit Paradee mode reports
the error to the worker. When WebKit rejects a local audio URL before playback,
the worker can play the generated samples through Web Audio instead.

Run `node --test tests/js/speech_queue.js` for deterministic queue and error tests.
Run `python3 -m pytest -rs tests/test_tts_playground.py` with Playwright for
Chromium, WebKit and Firefox playback, offline use and reconnection. Check the
skip report for unavailable browser engines.

## Spoken text

The browser runs `static/speech-text.js` on the rendered English message before
queueing it for Paradee or Web Speech. The fallback uses the same spoken copy.
The playground displays that copy under **Spoken text**. Stored tickets, toasts,
templates and MCP responses retain their original text.

| Input | Spoken text |
|---|---|
| `PR #142` | Pull request one hundred forty two |
| `Ticket #007` | Ticket zero zero seven |
| `codex/fix-tts` | codex slash fix T T S |
| `worker_03` | worker three |
| `pytest` | pie test |
| `port 5050` | port five zero five zero |
| `500ms` | 500 milliseconds |

Markdown links use their labels. For bare HTTP and HTTPS links the browser reads
the host, non-default port and path, skipping credentials, query strings and
fragments. Inline code is spoken. Triple-backtick blocks become “Code block
omitted.” Keep confidential data out of speech messages.

Add vocabulary and examples together in `static/speech-text.js` and
`tests/js/speech_text.js`. Run `node tests/js/speech_text.js` to check the rules.

## Other options evaluated in May 2026

| Scenario | Candidate | Rationale |
|----------|-----------|-----------|
| Cloud / lowest latency | **Cartesia Sonic-3** | 40ms TTFA; websocket streaming |
| Cloud / best naturalness | **ElevenLabs Flash v2.5** | 75ms TTFA; highest quality scores |
| Voice cloning required | **Coqui XTTS-v2** or **F5-TTS** | Both clone from short samples |
| Multilingual | **Coqui XTTS-v2** | 17 languages; mature library |

---

## Local / Offline Options

### macOS `say` (dev only)

Apple's built-in TTS via Core Speech. Available via subprocess or `pyttsx3` (which wraps `NSSpeechSynthesizer`). Zero dependencies, zero cost, fast (<100ms). The Neural voices (`Siri` variants) are genuinely good.

- **Latency:** <100ms.
- **Python:** `subprocess.run(["say", text])` or `pyttsx3`.
- **Weaknesses:** macOS-only. Not usable on Linux production. Limited customization.


---

### Coqui TTS / XTTS-v2

Mature open-source TTS toolkit; XTTS-v2 is the multilingual model with voice cloning from a 10-second reference clip.

- **Quality:** Excellent; voice clone similarity 85–95%.
- **Latency:** ~200ms streaming with GPU; 1–5s on CPU (not viable for latency-critical workflows on CPU).
- **Python:** `pip install coqui-tts`; includes a built-in REST server.
- **License:** MPL 2.0 — review commercial use restrictions.
- **Weaknesses:** GPU is effectively required for production. Larger model footprint (4–6GB VRAM). CPU performance is poor.

Best choice if voice cloning or multilingual support (17 languages) is a hard requirement.

---

### Piper TTS

ONNX-optimized TTS from NVIDIA, designed for edge/embedded devices (Raspberry Pi, home automation). Good quality-vs-resource tradeoff.

- **Quality:** Good; 16–22kHz output; several quality tiers (x_low to high).
- **Latency:** 1–3s depending on quality tier; works on low-power hardware.
- **Python:** `pip install piper-onnx`; also CLI-friendly.
- **License:** Open-source, permissive.
- **Weaknesses:** No voice cloning.

Good fit for constrained/embedded deployments. Less relevant if the server is anything modern.

---

### F5-TTS

Flow-matching TTS that generates all tokens in parallel rather than autoregressively. Fast with GPU; supports voice cloning from ~3 seconds of audio.

- **Quality:** Among the best open models; excellent controllability.
- **Latency:** 5–8× real-time on RTX 4070; requires GPU.
- **Python:** HuggingFace/PyTorch; growing community support.
- **Weaknesses:** Poor CPU performance; newer with limited production track record.

Strong alternative to Coqui XTTS-v2 when a GPU is available and cloning is needed.

---

### edge-tts

Python client that reverse-engineers the Microsoft Edge browser's neural TTS service. High-quality neural output, no API key required.

- **Quality:** Very high (Microsoft Neural voices).
- **Latency:** 200–400ms (network-dependent).
- **Python:** `pip install edge-tts`; simple async API.
- **Weaknesses:** **Unsupported, undocumented, likely ToS violation.** Treats a free-rider on Microsoft's infrastructure as a production dependency — this is a risk. Not recommended for production.

Fine for personal hacking; not for a shipping product.

---

### Bark (Suno AI)

Transformer-based generative model that produces speech plus sound effects and music. Novel, but the wrong tool for workflow speech output.

- **Quality:** Highly realistic; supports emotion, laughter, non-verbal sounds.
- **Latency:** Very slow on CPU; 2–5s on GPU; overkill for automation.
- **License:** Open-source.
- **Weaknesses:** Slow, large, overkill. Audio limited to 24kHz.

Skip for Bullpen unless workers need ambient soundscapes, which they don't.

---

### StyleTTS2

Diffusion + style-control model with voice cloning. Expressive and high quality, but heavily GPU-dependent (~500ms on T4; 5–6s on Apple Silicon).

- Skip for CPU-only servers. Consider for high-quality offline voice cloning if a GPU is available.

---

## Cloud / API Options

All cloud options require network access and API keys. They are appropriate when quality and voice variety outweigh cost, or when local inference hardware isn't available.

### Cartesia Sonic-3 ★ Recommended for latency-critical MCP

Cartesia's real-time TTS API, optimized for conversational AI.

- **Latency:** 40ms TTFA (Turbo tier); full streaming latency ~90ms.
- **Python:** Official SDK; websocket streaming for real-time delivery.
- **Pricing:** Free tier 20k credits; Pro $5/month for 100k chars (~$0.05/1K chars).
- **Weaknesses:** Newer provider; quality trails ElevenLabs in some head-to-head tests.

The fastest option available anywhere (cloud or local). Best for an MCP endpoint where the caller is waiting.

---

### ElevenLabs Flash v2.5 ★ Recommended for best cloud quality

- **Latency:** ~75ms TTFA; 250–300ms full generation.
- **Quality:** Best-in-class naturalness and emotional range; wins most head-to-head quality evaluations.
- **Python:** Official SDK; streaming support.
- **Pricing:** $5/month starter (30k chars); $22/month creator (100k chars); ~$0.015–$0.167/1K chars depending on tier.
- **Weaknesses:** More expensive per character than Google/Amazon at volume; vendor lock-in.

The right choice when voice quality is the primary metric. The Flash v2.5 model specifically gives low latency without sacrificing naturalness.

---

### OpenAI TTS (tts-1 / tts-1-hd / gpt-4o-mini-tts)

- **Latency:** ~500ms; no published TTFA specs.
- **Quality:** Good; tts-1-hd better than tts-1.
- **Pricing:** tts-1 $15/1M chars; tts-1-hd $30/1M chars.
- **Weaknesses:** Slowest of the major cloud options; no published latency guarantees; not a strong choice if you're not already committed to OpenAI.

Choose this only if you're already deep in the OpenAI ecosystem.

---

### Google Cloud Text-to-Speech

WaveNet / Neural2 / Chirp 3 voice tiers. Enterprise-grade reliability and broad language support.

- **Latency:** 200–500ms; Chirp 3 has low-latency streaming mode.
- **Quality:** Excellent (WaveNet is among the best neural voices).
- **Pricing:** Standard 4M free chars/month then $4/M; WaveNet 1M free then $16/M; Chirp 3 1M free then $30/M.
- **Weaknesses:** More setup complexity; latency not competitive with ElevenLabs/Cartesia.

Best value at high volume (generous free tier) or when existing Google Cloud infrastructure is already in play.

---

### Amazon Polly

- **Latency:** 100–500ms.
- **Pricing:** Standard $4.80/M chars; Neural $19.20/M chars; 5M standard free/month.
- **Weaknesses:** Highest latency of the major providers; expensive for Neural voices.

Good free tier; otherwise not a strong choice compared to others.

---

### Azure Cognitive Services Speech

- **Latency:** Claims millisecond real-time latency; batch synthesis available.
- **Pricing:** Real-time ~$0.017/1K chars; batch ~$0.006/1K chars.
- **Strengths:** Batch synthesis is cheapest cloud option for non-real-time use.

Best for batch-processing workflows; less compelling for real-time MCP endpoints.

---

### Deepgram Aura-2

Part of Deepgram's unified voice-agent platform (STT + TTS + LLM orchestration).

- **Latency:** 90ms optimized TTFB; sub-200ms streaming.
- **Pricing:** $0.030/1K chars; $200 free starter credit.
- **Strengths:** Single SDK if you need STT + TTS in the same workflow.

Relevant if Bullpen workers start doing speech-to-text too. Not the right choice for pure TTS.

---

## Comparison Tables

### Cloud: Latency & Price

| Provider | Model | TTFA | Est. cost / 1K chars |
|----------|-------|------|----------------------|
| Cartesia | Sonic-3 Turbo | **40ms** | ~$0.05 |
| ElevenLabs | Flash v2.5 | **75ms** | ~$0.015–$0.17 |
| Deepgram | Aura-2 | ~90ms | $0.030 |
| Azure | Neural | ~100ms | $0.017 |
| Amazon Polly | Neural | 100–500ms | $0.019 |
| Google Cloud | Chirp 3 | 200–500ms | $0.030 |
| OpenAI | TTS-1 | ~500ms | $0.015 |

### Local: Latency & Resource Needs

| Model | CPU latency | GPU latency | VRAM | Voice clone | License |
|-------|-------------|-------------|------|-------------|---------|
| Piper | 1–3s | Low | 1–2GB | No | Permissive |
| Coqui XTTS-v2 | 1–5s | ~200ms | 4–6GB | Yes | MPL 2.0 |
| F5-TTS | High | 5–8×RT | 4–8GB | Yes | Open |
| StyleTTS2 | 5–10s | ~500ms | 6–8GB | Yes | Mixed |
| Bark | Very high | 2–5s | 8–10GB | No | Open |
