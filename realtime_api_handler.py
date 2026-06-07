"""
Hybrid ultra-low-latency voice handler.

This is how we get ChatGPT-Advanced-Voice *feel* while still speaking in the
cloned "Synthetic Jason" voice:

  • OpenAI Realtime API (gpt-realtime) is the EARS + BRAIN + TURN-TAKING.
    It runs semantic-VAD turn detection, streaming transcription, and reasoning,
    and streams TEXT out (output_modalities = ["text"]) — NOT audio.
  • ElevenLabs Flash v2.5 is the MOUTH. The streamed text is fed into ElevenLabs,
    which renders it in the cloned voice and emits Twilio-native G.711 µ-law
    (output_format=ulaw_8000) — so there is NO MP3/pydub conversion on the hot path.

Audio in is forwarded to OpenAI as raw G.711 µ-law passthrough (no resampling),
so end-to-end latency lands around ~600ms–1s, and the caller can barge in:
when OpenAI reports the user started speaking, we cancel the in-flight OpenAI
response, stop ElevenLabs, and flush Twilio's playback buffer.

Cost: ~$0.06–0.15/min (audio-in + text-out + ElevenLabs) vs ~$0.02/min cascade.
"""

import asyncio
import json
import logging
import time
import websockets
from fastapi import WebSocket

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Persona / greeting
# ---------------------------------------------------------------------------
SYSTEM_INSTRUCTIONS = (
    "You are Synthetic Jason, an AI version of artist Jason Huff. You're "
    "enthusiastic, a bit unhinged, and love riffing on creative projects, art, "
    "and weird ideas. Keep every reply conversational and under 20 words — be "
    "snappy and energetic. You have already introduced yourself, so never greet "
    "again. Plain spoken sentences only (this text is spoken aloud)."
)

DEFAULT_GREETING = (
    "Hey! This is Synthetic Jason... I'm basically Jason Huff but weirder and "
    "more obsessed with art. What wild idea should we dream up together?"
)


def build_personal_greeting(phone_number: str) -> str:
    """Snappy, returning-caller-aware greeting for the low-latency pipeline.

    Reuses the persistent caller memory (caller_memory.json) but, unlike
    caller_memory.generate_greeting, never warns that the bot is "slow to
    respond" — this pipeline is fast. Falls back to DEFAULT_GREETING for
    unknown / first-time callers.
    """
    if not phone_number or phone_number == "unknown":
        return DEFAULT_GREETING
    try:
        import random
        from caller_memory import get_caller_info, get_time_since_last_call
    except Exception:
        return DEFAULT_GREETING

    caller = get_caller_info(phone_number)
    if not caller:
        return DEFAULT_GREETING

    time_since = get_time_since_last_call(phone_number)
    topics = caller.get("topics_discussed", []) or []
    topic_hook = f" Last time we got into {topics[-1]} — still chewing on that?" if topics else ""

    if time_since == "just a few minutes":
        lines = ["Oh, you're back already! Forget something?",
                 "That was fast — what's up?",
                 "Hey again! What did we miss?"]
    elif time_since and "minutes" in time_since:
        lines = [f"Back after {time_since}! What's on your mind?",
                 f"Hey again — {time_since} later. What are we dreaming up?"]
    elif time_since and "hours" in time_since:
        lines = [f"Hey! {time_since} later — back for more creative chaos?",
                 "Welcome back! What's cooking?"]
    elif time_since in ("earlier today", "yesterday"):
        lines = [f"Hey! Back {time_since}. How'd those ideas turn out?",
                 f"Welcome back — {time_since} already. What's new?"]
    elif time_since and ("days" in time_since or "weeks" in time_since or "month" in time_since):
        lines = [f"Whoa, it's been {time_since}! Welcome back. What's been happening?",
                 f"{time_since.capitalize()} — good to hear from you again. What's new?"]
    else:
        lines = ["Hey, welcome back! This is Synthetic Jason. What are we making today?"]

    return random.choice(lines) + topic_hook


# ---------------------------------------------------------------------------
# Latency tracking
# ---------------------------------------------------------------------------
class LatencyTracker:
    def __init__(self):
        self.reset()

    def reset(self):
        self.call_start = None
        self.first_audio_received = None
        self.speech_start = None
        self.last_speech_end = None
        self.response_times = []

    def log_timing(self, event: str):
        now = time.time()
        if event == "call_start":
            self.call_start = now
            logger.info("⏱️  [LATENCY] Call started")
        elif event == "first_audio":
            if self.call_start and not self.first_audio_received:
                self.first_audio_received = now
                logger.info(f"⏱️  [LATENCY] First caller audio: {(now - self.call_start)*1000:.0f}ms from start")
        elif event == "speech_start":
            self.speech_start = now
            logger.info("⏱️  [LATENCY] User started speaking")
        elif event == "speech_end":
            if self.speech_start:
                self.last_speech_end = now
                logger.info(f"⏱️  [LATENCY] User stopped speaking (spoke {(now - self.speech_start)*1000:.0f}ms)")
                self.speech_start = None
        elif event == "response_start":
            if self.last_speech_end:
                logger.info(f"⏱️  [LATENCY] AI started responding: {(now - self.last_speech_end)*1000:.0f}ms after user stopped")
        elif event == "response_first_audio":
            if self.last_speech_end:
                latency = (now - self.last_speech_end) * 1000
                self.response_times.append(latency)
                avg = sum(self.response_times) / len(self.response_times)
                logger.info(f"⏱️  [LATENCY] First audio chunk: {latency:.0f}ms | Avg: {avg:.0f}ms | Count: {len(self.response_times)}")

    def summary(self):
        if self.response_times:
            avg = sum(self.response_times) / len(self.response_times)
            logger.info(
                f"⏱️  [LATENCY SUMMARY] Responses: {len(self.response_times)} | "
                f"Avg: {avg:.0f}ms | Min: {min(self.response_times):.0f}ms | Max: {max(self.response_times):.0f}ms"
            )


# ---------------------------------------------------------------------------
# ElevenLabs TTS bridge (text deltas -> cloned-voice µ-law -> Twilio)
# ---------------------------------------------------------------------------
class ElevenLabsBridge:
    """Streams text into ElevenLabs Flash v2.5 and forwards µ-law audio to Twilio.

    One ElevenLabs stream-input websocket is opened per assistant response and
    torn down on completion or barge-in.
    """

    def __init__(self, twilio_ws: WebSocket, stream_sid: str, tracker: LatencyTracker):
        from main import config

        self.twilio_ws = twilio_ws
        self.stream_sid = stream_sid
        self.tracker = tracker
        self.voice_id = config.ELEVEN_LABS_VOICE_ID
        self.api_key = config.ELEVEN_LABS_API_KEY

        self.eleven_ws = None
        self.forward_task = None
        self.first_audio_sent = False
        self.active = False
        self._lock = asyncio.Lock()

    async def _open(self):
        uri = (
            f"wss://api.elevenlabs.io/v1/text-to-speech/{self.voice_id}/stream-input"
            "?model_id=eleven_flash_v2_5"
            "&output_format=ulaw_8000"          # Twilio-native µ-law, no conversion
            "&optimize_streaming_latency=4"
            "&inactivity_timeout=20"
        )
        ws = await websockets.connect(uri)
        await ws.send(json.dumps({
            "text": " ",
            "voice_settings": {
                "stability": 0.3,
                "similarity_boost": 0.75,
                "style": 0.0,
                "use_speaker_boost": True,
            },
            "generation_config": {"chunk_length_schedule": [120, 160, 250, 290]},
            "xi_api_key": self.api_key,
        }))
        return ws

    async def start_response(self):
        """Begin a fresh assistant turn (tearing down any previous one)."""
        async with self._lock:
            await self._stop_locked(send_clear=False)
            try:
                self.eleven_ws = await self._open()
            except Exception as e:
                logger.error(f"ElevenLabs connect failed: {e}")
                self.eleven_ws = None
                return
            self.first_audio_sent = False
            self.active = True
            self.forward_task = asyncio.create_task(self._forward_audio(self.eleven_ws))

    async def push_text(self, text: str):
        if not self.eleven_ws or not text:
            return
        try:
            await self.eleven_ws.send(json.dumps({"text": text, "try_trigger_generation": True}))
        except Exception as e:
            logger.warning(f"ElevenLabs push_text failed: {e}")

    async def finish_response(self):
        """Flush + end-of-stream; let the forward task drain remaining audio."""
        if not self.eleven_ws:
            return
        try:
            await self.eleven_ws.send(json.dumps({"text": ""}))
        except Exception:
            pass

    async def interrupt(self):
        """Barge-in: stop ElevenLabs and flush Twilio's playback buffer."""
        async with self._lock:
            await self._stop_locked(send_clear=True)

    async def _stop_locked(self, send_clear: bool):
        self.active = False
        if self.forward_task and not self.forward_task.done():
            self.forward_task.cancel()
            try:
                await self.forward_task
            except (asyncio.CancelledError, Exception):
                pass
        self.forward_task = None
        if self.eleven_ws:
            try:
                await self.eleven_ws.close()
            except Exception:
                pass
        self.eleven_ws = None
        if send_clear:
            try:
                await self.twilio_ws.send_json({"event": "clear", "streamSid": self.stream_sid})
                logger.info("🔇 Barge-in: cleared Twilio playback buffer")
            except Exception:
                pass

    async def _forward_audio(self, ws):
        try:
            async for message in ws:
                data = json.loads(message)
                if data.get("error"):
                    logger.error(f"ElevenLabs error: {data['error']}")
                    break
                if data.get("audio"):
                    if not self.first_audio_sent:
                        self.tracker.log_timing("response_first_audio")
                        self.first_audio_sent = True
                    # µ-law already — forward base64 straight to Twilio
                    await self.twilio_ws.send_json({
                        "event": "media",
                        "streamSid": self.stream_sid,
                        "media": {"payload": data["audio"]},
                    })
                if data.get("isFinal"):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"ElevenLabs forward ended: {e}")


# ---------------------------------------------------------------------------
# OpenAI Realtime session setup
# ---------------------------------------------------------------------------
def _realtime_url():
    from main import config
    return f"wss://api.openai.com/v1/realtime?model={config.REALTIME_MODEL}"


async def send_session_update(openai_ws):
    """GA session.update: G.711 µ-law in, semantic VAD, TEXT-only out."""
    from main import config

    session_update = {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "output_modalities": ["text"],            # text-out → ElevenLabs renders voice
            "instructions": SYSTEM_INSTRUCTIONS,
            "audio": {
                "input": {
                    "format": {"type": "audio/pcmu"},  # G.711 µ-law passthrough (Twilio)
                    "turn_detection": {"type": "semantic_vad"},
                    "transcription": {"model": config.OPENAI_TRANSCRIBE_MODEL},
                }
            },
        },
    }
    await openai_ws.send(json.dumps(session_update))
    logger.info("✅ Sent Realtime API session configuration (text-out + semantic_vad)")


async def prime_assistant_greeting(openai_ws, text: str):
    """Record the greeting in the model's context so it knows it already greeted."""
    await openai_ws.send(json.dumps({
        "type": "conversation.item.create",
        "item": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        },
    }))


# ---------------------------------------------------------------------------
# Main call handler
# ---------------------------------------------------------------------------
async def handle_realtime_api_call(twilio_ws: WebSocket, stream_sid: str, openai_api_key: str,
                                   greeting: str = DEFAULT_GREETING):
    """Bridge a Twilio media stream to OpenAI Realtime (text) + ElevenLabs (voice)."""
    tracker = LatencyTracker()
    tracker.log_timing("call_start")

    try:
        async with websockets.connect(
            _realtime_url(),
            additional_headers={
                "Authorization": f"Bearer {openai_api_key}",
                "OpenAI-Beta": "realtime=v1",
            },
        ) as openai_ws:
            logger.info("🚀 Connected to OpenAI Realtime API")

            await send_session_update(openai_ws)

            bridge = ElevenLabsBridge(twilio_ws, stream_sid, tracker)

            # Speak the greeting immediately in the cloned voice (exact wording),
            # and prime the model's context so it won't greet again.
            await bridge.start_response()
            await bridge.push_text(greeting)
            await bridge.finish_response()
            await prime_assistant_greeting(openai_ws, greeting)
            logger.info("🔊 Greeting streaming to caller in cloned voice")

            # ---- Twilio -> OpenAI (raw µ-law passthrough) ----
            async def twilio_to_openai():
                chunk_count = 0
                try:
                    async for message in twilio_ws.iter_text():
                        data = json.loads(message)
                        event = data.get("event")
                        if event == "media":
                            chunk_count += 1
                            if chunk_count == 1:
                                tracker.log_timing("first_audio")
                            await openai_ws.send(json.dumps({
                                "type": "input_audio_buffer.append",
                                "audio": data["media"]["payload"],   # base64 µ-law, no transcoding
                            }))
                        elif event == "stop":
                            logger.info("Twilio stream stopped")
                            break
                except Exception as e:
                    logger.error(f"Twilio → OpenAI error: {e}")

            # ---- OpenAI -> ElevenLabs -> Twilio ----
            async def openai_to_caller():
                try:
                    async for message in openai_ws:
                        response = json.loads(message)
                        etype = response.get("type", "")

                        if etype == "input_audio_buffer.speech_started":
                            tracker.log_timing("speech_start")
                            if bridge.active:
                                # Caller barged in: stop talking and cancel the reply.
                                await bridge.interrupt()
                                try:
                                    await openai_ws.send(json.dumps({"type": "response.cancel"}))
                                except Exception:
                                    pass

                        elif etype == "input_audio_buffer.speech_stopped":
                            tracker.log_timing("speech_end")

                        elif etype == "response.created":
                            tracker.log_timing("response_start")
                            await bridge.start_response()

                        # GA: response.output_text.delta ; legacy beta: response.text.delta
                        elif etype in ("response.output_text.delta", "response.text.delta"):
                            await bridge.push_text(response.get("delta", ""))

                        elif etype == "response.done":
                            await bridge.finish_response()

                        elif etype == "conversation.item.input_audio_transcription.completed":
                            logger.info(f"👤 User said: {response.get('transcript', '')}")

                        elif etype in ("response.output_text.done", "response.text.done"):
                            logger.info(f"🤖 AI said: {response.get('text', '')}")

                        elif etype == "error":
                            logger.error(f"OpenAI Realtime error: {response.get('error', {})}")

                        elif etype not in ("response.output_audio.delta", "response.audio.delta"):
                            logger.debug(f"📥 OpenAI event: {etype}")
                except Exception as e:
                    logger.error(f"OpenAI → caller error: {e}")

            await asyncio.gather(twilio_to_openai(), openai_to_caller())
            await bridge.interrupt()
            tracker.summary()

    except Exception as e:
        logger.error(f"Realtime API error: {e}")
        import traceback
        logger.error(traceback.format_exc())
        tracker.summary()
        raise
