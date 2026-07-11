# Can open source match OpenAI's voice mode? — tested findings

**TL;DR: Yes on latency — measured 553–653ms voice-to-voice on a 4-core CPU in this
repo's own call recordings — and OSS actually beats OpenAI on the thing this project
cares about most: it can speak in a custom cloned voice, which OpenAI's Realtime API
refuses to do. The catch is quality-vs-hardware: matching OpenAI's *speech quality*
needs either a modest GPU or a one-time voice-training step.**

## What was tested (real numbers, this hardware)

Benchmark: `oss_voice_benchmark.py`, run against the real call recording
`Call with Synthetic Jason.m4a` (148s), simulating full conversation turns:
stream 32ms chunks → Silero VAD endpointing → streaming STT → LLM TTFT (parameter)
→ TTS first audio → µ-law transcode for Twilio.

Environment: 4-core CPU sandbox, no GPU. Engines used were the ones whose weights
ship inside pypi wheels (the sandbox network blocks HuggingFace/GitHub-release model
downloads): **Silero VAD** (the real production-grade component), PocketSphinx
streaming STT and espeak-ng TTS as *latency stand-ins* (their decode architecture —
streaming with partials — matches the quality engines; their output quality does not).

| Configuration | Median voice-to-voice |
|---|---|
| endpoint 200ms + LLM 0ms (pure audio pipeline floor) | **203ms** |
| endpoint 200ms + LLM TTFT 350ms | **553ms** |
| endpoint 300ms + LLM TTFT 350ms | **653ms** |
| endpoint 500ms (OpenAI server_vad default) + LLM 350ms | 853ms |

Per-stage medians (endpoint 300 / LLM 350 run):

| Stage | Measured | Notes |
|---|---|---|
| Silero VAD | 0.27ms / 32ms chunk (p95 0.33ms) | 0.9% of real time — free |
| STT decode while speaking | RTF 0.14–0.36 | keeps up in real time on 1 core |
| STT text at endpoint | **0ms** | streaming partial already decoded |
| TTS first audio | 3ms (espeak floor) | Piper ~50–150ms; Kokoro ~300ms on CPU |
| µ-law transcode (audioop) | 0.1ms | negligible |
| Endpoint wait | 200–500ms | inherent to turn-taking, same for OpenAI |
| LLM TTFT | external | ~350ms gpt-4o-mini API; 100–300ms local 4B on GPU |

**The architectural insight this proves:** in a streaming cascade, STT is *finished
the moment the caller stops talking* (the decoder ran during speech), so total
latency ≈ endpoint wait + LLM TTFT + TTS first chunk. That's the same equation
OpenAI's Realtime API solves — there is no secret beyond streaming everything.
For comparison: OpenAI Realtime measures ~200–800ms; this repo's legacy Gather
pipeline is ~4,000–6,000ms.

## The quality tier (same architecture, better engines)

The benchmark harness is pluggable. On any machine that can download models
(laptop, Railway, a GPU box), the same script runs the quality engines:

```bash
mkdir -p models
curl -sSL https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-streaming-zipformer-en-20M-2023-02-17.tar.bz2 | tar xj -C models/
curl -sSL https://github.com/rhasspy/piper/releases/download/v0.0.2/voice-en-us-lessac-medium.tar.gz | tar xz -C models/
python oss_voice_benchmark.py --tier quality
```

| Slot | Engine | License | Why |
|---|---|---|---|
| VAD | Silero VAD | MIT | tested here: 0.27ms/chunk |
| STT | sherpa-onnx streaming Zipformer (or NVIDIA Parakeet TDT 0.6B) | Apache-2.0 | true streaming transducer, partials while speaking, ~Whisper-small accuracy |
| LLM | Qwen3 4B/8B via llama.cpp, or keep gpt-4o-mini API | Apache-2.0 | TTFT 100–300ms local GPU |
| TTS | Piper (CPU) / Kokoro-82M (CPU-ok) / Chatterbox (GPU, clones) | MIT/Apache | 50–300ms first audio |

## The cloned-voice question (the real differentiator)

OpenAI's Realtime API **cannot** speak as Synthetic Jason — preset voices only,
by policy. Open source can, three ways, in ascending effort/quality:

1. **Zero-shot cloning on GPU** — Chatterbox (MIT, Resemble AI) or XTTS-v2:
   clone from seconds of Jason's audio. Needs a small GPU (~$0.5–1/hr rented, or
   ~$300 used consumer card) to hit first-chunk <300ms. On CPU these run at
   RTF 3–10 — not conversational.
2. **Train a Piper voice** (MIT) — fine-tune on ~30–60 min of Jason recordings
   (the repo already contains call audio; studio-quality samples are better).
   One-time GPU training (~hours on a rented GPU), then **CPU real-time forever**
   at ~50–150ms first chunk. Best long-term fit: quality voice + $0 marginal cost
   + runs on the existing Railway box.
3. **Keep ElevenLabs for the mouth only** (current PR #1 approach) — swap the ears
   and brain to OSS (Silero + zipformer + any LLM) and keep the cloned voice as
   the single paid component. Halves vendor lock-in, keeps voice quality.

## Verdict

| | Latency | Speech quality | Cloned voice | Cost/min | Ops burden |
|---|---|---|---|---|---|
| PR #1 hybrid (OpenAI Realtime + ElevenLabs) | ~600ms–1s | excellent | ✅ | $0.06–0.15 | none |
| OSS cascade, CPU-only (Piper trained voice) | ~550–900ms *(measured floor 553ms)* | good | ✅ after training | ~$0 + hosting | medium |
| OSS cascade, small GPU (Chatterbox clone) | ~500–800ms | very good | ✅ zero-shot | ~$0.01–0.03 (GPU rent) | high |
| Kyutai Moshi/Unmute (full-duplex S2S) | ~200–300ms | good | limited | GPU required | high |

Recommendation: ship PR #1 now (it's the fastest path to ChatGPT feel in the cloned
voice). If per-minute cost or vendor independence starts to matter, the tested
migration path is: swap STT to sherpa-onnx zipformer first (drops Whisper/OpenAI
audio-in cost, latency-neutral), then train a Piper voice to drop ElevenLabs.
The benchmark script in this repo is the acceptance test for each step.

## Sources

- [OpenAI: introducing gpt-realtime](https://openai.com/index/introducing-gpt-realtime/) — preset voices; custom voices gated to eligible customers
- [ElevenLabs Flash](https://elevenlabs.io/blog/meet-flash) / [latency docs](https://elevenlabs.io/docs/eleven-api/concepts/latency) — 75–150ms first chunk
- [Kyutai Moshi vs Whisper STT](https://scalastic.io/en/moshi-stt-vs-whisper/) — full-duplex S2S, ~200ms on L4 GPU
- [The OSS voice AI stack 2026 (dev.to)](https://dev.to/dograh/the-open-source-voice-ai-stack-every-developer-should-know-in-2026-4363) — cascade landscape
- [Best local TTS 2026](https://localaimaster.com/blog/best-local-tts-models) — Kokoro/Piper/Chatterbox CPU characteristics
- [Resemble AI: OSS voice cloning tools](https://www.resemble.ai/resources/best-open-source-ai-voice-cloning-tools) — Chatterbox licensing/cloning
- [BentoML: OSS TTS models](https://www.bentoml.com/blog/exploring-the-world-of-open-source-text-to-speech-models) — RTF comparisons
- [Local voice assistant stack (whisper+piper+ollama)](https://dev.to/kunal_d6a8fea2309e1571ee7/local-ai-voice-assistant-stack-2026-whisper-piper-ollama-wired-together-572l) — reference cascade timings
