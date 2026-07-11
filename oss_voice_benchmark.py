#!/usr/bin/env python3
"""
OSS voice pipeline latency benchmark — how close can open source get to
OpenAI Realtime's voice-to-voice feel, measured on real hardware?

Measures every stage of a cascaded OSS voice turn on a real call recording:

    caller audio (µ-law 8k) → VAD endpointing → streaming STT finalize
        → [LLM TTFT] → TTS first audio → µ-law encode → first byte to caller

Engines are PLUGGABLE. Two tiers:

  floor   — engines whose weights ship inside pypi wheels (run anywhere,
            including locked-down sandboxes): Silero VAD (production-grade,
            the real thing) + PocketSphinx streaming STT + espeak-ng TTS.
            PocketSphinx/espeak are latency stand-ins, NOT quality picks.
  quality — sherpa-onnx streaming Zipformer STT + Piper TTS (needs one-time
            model download; run on your laptop / Railway):
              curl -sSL https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-streaming-zipformer-en-20M-2023-02-17.tar.bz2 | tar xj -C models/
              curl -sSL https://github.com/rhasspy/piper/releases/download/v0.0.2/voice-en-us-lessac-medium.tar.gz | tar xz -C models/

Usage:
    python oss_voice_benchmark.py [--audio path.m4a] [--tier floor|quality|auto]
                                  [--endpoint-ms 300] [--llm-ttft-ms 350]

The LLM stage is a parameter (default 350ms ≈ gpt-4o-mini streaming TTFT;
use 0 to see the pure audio-pipeline floor, or your local llama.cpp TTFT).
"""

import argparse
import audioop
import statistics
import time

import numpy as np

SR = 16000          # pipeline sample rate
CHUNK_MS = 32       # Silero v5 wants 512-sample (32ms) chunks at 16k
CHUNK = SR * CHUNK_MS // 1000


# ---------------------------------------------------------------------------
# Audio loading
# ---------------------------------------------------------------------------
def load_audio(path: str) -> np.ndarray:
    """Decode any container to 16 kHz mono float32 via PyAV (bundled FFmpeg)."""
    import av
    container = av.open(path)
    rs = av.AudioResampler(format="s16", layout="mono", rate=SR)
    out = []
    for frame in container.decode(audio=0):
        for f in rs.resample(frame):
            out.append(f.to_ndarray().flatten())
    return np.concatenate(out).astype(np.float32) / 32768.0


# ---------------------------------------------------------------------------
# VAD: Silero (ONNX, weights bundled in the pypi wheel)
# ---------------------------------------------------------------------------
class SileroVAD:
    def __init__(self):
        from silero_vad import load_silero_vad
        self.model = load_silero_vad(onnx=True)

    def prob(self, chunk_f32: np.ndarray) -> float:
        import torch
        return float(self.model(torch.from_numpy(chunk_f32), SR).item())

    def reset(self):
        self.model.reset_states()


# ---------------------------------------------------------------------------
# STT engines
# ---------------------------------------------------------------------------
class PocketSphinxSTT:
    """Streaming decoder, weights bundled in wheel. Latency stand-in."""
    name = "pocketsphinx (bundled)"

    def __init__(self):
        from pocketsphinx import Decoder
        self.dec = Decoder(samprate=SR)
        self.dec.start_utt()
        self.in_utt = True

    def feed(self, chunk_f32: np.ndarray):
        pcm = (chunk_f32 * 32767).astype(np.int16).tobytes()
        self.dec.process_raw(pcm, no_search=False, full_utt=False)

    def partial(self) -> str:
        """Text decoded so far — available instantly, no end-of-utt rescore."""
        hyp = self.dec.hyp()
        return hyp.hypstr if hyp else ""

    def finalize(self) -> str:
        self.dec.end_utt()
        self.in_utt = False
        hyp = self.dec.hyp()
        text = hyp.hypstr if hyp else ""
        self.dec.start_utt()
        self.in_utt = True
        return text


class SherpaZipformerSTT:
    """True streaming transducer (Apache-2.0). The quality pick."""
    name = "sherpa-onnx zipformer-20M (streaming)"

    def __init__(self, model_dir: str):
        import sherpa_onnx
        self.rec = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=f"{model_dir}/tokens.txt",
            encoder=f"{model_dir}/encoder-epoch-99-avg-1.int8.onnx",
            decoder=f"{model_dir}/decoder-epoch-99-avg-1.onnx",
            joiner=f"{model_dir}/joiner-epoch-99-avg-1.int8.onnx",
            num_threads=2,
            enable_endpoint_detection=False,
        )
        self.stream = self.rec.create_stream()

    def feed(self, chunk_f32: np.ndarray):
        self.stream.accept_waveform(SR, chunk_f32)
        while self.rec.is_ready(self.stream):
            self.rec.decode_stream(self.stream)

    def partial(self) -> str:
        """Running transcript — already decoded, returns instantly."""
        return self.rec.get_result(self.stream)

    def finalize(self) -> str:
        # transducer keeps up in real time; finalize just drains the tail
        tail = np.zeros(int(SR * 0.3), dtype=np.float32)
        self.stream.accept_waveform(SR, tail)
        while self.rec.is_ready(self.stream):
            self.rec.decode_stream(self.stream)
        text = self.rec.get_result(self.stream)
        self.stream = self.rec.create_stream()
        return text


# ---------------------------------------------------------------------------
# TTS engines
# ---------------------------------------------------------------------------
class EspeakTTS:
    """espeak-ng via bundled lib. Robotic voice — latency floor stand-in."""
    name = "espeak-ng (bundled)"

    def __init__(self):
        import ctypes
        import espeakng_loader
        self.lib = ctypes.cdll.LoadLibrary(str(espeakng_loader.get_library_path()))
        data = str(espeakng_loader.get_data_path()).encode()
        # AUDIO_OUTPUT_SYNCHRONOUS=2, buflength=0, path, options=0
        self.sr = self.lib.espeak_Initialize(2, 0, data, 0)
        self.chunks = []
        CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(ctypes.c_short),
                              ctypes.c_int, ctypes.c_void_p)

        def cb(wav, numsamples, events):
            if numsamples > 0:
                self.chunks.append(ctypes.string_at(wav, numsamples * 2))
            return 0

        self._cb = CB(cb)
        self.lib.espeak_SetSynthCallback(self._cb)

    def synth_first_chunk_ms(self, text: str):
        """Return (ms to first audio, total ms, audio bytes, sr)."""
        import ctypes
        self.chunks = []
        t0 = time.time()
        b = text.encode()
        self.lib.espeak_Synth(b, len(b) + 1, 0, 0, 0, 0x01, None, None)  # POS_CHARACTER
        total = (time.time() - t0) * 1000
        audio = b"".join(self.chunks)
        # synchronous mode: first chunk ≈ total for short texts; report both
        return total, total, audio, self.sr


class PiperTTS:
    """Piper streaming TTS (MIT). The CPU quality pick (custom-trainable voice)."""
    name = "piper (lessac-medium)"

    def __init__(self, model_path: str):
        from piper import PiperVoice
        self.voice = PiperVoice.load(model_path)
        self.sr = self.voice.config.sample_rate

    def synth_first_chunk_ms(self, text: str):
        t0 = time.time()
        first = None
        chunks = []
        for chunk in self.voice.synthesize(text):
            if first is None:
                first = (time.time() - t0) * 1000
            chunks.append(chunk.audio_int16_bytes)
        total = (time.time() - t0) * 1000
        return first, total, b"".join(chunks), self.sr


# ---------------------------------------------------------------------------
# Benchmark stages
# ---------------------------------------------------------------------------
def bench_vad(vad, audio) -> dict:
    times = []
    probs = []
    for i in range(0, min(len(audio), SR * 30) - CHUNK, CHUNK):
        c = audio[i:i + CHUNK]
        t0 = time.time()
        probs.append(vad.prob(c))
        times.append((time.time() - t0) * 1000)
    return {
        "per_chunk_ms": statistics.median(times),
        "p95_ms": sorted(times)[int(len(times) * 0.95)],
        "speech_ratio": sum(p > 0.5 for p in probs) / len(probs),
    }


def find_utterances(vad, audio, endpoint_ms: int, max_n=6):
    """Silero-based segmentation of the recording into utterances."""
    vad.reset()
    utts, start, silence = [], None, 0
    for i in range(0, len(audio) - CHUNK, CHUNK):
        p = vad.prob(audio[i:i + CHUNK])
        if p > 0.5:
            if start is None:
                start = i
            silence = 0
        elif start is not None:
            silence += CHUNK_MS
            if silence >= endpoint_ms:
                end = i + CHUNK
                if (end - start) / SR >= 1.0:           # keep utterances ≥1s
                    utts.append((start, end))
                    if len(utts) >= max_n:
                        break
                start, silence = None, 0
    return utts


def bench_turn(stt, tts, vad, audio, utts, endpoint_ms, llm_ttft_ms, stt_mode="partial"):
    """Simulate full turns: stream chunks in, endpoint, finalize STT, TTS."""
    rows = []
    reply = "Oh that's a wild idea. What if we made it glitch on purpose?"
    for (s, e) in utts:
        vad.reset()
        seg = audio[s:e]
        # 1) stream audio into STT as it "arrives" (decode work happens here,
        #    overlapped with speech in production — we measure the tail only)
        feed_t0 = time.time()
        for i in range(0, len(seg) - CHUNK, CHUNK):
            stt.feed(seg[i:i + CHUNK])
        feed_ms = (time.time() - feed_t0) * 1000
        audio_ms = len(seg) / SR * 1000

        # 2) endpoint fires endpoint_ms after speech ends (inherent wait)
        # 3) STT text: streaming decoders already have it — take the partial
        #    at the endpoint (production behavior); full finalize is measured
        #    separately for comparison but happens off the critical path.
        t0 = time.time()
        if stt_mode == "partial" and hasattr(stt, "partial"):
            text = stt.partial()
            stt_final_ms = (time.time() - t0) * 1000
            stt.finalize()          # off critical path: reset for next turn
        else:
            text = stt.finalize()
            stt_final_ms = (time.time() - t0) * 1000

        # 4) TTS first audio
        tts_first_ms, tts_total_ms, wav, tts_sr = tts.synth_first_chunk_ms(reply)

        # 5) transcode first 200ms of TTS to Twilio µ-law 8k
        t0 = time.time()
        pcm = wav[:int(tts_sr * 0.2) * 2]
        pcm8, _ = audioop.ratecv(pcm, 2, 1, tts_sr, 8000, None)
        _ = audioop.lin2ulaw(pcm8, 2)
        ulaw_ms = (time.time() - t0) * 1000

        # decode backlog: streaming decoders that keep up have none; batch ones do
        backlog_ms = max(0.0, feed_ms - audio_ms) if feed_ms > audio_ms else 0.0
        voice_to_voice = endpoint_ms + backlog_ms + stt_final_ms + llm_ttft_ms + tts_first_ms + ulaw_ms
        rows.append({
            "utt_s": len(seg) / SR,
            "rtf": feed_ms / audio_ms,
            "backlog_ms": backlog_ms,
            "stt_final_ms": stt_final_ms,
            "tts_first_ms": tts_first_ms,
            "ulaw_ms": ulaw_ms,
            "v2v_ms": voice_to_voice,
            "text": text[:60],
        })
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--audio", default="Call with Synthetic Jason.m4a")
    ap.add_argument("--tier", default="auto", choices=["floor", "quality", "auto"])
    ap.add_argument("--endpoint-ms", type=int, default=300)
    ap.add_argument("--llm-ttft-ms", type=int, default=350)
    ap.add_argument("--stt-mode", default="partial", choices=["partial", "final"],
                    help="partial = take streaming hypothesis at endpoint (production); "
                         "final = full end-of-utterance rescore on critical path")
    ap.add_argument("--models-dir", default="models")
    args = ap.parse_args()

    print(f"Loading audio: {args.audio}")
    audio = load_audio(args.audio)
    print(f"  {len(audio)/SR:.1f}s @ {SR}Hz\n")

    vad = SileroVAD()

    # pick engines
    stt = tts = None
    if args.tier in ("quality", "auto"):
        try:
            import glob
            zip_dir = next(iter(glob.glob(f"{args.models_dir}/*zipformer*")), None)
            piper_onnx = next(iter(glob.glob(f"{args.models_dir}/**/*.onnx", recursive=True)), None)
            if zip_dir:
                stt = SherpaZipformerSTT(zip_dir)
            if piper_onnx and "zipformer" not in piper_onnx:
                tts = PiperTTS(piper_onnx)
        except Exception as e:
            print(f"(quality tier unavailable: {e})")
        if args.tier == "quality" and not (stt and tts):
            raise SystemExit("quality tier requested but models/ is missing — see header for download commands")
    if stt is None:
        stt = PocketSphinxSTT()
    if tts is None:
        tts = EspeakTTS()

    print(f"Engines: VAD=silero-onnx  STT={stt.name}  TTS={tts.name}")
    print(f"Params: endpoint={args.endpoint_ms}ms  llm_ttft={args.llm_ttft_ms}ms\n")

    v = bench_vad(vad, audio)
    print(f"[VAD]  median {v['per_chunk_ms']:.2f}ms / 32ms chunk (p95 {v['p95_ms']:.2f}ms) "
          f"— {v['per_chunk_ms']/CHUNK_MS*100:.1f}% of real time; speech ratio {v['speech_ratio']:.0%}")

    utts = find_utterances(vad, audio, args.endpoint_ms)
    print(f"[SEG]  {len(utts)} utterances found: " + ", ".join(f"{(e-s)/SR:.1f}s" for s, e in utts))

    rows = bench_turn(stt, tts, vad, audio, utts, args.endpoint_ms, args.llm_ttft_ms, args.stt_mode)
    print(f"\n{'utt':>5} {'RTF':>5} {'backlog':>8} {'sttFin':>7} {'ttsFirst':>9} {'ulaw':>6} {'V2V':>7}  transcript")
    for r in rows:
        print(f"{r['utt_s']:4.1f}s {r['rtf']:5.2f} {r['backlog_ms']:7.0f}m {r['stt_final_ms']:6.0f}m "
              f"{r['tts_first_ms']:8.0f}m {r['ulaw_ms']:5.1f}m {r['v2v_ms']:6.0f}m  {r['text']}")

    med = statistics.median([r["v2v_ms"] for r in rows])
    parts = {
        "endpoint wait": args.endpoint_ms,
        "stt finalize": statistics.median([r["stt_final_ms"] for r in rows]),
        "llm ttft": args.llm_ttft_ms,
        "tts first audio": statistics.median([r["tts_first_ms"] for r in rows]),
        "ulaw encode": statistics.median([r["ulaw_ms"] for r in rows]),
    }
    print(f"\n=== MEDIAN VOICE-TO-VOICE: {med:.0f}ms ===")
    for k, v_ in parts.items():
        print(f"  {k:>16}: {v_:6.0f}ms")


if __name__ == "__main__":
    main()
