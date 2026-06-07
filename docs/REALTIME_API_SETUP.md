# Low-Latency Voice Setup (ChatGPT-style, in your cloned voice)

This is the hybrid that makes the hotline feel like ChatGPT Advanced Voice Mode —
instant, interruptible, natural turn-taking — **while still speaking in the cloned
"Synthetic Jason" voice**.

## How it works

OpenAI's Realtime API is locked to preset voices (it won't speak in a cloned voice).
So we split the job and only swap the voice half:

| Half | Provider | Role |
|------|----------|------|
| Ears + brain + turn-taking | **OpenAI Realtime** (`gpt-realtime`) | semantic-VAD turn detection, streaming STT, reasoning. Streams **TEXT** out (not audio). |
| Mouth | **ElevenLabs Flash v2.5** | renders the streamed text in your cloned `ELEVEN_LABS_VOICE_ID`, emitting Twilio-native µ-law. |

```
Caller ─g711_ulaw─> Twilio <Connect><Stream> ─> /realtime-stream
                                                      │
        ┌──── µ-law passthrough (no transcoding) ─────┤
        ▼                                             ▼
 OpenAI Realtime (text out)  ──text deltas──>  ElevenLabs Flash (cloned voice)
 • semantic_vad / barge-in                     • output_format=ulaw_8000 ─> Twilio
```

**Latency:** ~600ms–1s, interruptible.
**Why it's fast:** no Twilio `<Gather>` round-trips, no batch Whisper, no full-reply
wait, µ-law passthrough into OpenAI (no resampling), and **no MP3→WAV→µ-law conversion**
(ElevenLabs emits µ-law directly).

## Enable it

```bash
# Railway (or .env)
railway variables --set USE_REALTIME_API=true
```

That's the only switch. `/voice` (`main.py` `handle_call`) routes incoming calls to the
hybrid when the flag is on, and falls back to the ElevenLabs `<Gather>` pipeline when off.
Point your Twilio number's "A call comes in" webhook at:

```
https://<your-app>/voice
```

(No need to point Twilio directly at `/realtime-voice` — the flag handles routing — but
that endpoint still works if you prefer pinning it.)

### Env vars

| Var | Default | Notes |
|-----|---------|-------|
| `USE_REALTIME_API` | `false` | Master switch. Set `true` to enable the hybrid. |
| `REALTIME_MODEL` | `gpt-realtime` | OpenAI Realtime GA model. Use `gpt-realtime-mini` to cut cost. |
| `OPENAI_TRANSCRIBE_MODEL` | `gpt-4o-mini-transcribe` | Only used to log what the caller said. |
| `ELEVEN_LABS_VOICE_ID` | — | **Your cloned voice.** This is what the caller hears. |
| `OPENAI_API_KEY` | — | Must have Realtime API access. |

## Cost

Because OpenAI streams **text** (not audio) out, we avoid the expensive audio-output
tokens. Rough per-minute cost:

- OpenAI audio **input**: ~$0.06/min
- OpenAI **text** output: negligible (short replies)
- ElevenLabs Flash v2.5: ~a few ¢/min depending on plan

**≈ $0.06–0.15/min**, vs ~$0.02/min for the legacy `<Gather>` cascade and far cheaper
than pure speech-to-speech (which adds ~$0.24/min audio-out).

## Barge-in

When OpenAI reports `input_audio_buffer.speech_started` mid-reply, the handler:
1. stops the in-flight ElevenLabs synthesis,
2. sends Twilio a `clear` event to flush already-buffered audio, and
3. sends OpenAI `response.cancel`.

So the caller can talk over the AI and it shuts up immediately — the thing that makes
ChatGPT voice feel alive.

## Verify

1. `uvicorn main:app --reload`; hit `GET /health`.
2. Watch logs for `✅ Sent Realtime API session configuration` then
   `response.output_text.delta` (no `error` event = GA schema accepted).
3. Real call → greeting in the cloned voice, sub-second replies, and talking over the
   AI cuts it off.
4. Read `⏱️ [LATENCY] First audio chunk: …ms` lines — target < ~1000ms after the
   caller stops.

## Roll back

Flip `USE_REALTIME_API=false` — calls instantly return to the ElevenLabs `<Gather>`
pipeline. No code change, no redeploy logic needed.

## Files

- `realtime_api_handler.py` — the hybrid (OpenAI Realtime text-out + ElevenLabs bridge + barge-in).
- `main.py` — `handle_call` routing, `/realtime-voice` (TwiML), `/realtime-stream` (websocket), config flags.
