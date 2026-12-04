import pytest

pytestmark = pytest.mark.channel_voice

import asyncio
import os
import queue
import struct
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tests.test_agent_chat_flow import CapturingModelClient
from xagent.core.agent import Agent
from xagent.core.config import ReplyType
from xagent.core.runtime import (
    ContactEntry,
    SubconsciousDelivery,
    enqueue_scheduled_task,
    list_active_task_records,
)
from xagent.interfaces.voice.config import (
    SONIOX_ENDPOINT_LATENCY_LEVEL,
    SONIOX_ENDPOINT_SENSITIVITY,
    SONIOX_MAX_ENDPOINT_DELAY_MS,
    SONIOX_STT_MODEL,
    SONIOX_TTS_MAX_TEXT_CHARS,
    SONIOX_TTS_MODEL,
    VoiceChannelConfig,
    VoiceRuntimeProfile,
    VoiceSpeechStyle,
)
from xagent.interfaces.voice.attention import VoiceAttentionConfig, VoiceAttentionGate
from xagent.interfaces.voice.floor import FloorState
from xagent.interfaces.voice.preemptive import (
    PreemptiveGenerationConfig,
    PreemptiveGenerationController,
    transcripts_compatible,
)
from xagent.interfaces.voice.presence import SttLifecycleController, VoicePresenceConfig, pcm16_rms
from xagent.interfaces.voice.proactive import ProactiveSpeechLimiter
from xagent.interfaces.voice.speakers import SpeakerBindingStore
from xagent.schemas import ParticipationDecision, RoleType
from xagent.interfaces.voice.spoken_ledger import SpokenLedger
from xagent.interfaces.voice.runtime import VoiceRuntime, VoiceRuntimeOptions
from xagent.interfaces.voice.types import VoiceUtterance
from xagent.interfaces.voice.soniox import (
    SonioxRealtimeSTT,
    SonioxRealtimeTTS,
    SonioxSTTCallbacks,
    SonioxVoiceError,
    _split_text_chunk,
)


class FakeMicrophone:
    def iter_chunks(self, *, pause_event: threading.Event, stop_event: threading.Event):
        del pause_event, stop_event
        yield b"audio"


class FakeRecognizer:
    def __init__(self, utterances):
        self.utterances = list(utterances)

    def iter_utterances(self, audio_chunks, *, pause_event: threading.Event, stop_event: threading.Event):
        del pause_event, stop_event
        list(audio_chunks)
        yield from self.utterances


class FakeSynthesizer:
    def __init__(self):
        self.calls = []
        self.cancelled = False

    def synthesize_chunks(self, text_chunks, *, language: str, stop_event: threading.Event, **kwargs):
        del stop_event, kwargs
        chunks = list(text_chunks)
        self.calls.append({"language": language, "chunks": chunks})
        for chunk in chunks:
            yield chunk.encode()

    def cancel(self):
        self.cancelled = True


class FailingOnceSynthesizer(FakeSynthesizer):
    def synthesize_chunks(self, text_chunks, *, language: str, stop_event: threading.Event, **kwargs):
        del kwargs
        chunks = list(text_chunks)
        self.calls.append({"language": language, "chunks": chunks})
        if len(self.calls) == 1:
            raise RuntimeError("tts unavailable")
        yield from (chunk.encode() for chunk in chunks)


class FakePlayer:
    def __init__(self):
        self.played = []
        self.pause_was_set = False
        self.pause_event = None

    def play_chunks(self, chunks, *, stop_event: threading.Event):
        del stop_event
        if self.pause_event is not None:
            self.pause_was_set = self.pause_event.is_set()
        self.played.extend(chunks)


class FakeAgent:
    async def chat_events(self, **kwargs):
        self.kwargs = kwargs
        yield {"type": "message_delta", "message_id": "m1", "delta": "hello "}
        yield {"type": "message_delta", "message_id": "m1", "delta": "there."}
        yield {"type": "message_done", "message_id": "m1", "content": "hello there."}


class FailingFirstAgent:
    def __init__(self):
        self.calls = 0

    async def chat_events(self, **kwargs):
        self.calls += 1
        if self.calls == 1:
            yield {"type": "error", "error": "model unavailable"}
            return
        yield {"type": "message_done", "message_id": str(self.calls), "content": "recovered"}


def voice_config(data=None, *, profile="headset", echo_managed=False):
    payload = {"api_key": "test-key", **(data or {})}
    config = VoiceChannelConfig.from_dict(payload)
    config.apply_runtime_profile(
        VoiceRuntimeProfile(name=profile, echo_managed=echo_managed)
    )
    return config


class VoiceConfigTests(unittest.TestCase):
    def test_minimal_configuration_uses_fixed_defaults(self):
        config = VoiceChannelConfig.from_dict({"api_key": "key"})

        self.assertEqual(config.voice, "Nina")
        self.assertEqual(config.languages, ["zh", "en"])
        self.assertEqual(config.fallback_language, "zh")
        self.assertEqual(config.speed, 1.0)
        self.assertNotIn("audio", config.to_public_dict())

    def test_session_can_override_shared_speech_style(self):
        config = VoiceChannelConfig.from_dict({"api_key": "key"})
        config.apply_speech_style(VoiceSpeechStyle(voice="Ava", speed=1.2))

        self.assertEqual(config.voice, "Ava")
        self.assertEqual(config.speed, 1.2)

    def test_accepts_shared_voice_name_and_speed(self):
        config = VoiceChannelConfig.from_dict({"api_key": "key", "voice": "Daniel"})
        self.assertEqual(config.speaking_voice, "Daniel")
        self.assertEqual(config.to_public_dict()["voice"], "Daniel")
        with self.assertRaisesRegex(ValueError, "non-empty"):
            VoiceChannelConfig.from_dict({"api_key": "key", "voice": "  "})
        configured = VoiceChannelConfig.from_dict({"api_key": "key", "speed": 1.2})
        self.assertEqual(configured.speaking_speed, 1.2)
        self.assertEqual(configured.to_public_dict()["speed"], 1.2)

    def test_full_flat_configuration(self):
        config = VoiceChannelConfig.from_dict(
            {
                "api_key": " key ",
                "languages": ["en", "zh", "en"],
                "audio": {"input": "Mic", "output": 2},
            }
        )

        self.assertEqual(config.api_key, "key")
        self.assertEqual(config.languages, ["zh", "en"])
        self.assertEqual(config.fallback_language, "zh")
        self.assertNotIn("audio", config.to_public_dict())

    def test_api_key_falls_back_to_environment(self):
        with patch.dict(os.environ, {"SONIOX_API_KEY": "environment-key"}):
            config = VoiceChannelConfig.from_dict({})
            self.assertEqual(config.resolved_api_key(), "environment-key")

    def test_placeholder_falls_back_to_environment(self):
        with patch.dict(os.environ, {"SONIOX_API_KEY": "environment-key"}):
            config = VoiceChannelConfig.from_dict({"api_key": "your_soniox_api_key_here"})
            self.assertEqual(config.resolved_api_key(), "environment-key")

    def test_missing_credentials_fail(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "SONIOX_API_KEY"):
                VoiceChannelConfig.from_dict({}).resolved_api_key()

    def test_legacy_languages_do_not_change_runtime_hints(self):
        config = VoiceChannelConfig.from_dict({"languages": [" "]})
        self.assertEqual(config.languages, ["zh", "en"])

    def test_interruptions_require_explicit_enablement(self):
        config = VoiceChannelConfig.from_dict({"api_key": "key"})
        self.assertFalse(config.enable_interruptions)
        config.apply_runtime_profile(
            VoiceRuntimeProfile(name="room", echo_managed=True)
        )
        self.assertFalse(config.enable_interruptions)
        config = VoiceChannelConfig.from_dict({"api_key": "key", "interruptions": True})
        self.assertTrue(config.enable_interruptions)
        self.assertTrue(config.return_timestamps)

    def test_rejects_profile_key(self):
        with self.assertRaisesRegex(ValueError, "Unknown voice setting"):
            VoiceChannelConfig.from_dict({"api_key": "key", "profile": "headset"})

    def test_rejects_unknown_voice_keys(self):
        with self.assertRaisesRegex(ValueError, "Unknown voice setting"):
            VoiceChannelConfig.from_dict({"api_key": "key", "enable_interruptions": True})


class FakeSTTSession:
    def __init__(self, events):
        self.events = events
        self.sent = []
        self.pause_calls = []
        self.resume_calls = 0
        self.closed = False
        self.audio_sent = threading.Event()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def send_byte_chunk(self, chunk):
        self.sent.append(chunk)
        self.audio_sent.set()

    def pause(self, *, finalize=True):
        self.pause_calls.append(finalize)

    def resume(self):
        self.resume_calls += 1

    def receive_events(self):
        self.audio_sent.wait(0.5)
        yield from self.events

    def close(self):
        self.closed = True


class FakeTTSConnection:
    def __init__(self, audio=(b"one", b"two")):
        self.audio = audio
        self.sent = []
        self.finished = threading.Event()
        self.cancelled = 0
        self.closed = False
        self.keepalive = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def send_text_chunk(self, text, *, text_end=False):
        self.sent.append((text, text_end))

    def finish(self):
        self.finished.set()

    def cancel(self):
        self.cancelled += 1
        self.finished.set()

    def receive_audio_chunks(self):
        self.finished.wait(1.0)
        if not self.cancelled:
            yield from self.audio

    def close(self):
        self.closed = True
        self.finished.set()


class FakeTTSEvent:
    def __init__(self, *, audio=None, error_code=None, terminated=False):
        self.audio = None
        self._audio_bytes = audio
        self.error_code = error_code
        self.terminated = terminated
        self.timestamps = None

    def audio_bytes(self):
        return self._audio_bytes


class FakeTTSStream:
    def __init__(self, connection, config):
        self.connection = connection
        self.config = config

    def send_text_chunk(self, text, *, text_end=False):
        self.connection.send_text_chunk(text, text_end=text_end)

    def finish(self):
        self.connection.finish()

    def cancel(self):
        self.connection.cancel()

    def keep_alive(self):
        self.connection.keepalive += 1

    def receive_events(self):
        self.connection.finished.wait(1.0)
        if not self.connection.cancelled:
            for chunk in self.connection.audio:
                yield FakeTTSEvent(audio=chunk, terminated=False)
        yield FakeTTSEvent(terminated=True)


class FakeTTSMux:
    def __init__(self, connection):
        self.connection = connection
        self.configs = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def open_stream(self, *, config):
        self.configs.append(config)
        return FakeTTSStream(self.connection, config)

    def keep_alive(self):
        self.connection.keepalive += 1

    def close(self):
        self.connection.close()


class FakeRealtimeEndpoint:
    def __init__(self, session):
        self.session = session
        self.configs = []

    def connect(self, *, config):
        self.configs.append(config)
        return self.session


class FakeTTSEndpoint:
    def __init__(self, connection):
        self.connection = connection
        self.configs = []
        self.muxes = []

    def connect(self, *, config):
        self.configs.append(config)
        return self.connection

    def connect_multi_stream(self, **kwargs):
        del kwargs
        mux = FakeTTSMux(self.connection)
        self.muxes.append(mux)
        return mux


class FakeClient:
    def __init__(self, *, stt_session=None, tts_connection=None):
        self.realtime = SimpleNamespace(
            stt=FakeRealtimeEndpoint(stt_session),
            tts=FakeTTSEndpoint(tts_connection or FakeTTSConnection()),
        )


def token(text, *, final=True, language=None):
    return SimpleNamespace(text=text, is_final=final, language=language)


def event(*tokens, finished=False, error_code=None, error_type=None):
    return SimpleNamespace(
        tokens=list(tokens),
        finished=finished,
        error_code=error_code,
        error_message="failed" if error_code else None,
        model_extra={"error_type": error_type} if error_type else {},
    )


@pytest.mark.slow
class SonioxSDKAdapterTests(unittest.TestCase):
    def test_stt_close_releases_sdk_socket_and_blocked_audio_sender(self):
        from soniox.realtime.stt import RealtimeSTTSession

        released = threading.Event()
        sending = threading.Event()
        receiving = threading.Event()
        stopped = threading.Event()
        failures = []

        class Socket:
            def send(self, data):
                if isinstance(data, bytes):
                    sending.set()
                    released.wait(2)

            def recv(self):
                receiving.set()
                released.wait(2)
                return ""

            def close_socket(self):
                released.set()

        socket = Socket()
        client = SimpleNamespace(realtime=SimpleNamespace(stt=SimpleNamespace(
            connect=lambda config: RealtimeSTTSession("wss://stt.test", config),
        )))
        stt = SonioxRealtimeSTT(api_key="key", config=voice_config(), client=client)

        def recognize():
            try:
                list(stt.iter_utterances(iter([b"audio"]), pause_event=threading.Event(), stop_event=stopped))
            except Exception as exc:
                failures.append(exc)

        worker = threading.Thread(target=recognize, daemon=True)
        with patch("soniox.realtime.stt.sync_ws_connect", return_value=socket):
            worker.start()
            try:
                self.assertTrue(sending.wait(1))
                self.assertTrue(receiving.wait(1))
                stopped.set()
                stt.close()
                worker.join(timeout=0.3)
                self.assertFalse(worker.is_alive(), "SDK close left the recognizer waiting for the server")
                self.assertTrue(released.is_set())
                self.assertTrue(stt.resources_closed)
                self.assertEqual(failures, [])
            finally:
                stopped.set()
                released.set()
                worker.join(timeout=2)

    def test_tts_close_does_not_wait_for_remote_closing_handshake(self):
        from soniox.realtime.tts import RealtimeTTSMultiplexedConnection

        closed = threading.Event()

        class Socket:
            def close_socket(self):
                closed.set()

            def close(self):
                if not closed.is_set():
                    raise TimeoutError("peer does not acknowledge the closing handshake")

        mux = RealtimeTTSMultiplexedConnection("wss://tts.test", "key")
        mux._ws = Socket()
        tts = SonioxRealtimeTTS(api_key="key", config=voice_config(), client=FakeClient())
        tts._mux = mux

        tts.close()

        self.assertTrue(closed.is_set())
        self.assertIsNone(mux._ws)
        self.assertIsNone(tts._mux)

    def test_stt_shutdown_during_handshake_does_not_start_capture(self):
        entering = threading.Event()
        release = threading.Event()
        connected = Mock()

        class ConnectingSession(FakeSTTSession):
            def __enter__(self):
                entering.set()
                release.wait(2)
                return self

        session = ConnectingSession([])
        stt = SonioxRealtimeSTT(api_key="key", config=voice_config(),
            client=FakeClient(stt_session=session), callbacks=SonioxSTTCallbacks(on_connected=connected))
        worker = threading.Thread(target=lambda: list(stt.iter_utterances(
            iter([b"audio"]), pause_event=threading.Event(), stop_event=threading.Event())), daemon=True)
        worker.start()
        try:
            self.assertTrue(entering.wait(1))
            stt.close()
            release.set()
            worker.join(timeout=1)
            self.assertFalse(worker.is_alive())
            self.assertTrue(session.closed)
            self.assertTrue(stt.resources_closed)
            connected.assert_not_called()
            self.assertEqual(session.sent, [])
        finally:
            release.set()
            worker.join(timeout=2)

    def test_stt_uses_fixed_sdk_configuration(self):
        session = FakeSTTSession([])
        client = FakeClient(stt_session=session)
        stt = SonioxRealtimeSTT(api_key="key", config=voice_config(), client=client)

        config = stt._stt_config()

        self.assertEqual(config.model, SONIOX_STT_MODEL)
        self.assertEqual(config.audio_format, "pcm_s16le")
        self.assertEqual(config.sample_rate, 16000)
        self.assertEqual(config.num_channels, 1)
        self.assertTrue(config.enable_endpoint_detection)
        self.assertEqual(config.endpoint_latency_adjustment_level, SONIOX_ENDPOINT_LATENCY_LEVEL)
        self.assertEqual(config.endpoint_sensitivity, 0.4)
        self.assertEqual(config.max_endpoint_delay_ms, 1_000)
        self.assertTrue(config.enable_language_identification)
        self.assertFalse(config.enable_speaker_diarization)

    def test_stt_aggregates_only_final_tokens_until_end_and_selects_main_language(self):
        session = FakeSTTSession(
            [
                event(token("draft", final=False, language="en")),
                event(
                    token("你", language="zh"),
                    token("好", language="zh"),
                    token("!", language="en"),
                    token("<end>", language="zh"),
                ),
            ]
        )
        stt = SonioxRealtimeSTT(
            api_key="key",
            config=voice_config(),
            client=FakeClient(stt_session=session),
        )

        utterances = list(
            stt._iter_session(
                [b"audio"],
                pause_event=threading.Event(),
                stop_event=threading.Event(),
                session_stop=threading.Event(),
            )
        )

        self.assertEqual(utterances, [VoiceUtterance(text="你好!", language="zh")])

    def test_stt_delegates_pause_resume_and_keepalive_to_sdk(self):
        pause_event = threading.Event()
        session = FakeSTTSession([event(finished=True)])

        def audio_chunks():
            pause_event.set()
            yield b""
            pause_event.clear()
            yield b"audio"

        stt = SonioxRealtimeSTT(
            api_key="key",
            config=voice_config(),
            client=FakeClient(stt_session=session),
        )
        list(
            stt._iter_session(
                audio_chunks(),
                pause_event=pause_event,
                stop_event=threading.Event(),
                session_stop=threading.Event(),
            )
        )

        self.assertEqual(session.pause_calls, [False])
        self.assertEqual(session.resume_calls, 1)
        self.assertEqual(session.sent, [b"audio"])

    def test_stt_disconnect_notifies_before_session_cleanup(self):
        order = []
        stt = SonioxRealtimeSTT(api_key='key', config=voice_config(),
            client=FakeClient(stt_session=FakeSTTSession([])),
            callbacks=SonioxSTTCallbacks(on_disconnected=lambda: order.append('unavailable')))
        with patch.object(stt, '_close_session', side_effect=lambda _: order.append('close')):
            list(stt._iter_session([], pause_event=threading.Event(), stop_event=threading.Event(), session_stop=threading.Event()))
        self.assertEqual(order[:2], ['unavailable', 'close'])

    def test_stt_keeps_idle_input_alive_and_resumes_with_the_first_audio_chunk(self):
        session = FakeSTTSession([])
        errors = queue.Queue()
        SonioxRealtimeSTT._send_audio_loop(
            session,
            [b'', b'', b'first', b'', b'', b'next'],
            threading.Event(), threading.Event(), threading.Event(), errors, None,
        )
        self.assertTrue(errors.empty())
        self.assertEqual(session.pause_calls, [False, False])
        self.assertEqual(session.resume_calls, 2)
        self.assertEqual(session.sent, [b'first', b'next'])

    def test_stt_reconnects_for_service_and_max_duration_errors(self):
        stt = SonioxRealtimeSTT(
            api_key="key",
            config=voice_config(),
            client=FakeClient(stt_session=FakeSTTSession([])),
        )
        utterance = VoiceUtterance("next", "en")
        for error_type in ("service_unavailable", "max_duration_reached", "internal_error"):
            with self.subTest(error_type=error_type):
                with patch.object(
                    stt,
                    "_iter_session",
                    side_effect=[
                        SonioxVoiceError("retry", error_type=error_type),
                        iter([utterance]),
                    ],
                ), patch("xagent.interfaces.voice.soniox.STT_RECONNECT_BASE_SECONDS", 0):
                    iterator = stt.iter_utterances(
                        [],
                        pause_event=threading.Event(),
                        stop_event=threading.Event(),
                    )
                    self.assertEqual(next(iterator), utterance)
                    iterator.close()

    def test_stt_idle_shutdown_wakes_locally_and_replays_the_wake_chunk(self):
        lifecycle = SttLifecycleController(
            VoicePresenceConfig(close_stt_after_idle_seconds=120.0, wake_energy_rms=10.0)
        )
        silence = b"\x00\x00" * 100
        wake_chunk = b"\x00\x10" * 100
        following_chunk = b"following"
        seen_chunks = []
        session_calls = 0
        reconnecting = Mock()
        wake_connecting = Mock()
        utterance = VoiceUtterance("awake", "en")
        stt = SonioxRealtimeSTT(
            api_key="key",
            config=voice_config(),
            client=FakeClient(stt_session=FakeSTTSession([])),
            callbacks=SonioxSTTCallbacks(on_reconnecting=reconnecting, on_wake_connecting=wake_connecting),
            lifecycle=lifecycle,
        )

        def session(chunks, **kwargs):
            nonlocal session_calls
            del kwargs
            session_calls += 1
            if session_calls == 1:
                lifecycle.enter_sleep()
                return
            seen_chunks.extend([next(chunks), next(chunks)])
            yield utterance

        with patch.object(stt, "_iter_session", side_effect=session):
            iterator = stt.iter_utterances(
                iter([silence, wake_chunk, following_chunk]),
                pause_event=threading.Event(),
                stop_event=threading.Event(),
            )
            self.assertEqual(next(iterator), utterance)
            iterator.close()

        self.assertEqual(seen_chunks, [wake_chunk, following_chunk])
        self.assertEqual(session_calls, 2)
        wake_connecting.assert_called_once_with()
        self.assertFalse(lifecycle.is_sleeping())
        reconnecting.assert_not_called()

    def test_idle_shutdown_closes_session_before_waiting_for_wake(self):
        lifecycle = SttLifecycleController(
            VoicePresenceConfig(close_stt_after_idle_seconds=0.01, wake_energy_rms=10.0)
        )
        lifecycle._last_activity = 0.0
        session = FakeSTTSession([])
        session_stop = threading.Event()

        SonioxRealtimeSTT._send_audio_loop(
            session,
            iter([b"\x00\x00" * 100]),
            threading.Event(),
            threading.Event(),
            session_stop,
            queue.Queue(),
            lifecycle,
        )

        self.assertTrue(lifecycle.is_sleeping())
        self.assertTrue(session_stop.is_set())
        self.assertTrue(session.closed)

    def test_stt_exposes_nonrecoverable_errors(self):
        stt = SonioxRealtimeSTT(
            api_key="key",
            config=voice_config(),
            client=FakeClient(stt_session=FakeSTTSession([])),
        )
        with patch.object(
            stt,
            "_iter_session",
            side_effect=SonioxVoiceError("unauthorized", error_type="unauthorized"),
        ):
            with self.assertRaisesRegex(SonioxVoiceError, "unauthorized"):
                next(
                    stt.iter_utterances(
                        [],
                        pause_event=threading.Event(),
                        stop_event=threading.Event(),
                    )
                )

    def test_tts_does_not_connect_before_nonempty_text(self):
        connection = FakeTTSConnection()
        client = FakeClient(tts_connection=connection)
        tts = SonioxRealtimeTTS(api_key="key", config=voice_config(), client=client)

        self.assertEqual(list(tts.synthesize_chunks([], language="zh", stop_event=threading.Event())), [])
        self.assertEqual(client.realtime.tts.muxes, [])

    def test_tts_sends_deltas_immediately_and_splits_only_at_api_limit(self):
        connection = FakeTTSConnection()
        client = FakeClient(tts_connection=connection)
        tts = SonioxRealtimeTTS(api_key="key", config=voice_config(), client=client)
        long_text = "a" * (SONIOX_TTS_MAX_TEXT_CHARS + 3)

        audio = list(
            tts.synthesize_chunks(
                ["one", "two", long_text],
                language="en",
                stop_event=threading.Event(),
            )
        )

        self.assertEqual(audio, [b"one", b"two"])
        self.assertEqual(connection.sent[0:2], [("one", False), ("two", False)])
        self.assertEqual(len(connection.sent[2][0]), SONIOX_TTS_MAX_TEXT_CHARS)
        self.assertEqual(connection.sent[3], ("aaa", False))
        sdk_config = client.realtime.tts.muxes[0].configs[0]
        self.assertEqual(sdk_config.model, SONIOX_TTS_MODEL)
        self.assertEqual(sdk_config.sample_rate, 24000)
        self.assertTrue(sdk_config.return_timestamps)

    def test_tts_cancels_when_stopped(self):
        stop_event = threading.Event()
        stop_event.set()
        connection = FakeTTSConnection()
        tts = SonioxRealtimeTTS(
            api_key="key",
            config=voice_config(),
            client=FakeClient(tts_connection=connection),
        )

        self.assertEqual(list(tts.synthesize_chunks(["hello"], language="en", stop_event=stop_event)), [])
        self.assertEqual(connection.cancelled, 0)

    def test_tts_recovers_after_previous_turn_was_cancelled(self):
        connection = FakeTTSConnection()
        tts = SonioxRealtimeTTS(
            api_key="key",
            config=voice_config(),
            client=FakeClient(tts_connection=connection),
        )
        tts.cancel()

        audio = list(tts.synthesize_chunks(["hello"], language="en", stop_event=threading.Event()))

        self.assertEqual(audio, [b"one", b"two"])

    def test_tts_ends_idle_stream_and_starts_another_for_later_text(self):
        next_chunk = threading.Event()

        class GapConnection(FakeTTSConnection):
            def finish(self):
                super().finish()
                next_chunk.set()

        class GapMux(FakeTTSMux):
            def open_stream(self, *, config):
                self.connection.finished.clear()
                return super().open_stream(config=config)

        def text_chunks():
            yield "before tool"
            next_chunk.wait(1.0)
            yield "after tool"

        connection = GapConnection(audio=(b"audio",))
        client = FakeClient(tts_connection=connection)
        mux = GapMux(connection)
        client.realtime.tts.connect_multi_stream = lambda **kwargs: mux
        tts = SonioxRealtimeTTS(api_key="key", config=voice_config(), client=client)

        with patch("xagent.interfaces.voice.soniox.TTS_STREAM_IDLE_FLUSH_SECONDS", 0.01):
            audio = list(tts.synthesize_chunks(text_chunks(), language="en", stop_event=threading.Event()))

        self.assertEqual(audio, [b"audio", b"audio"])
        self.assertEqual(len(mux.configs), 2)
        self.assertEqual(
            connection.sent,
            [("before tool", False), ("after tool", False)],
        )

    def test_tts_stream_error_is_not_silenced(self):
        class ErrorStream(FakeTTSStream):
            def receive_events(self):
                self.connection.finished.wait(1.0)
                raise SonioxVoiceError("request_timeout")
                yield

        class ErrorMux(FakeTTSMux):
            def open_stream(self, *, config):
                self.configs.append(config)
                return ErrorStream(self.connection, config)

        connection = FakeTTSConnection()
        client = FakeClient(tts_connection=connection)
        client.realtime.tts.connect_multi_stream = lambda **kwargs: ErrorMux(connection)
        tts = SonioxRealtimeTTS(api_key="key", config=voice_config(), client=client)

        with self.assertRaisesRegex(SonioxVoiceError, "request_timeout"):
            list(tts.synthesize_chunks(["hello"], language="en", stop_event=threading.Event()))

    def test_text_split_has_no_small_delta_buffering(self):
        self.assertEqual(list(_split_text_chunk("abc")), ["abc"])


class VoiceRuntimeTests(unittest.TestCase):
    def test_voice_cancellation_uses_its_turn_and_keeps_other_voice_work(self):
        from xagent.core.inbox import AgentInbox
        agent = FakeAgent()
        agent.inbox = AgentInbox()
        agent.abort = Mock(side_effect=lambda turn_id, **kwargs: agent.inbox.request_abort(turn_id, **kwargs))
        runtime = self.make_runtime(agent=agent)
        api = agent.inbox.reserve_turn(channel="api")
        own = agent.inbox.reserve_turn(channel="voice")
        another = agent.inbox.reserve_turn(channel="voice")
        runtime._active_voice_turn_id = own.turn_id
        runtime._abort_voice_turn()
        agent.abort.assert_called_once_with(own.turn_id, channel="voice")
        self.assertTrue(own.cancelled.is_set())
        self.assertFalse(api.cancelled.is_set())
        self.assertFalse(another.cancelled.is_set())

    def test_voice_supplement_targets_its_accepted_turn(self):
        async def run():
            agent = FakeAgent()
            agent.steer = AsyncMock(return_value=True)
            runtime = self.make_runtime(agent=agent)
            runtime._active_voice_turn_id = "own-voice-turn"
            runtime._utterance_queue = asyncio.Queue()
            runtime._steer_result = asyncio.get_running_loop().create_future()
            await runtime._utterance_queue.put(VoiceUtterance(text="also check tomorrow"))
            await runtime._steer_during_think("check today", asyncio.Event())
            agent.steer.assert_awaited_once_with(
                "own-voice-turn",
                "also check tomorrow",
                channel="voice",
                user_id="alice",
                room_name="local_room",
            )
            self.assertFalse(runtime._steer_result.done(), "a successfully steered turn must not start another reply")
        asyncio.run(run())

    def test_voice_supplement_starts_another_reply_when_steer_is_rejected(self):
        async def run():
            agent = FakeAgent()
            agent.steer = AsyncMock(return_value=False)
            runtime = self.make_runtime(agent=agent)
            runtime._active_voice_turn_id = "own-voice-turn"
            runtime._utterance_queue = asyncio.Queue()
            runtime._steer_result = asyncio.get_running_loop().create_future()
            await runtime._utterance_queue.put(VoiceUtterance(text="also check tomorrow"))
            await runtime._steer_during_think("check today", asyncio.Event())
            self.assertTrue(runtime._steer_result.done())
            self.assertEqual(runtime._steer_result.result(), "check today also check tomorrow")
        asyncio.run(run())

    def setUp(self):
        cooldown = patch("xagent.interfaces.voice.runtime._PLAYBACK_MICROPHONE_COOLDOWN_SECONDS", 0.0)
        cooldown.start()
        self.addCleanup(cooldown.stop)

    def make_runtime(
        self,
        *,
        agent=None,
        recognizer=None,
        synthesizer=None,
        player=None,
        tasks_dir=None,
        config=None,
        allow_proactive_output=False,
    ):
        runtime = VoiceRuntime(
            agent=agent or FakeAgent(),
            config=config or voice_config(),
            microphone=FakeMicrophone(),
            recognizer=recognizer or FakeRecognizer([]),
            synthesizer=synthesizer or FakeSynthesizer(),
            player=player or FakePlayer(),
            options=VoiceRuntimeOptions(
                user_id="alice",
                tasks_dir=tasks_dir,
                allow_proactive_output=allow_proactive_output,
            ),
            output=lambda *args, **kwargs: None,
        )
        return runtime

    def test_voice_mode_does_not_start_autonomous_output_by_default(self):
        runtime = self.make_runtime()

        self.assertFalse(runtime._proactive_speech_allowed())

    def test_configured_interruptions_control_microphone_during_reply(self):
        for mode, detected, paused in ((True, False, False), (False, True, True)):
            with self.subTest(mode=mode):
                player = FakePlayer()
                runtime = self.make_runtime(
                    config=voice_config({"interruptions": mode}, echo_managed=detected),
                    recognizer=FakeRecognizer([VoiceUtterance("你好", "zh")]),
                    player=player,
                )
                player.pause_event = runtime.pause_event
                asyncio.run(runtime.run_forever())
                self.assertTrue(player.played)
                self.assertEqual(player.pause_was_set, paused)

    def test_forced_interruptions_still_degrade_on_repeated_echo(self):
        async def run():
            runtime = self.make_runtime(config=voice_config({"interruptions": True}))
            runtime.recognizer.partial_relay = SimpleNamespace(snapshot=lambda: "hello there")
            runtime._floor.allow_duplex_capture = True
            stop = threading.Event()
            with patch("xagent.interfaces.voice.runtime.time", Mock(monotonic=Mock(side_effect=[0, 1, 2, 3]))), patch(
                "xagent.interfaces.voice.runtime.asyncio.sleep", new_callable=AsyncMock
            ), self.assertLogs("VoiceRuntime", level="WARNING") as logs:
                await runtime._monitor_barge_in(
                    playback_stop_event=stop,
                    spoken_ledger=SpokenLedger(),
                    reply_buffer=["hello there."],
                )
            self.assertIn("interruptions=true", " ".join(logs.output))
            self.assertFalse(runtime._duplex_capture_enabled)
            self.assertFalse(runtime._floor.allow_duplex_capture)
            self.assertTrue(runtime.pause_event.is_set())
            self.assertFalse(stop.is_set())
            self.assertIs(runtime.config.to_public_dict()["interruptions"], True)
            await runtime._release_microphone_after_playback()
            self.assertFalse(runtime.pause_event.is_set())
        asyncio.run(run())

    def test_forced_interruptions_cancel_reply_on_user_speech(self):
        async def run():
            agent = FakeAgent()
            agent.abort = Mock()
            runtime = self.make_runtime(agent=agent, config=voice_config({"interruptions": True}))
            runtime.recognizer.partial_relay = SimpleNamespace(snapshot=lambda: "wait stop")
            runtime._floor.state = FloorState.SPEAKING
            stop = threading.Event()
            interrupted = {"value": False}
            with patch("xagent.interfaces.voice.runtime.time", Mock(monotonic=Mock(side_effect=[0, 1]))), patch(
                "xagent.interfaces.voice.runtime.asyncio.sleep", new_callable=AsyncMock
            ):
                await runtime._monitor_barge_in(
                    playback_stop_event=stop,
                    spoken_ledger=SpokenLedger(),
                    reply_buffer=["hello there."],
                    interrupted_flag=interrupted,
                )
            self.assertTrue(stop.is_set())
            self.assertTrue(interrupted["value"])
            self.assertTrue(runtime.synthesizer.cancelled)
            agent.abort.assert_called_once()
            self.assertEqual(runtime._floor.state, FloorState.USER_SPEAKING)
            self.assertTrue(runtime._duplex_capture_enabled)
        asyncio.run(run())

    def test_routes_endpoint_to_agent_and_streamed_tts(self):
        agent = FakeAgent()
        synth = FakeSynthesizer()
        player = FakePlayer()
        runtime = self.make_runtime(
            agent=agent,
            recognizer=FakeRecognizer([VoiceUtterance("你好", "zh")]),
            synthesizer=synth,
            player=player,
        )
        player.pause_event = runtime.pause_event

        with self.assertLogs("VoiceRuntime", level="INFO") as logs:
            asyncio.run(runtime.run_forever())

        self.assertEqual(agent.kwargs["user_message"], "你好")
        self.assertIn("voice channel", agent.kwargs["channel_instructions"].lower())
        self.assertEqual(synth.calls[0], {"language": "en", "chunks": ["hello ", "there."]})
        self.assertEqual(player.played, [b"hello ", b"there."])
        self.assertTrue(player.pause_was_set)
        combined = "\n".join(logs.output)
        self.assertNotIn("endpoint_to_agent_first_text_ms", combined)
        self.assertIn("agent_first_text_to_tts_first_audio_ms", combined)
        self.assertIn("endpoint_to_first_audio_ms", combined)
        self.assertIn("turn_total_ms", combined)

    def test_tool_reply_retries_when_tts_returns_no_audio(self):
        class ToolAgent:
            async def chat_events(self, **kwargs):
                del kwargs
                yield {"type": "tool_call", "name": "web_fetch"}
                yield {"type": "message_done", "message_id": "final", "content": "杭州今天有雨。"}

        class SilentOnceSynthesizer(FakeSynthesizer):
            def __init__(self):
                super().__init__()
                self.close_count = 0

            def synthesize_chunks(self, text_chunks, *, language, stop_event, **kwargs):
                del stop_event, kwargs
                chunks = list(text_chunks)
                self.calls.append({"language": language, "chunks": chunks})
                if len(self.calls) > 1:
                    yield from (chunk.encode() for chunk in chunks)

            def close(self):
                self.close_count += 1

        synth = SilentOnceSynthesizer()
        player = FakePlayer()
        runtime = self.make_runtime(
            agent=ToolAgent(),
            recognizer=FakeRecognizer([VoiceUtterance("杭州天气", "zh")]),
            synthesizer=synth,
            player=player,
        )

        with self.assertLogs("VoiceRuntime", level="WARNING") as logs:
            asyncio.run(runtime.run_forever())

        self.assertEqual(synth.calls[1]["chunks"], ["杭州今天有雨。"])
        self.assertNotIn("One moment.", synth.calls[0]["chunks"])
        self.assertEqual(player.played, ["杭州今天有雨。".encode()])
        self.assertEqual(synth.close_count, 2)
        self.assertIn("returned no audio", " ".join(logs.output))

    def test_uses_fallback_language_when_stt_has_none(self):
        synth = FakeSynthesizer()
        runtime = self.make_runtime(
            recognizer=FakeRecognizer([VoiceUtterance("hello")]),
            synthesizer=synth,
        )
        asyncio.run(runtime.run_forever())
        self.assertEqual(synth.calls[0]["language"], "en")

    def test_agent_failure_releases_microphone_and_continues(self):
        agent = FailingFirstAgent()
        synth = FakeSynthesizer()
        runtime = self.make_runtime(
            agent=agent,
            recognizer=FakeRecognizer([VoiceUtterance("one"), VoiceUtterance("two")]),
            synthesizer=synth,
        )

        def _no_aggregate(utterances, *, stop_event, grace_scale=1.0, on_worker=None):
            del stop_event, grace_scale
            yield from utterances

        with patch(
            "xagent.interfaces.voice.runtime.iter_aggregated_utterances",
            side_effect=_no_aggregate,
        ):
            asyncio.run(runtime.run_forever())

        self.assertEqual(agent.calls, 2)
        self.assertEqual(synth.calls[-1]["chunks"], ["recovered"])
        self.assertFalse(runtime.pause_event.is_set())

    def test_tts_failure_releases_microphone_and_continues(self):
        synth = FailingOnceSynthesizer()
        runtime = self.make_runtime(
            recognizer=FakeRecognizer([VoiceUtterance("one"), VoiceUtterance("two")]),
            synthesizer=synth,
        )

        def _no_aggregate(utterances, *, stop_event, grace_scale=1.0, on_worker=None):
            del stop_event, grace_scale
            yield from utterances

        with patch(
            "xagent.interfaces.voice.runtime.iter_aggregated_utterances",
            side_effect=_no_aggregate,
        ):
            asyncio.run(runtime.run_forever())

        self.assertGreaterEqual(len(synth.calls), 2)
        self.assertFalse(runtime.pause_event.is_set())

    def test_scheduled_message_uses_shared_speak_path(self):
        async def run_task():
            with tempfile.TemporaryDirectory() as tmpdir:
                enqueue_scheduled_task(
                    task_type="message",
                    content="drink water",
                    run_at=datetime.now() - timedelta(seconds=1),
                    tasks_dir=tmpdir,
                    channel="voice",
                    user_id="alice",
                    target={"user_id": "alice"},
                )
                runtime = self.make_runtime(tasks_dir=tmpdir, allow_proactive_output=True)
                runtime._speak = AsyncMock(wraps=runtime._speak)
                from xagent.core.runtime import AsyncTaskScheduler
                scheduler = AsyncTaskScheduler(tmpdir,
                    can_handle=runtime._can_handle_scheduled_task,
                    execute=runtime.execute_scheduled_task, deliver=runtime.deliver_scheduled_task)
                await scheduler.tick()
                self.assertEqual(runtime._speak.await_count, 1)
                self.assertEqual(list_active_task_records(tmpdir), [])

        asyncio.run(run_task())

    def test_subconscious_delivery_uses_shared_speak_path(self):
        async def run_delivery():
            agent = FakeAgent()
            agent.message_handler = SimpleNamespace(store_model_reply=AsyncMock())
            runtime = self.make_runtime(agent=agent, allow_proactive_output=True)
            runtime._speak = AsyncMock(wraps=runtime._speak)
            delivery = SubconsciousDelivery(
                content="background thought",
                recipient=ContactEntry(
                    channel="voice",
                    user_id="alice",
                    target={"user_id": "alice"},
                    last_seen="2026-08-09 10:00:00",
                ),
                created_at=datetime(2026, 8, 9, 10, 0, 0),
            )
            await runtime.deliver_subconscious_message(delivery)
            runtime._speak.assert_awaited_once()

        asyncio.run(run_delivery())

    def test_unconfirmed_or_partial_proactive_output_is_not_recorded(self):
        from xagent.core.runtime.task_receipts import DeliveryUncertainError
        async def run():
            for mode in ('empty', 'interrupted', 'partial_failure'):
                with self.subTest(mode=mode):
                    runtime = self.make_runtime(allow_proactive_output=True)
                    async def speak(*args, metrics, **kwargs):
                        if mode != 'empty':
                            metrics.playback_audio_bytes = 100
                        metrics.interrupted = mode == 'interrupted'
                        if mode == 'partial_failure':
                            raise ConnectionError('playback lost')
                    runtime._speak = speak
                    with self.assertRaises(DeliveryUncertainError):
                        await runtime._deliver_proactive_speech('hello', label='test')
                    self.assertEqual(runtime._proactive_limiter._timestamps, [])
        asyncio.run(run())

    def test_unconfirmed_subconscious_output_does_not_persist_history(self):
        from xagent.core.runtime.task_receipts import DeliveryUncertainError
        async def run():
            runtime = self.make_runtime(allow_proactive_output=True)
            runtime._speak = AsyncMock()
            delivery = SubconsciousDelivery('hello', ContactEntry('voice', 'alice', {}, ''), datetime.now())
            with patch('xagent.interfaces.voice.runtime.persist_subconscious_delivery', new_callable=AsyncMock) as persist:
                with self.assertRaises(DeliveryUncertainError):
                    await runtime.deliver_subconscious_message(delivery)
                persist.assert_not_called()
        asyncio.run(run())

    def test_proactive_preflight_checks_floor_after_waiting_for_playback_lock(self):
        from xagent.interfaces.voice.floor import FloorState
        async def run():
            runtime = self.make_runtime(allow_proactive_output=True)
            await runtime._playback_lock.acquire()
            task = asyncio.create_task(runtime._deliver_proactive_speech('hello', label='test'))
            await asyncio.sleep(0)
            runtime._floor.state = FloorState.USER_SPEAKING
            runtime._playback_lock.release()
            with self.assertRaisesRegex(ValueError, 'conversation active'):
                await task
            self.assertEqual(runtime.synthesizer.calls, [])
            self.assertEqual(runtime._proactive_limiter._timestamps, [])
        asyncio.run(run())

    def test_proactive_limit_is_recorded_only_after_confirmed_playback(self):
        async def run():
            runtime = self.make_runtime(allow_proactive_output=True)
            runtime._proactive_limiter.max_per_hour = 1
            receipt = await runtime._deliver_proactive_speech('hello', label='test')
            self.assertTrue(receipt['accepted'])
            self.assertGreater(receipt['audio_bytes'], 0)
            with self.assertRaisesRegex(ValueError, 'hourly limit reached'):
                await runtime._deliver_proactive_speech('again', label='test')
            self.assertEqual(len(runtime._proactive_limiter._timestamps), 1)
        asyncio.run(run())


# --- merged from test_voice_stage4.py ---

class AttentionTests(unittest.TestCase):
    def test_open_window_then_wake_term(self):
        gate = VoiceAttentionGate(
            config=VoiceAttentionConfig(open_window_seconds=30.0, wake_terms=["xBot"]),
            wake_terms=["xBot"],
        )
        with patch("xagent.interfaces.voice.attention.time.monotonic", return_value=100.0):
            gate._window_open_until = 130.0
            self.assertEqual(gate.attention_tier("hello"), 1)
        with patch("xagent.interfaces.voice.attention.time.monotonic", return_value=200.0):
            gate._window_open_until = 130.0
            self.assertEqual(gate.attention_tier("hey xBot"), 2)
            self.assertEqual(gate.attention_tier("tv noise"), 3)


class SpeakerBindingTests(unittest.TestCase):
    def test_persist_and_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bindings.json"
            store = SpeakerBindingStore(path)
            first = store.resolve(speaker_label="2", fallback_user_id="local_voice", confidence=0.8)
            self.assertEqual(first.user_id, "local_voice#2")
            self.assertFalse(first.bound)
            store.bind("2", "alice")
            second = store.resolve(speaker_label="2", fallback_user_id="local_voice")
            self.assertEqual(second.user_id, "alice")
            self.assertTrue(second.bound)


class PresenceTests(unittest.TestCase):
    def test_rms_pcm16_boundaries(self):
        cases = [
            (b"", 0.0),
            (b"\xff", 0.0),
            (b"\x00\x00" * 100, 0.0),
            (b"\x00\x01", 256.0),
            (struct.pack("<hh", -450, 450), 450.0),
            (struct.pack("<hh", -32768, 32767), 32767.0),
            (struct.pack("<h", -32768), 32768.0),
            (struct.pack("<hh", 1, 2), 1.0),
            (struct.pack("<h", 450) + b"\xff", 450.0),
        ]
        for chunk, expected in cases:
            with self.subTest(chunk=chunk):
                self.assertEqual(pcm16_rms(chunk), expected)

    def test_rms_wake_threshold(self):
        lifecycle = SttLifecycleController(VoicePresenceConfig(wake_energy_rms=450.0))
        lifecycle.enter_sleep()
        lifecycle.observe_audio(struct.pack("<h", 449))
        self.assertTrue(lifecycle.is_sleeping())
        lifecycle.observe_audio(struct.pack("<h", -450))
        self.assertFalse(lifecycle.is_sleeping())

    def test_rms_and_idle_close(self):
        chunk = (b"\x00\x10" * 100)
        self.assertGreater(pcm16_rms(chunk), 0.0)
        cfg = VoicePresenceConfig(close_stt_after_idle_seconds=5.0, wake_energy_rms=10.0)
        lifecycle = SttLifecycleController(cfg)
        lifecycle.observe_audio(chunk)
        with patch("xagent.interfaces.voice.presence.time.monotonic", return_value=100.0):
            lifecycle._last_activity = 90.0
            self.assertTrue(lifecycle.should_close_session())
        lifecycle.note_endpoint()
        self.assertTrue(lifecycle.heard_recently())


class ProactivePolicyTests(unittest.TestCase):
    def test_rate_limiter(self):
        limiter = ProactiveSpeechLimiter(max_per_hour=2)
        self.assertTrue(limiter.allow())
        limiter.record()
        self.assertTrue(limiter.allow())
        limiter.record()
        self.assertFalse(limiter.allow())


class ProactiveGateTests(unittest.TestCase):
    def _runtime(self, lifecycle):
        return VoiceRuntime(
            agent=FakeAgent(),
            config=voice_config(),
            microphone=FakeMicrophone(),
            recognizer=FakeRecognizer([]),
            synthesizer=FakeSynthesizer(),
            player=FakePlayer(),
            options=VoiceRuntimeOptions(user_id="alice", allow_proactive_output=True),
            output=lambda *args, **kwargs: None,
            stt_lifecycle=lifecycle,
        )

    def test_silent_room_blocks_proactive_speech(self):
        lifecycle = SttLifecycleController(VoicePresenceConfig(recent_speech_hours=6.0))
        runtime = self._runtime(lifecycle)
        with patch("xagent.interfaces.voice.presence.time.monotonic", return_value=100_000.0):
            self.assertFalse(runtime._proactive_speech_allowed())

    def test_recent_speech_allows_proactive_speech(self):
        lifecycle = SttLifecycleController(VoicePresenceConfig(recent_speech_hours=6.0))
        runtime = self._runtime(lifecycle)
        lifecycle.note_endpoint()
        self.assertTrue(runtime._proactive_speech_allowed())


class ObservingAgent(FakeAgent):
    async def observe(self, **kwargs):
        self.observed = kwargs
        return SimpleNamespace()


class VoiceAttentionRuntimeTests(unittest.TestCase):
    def test_sleep_term_closes_window_and_wake_reopens_it(self):
        config = voice_config()
        config.wake_terms = ["xBot"]
        config.sleep_terms = ["休息吧"]
        runtime = VoiceRuntime(
            agent=FakeAgent(), config=config, microphone=FakeMicrophone(),
            recognizer=FakeRecognizer([]), synthesizer=FakeSynthesizer(), player=FakePlayer(),
            options=VoiceRuntimeOptions(user_id="alice"), output=lambda *args, **kwargs: None,
        )
        runtime._reply_to_utterance = AsyncMock()
        async def exercise():
            await runtime._handle_utterance(VoiceUtterance("xBot 休息吧"))
            self.assertEqual(runtime._attention.attention_tier("ordinary speech"), 3)
            runtime._reply_to_utterance.assert_not_awaited()
            await runtime._handle_utterance(VoiceUtterance("hey xBot"))
            self.assertEqual(runtime._attention.attention_tier("ordinary speech"), 1)
            runtime._reply_to_utterance.assert_awaited_once()
        asyncio.run(exercise())

    def test_empty_wake_terms_dispatch_outside_window(self):
        agent = ObservingAgent()
        runtime = VoiceRuntime(
            agent=agent, config=voice_config(), microphone=FakeMicrophone(),
            recognizer=FakeRecognizer([VoiceUtterance("background chatter")]),
            synthesizer=FakeSynthesizer(), player=FakePlayer(),
            options=VoiceRuntimeOptions(user_id="alice"), output=lambda *args, **kwargs: None,
            attention_gate=VoiceAttentionGate(config=VoiceAttentionConfig(open_window_seconds=0)),
        )
        with patch("xagent.interfaces.voice.runtime._PLAYBACK_MICROPHONE_COOLDOWN_SECONDS", 0.0):
            asyncio.run(runtime.run_forever())
        self.assertEqual(agent.kwargs["user_message"], "background chatter")
        self.assertFalse(hasattr(agent, "observed"))

    def test_room_participation_decider_receives_supported_arguments(self):
        class DecidingAgent(ObservingAgent):
            async def decide_participation(self, context, source, event_type):
                self.decision_context = context
                return ParticipationDecision(should_reply=True)

        agent = DecidingAgent()
        runtime = VoiceRuntime(
            agent=agent, config=voice_config(), microphone=FakeMicrophone(),
            recognizer=FakeRecognizer([VoiceUtterance("hello there")]),
            synthesizer=FakeSynthesizer(), player=FakePlayer(),
            options=VoiceRuntimeOptions(user_id="alice"), output=lambda *args, **kwargs: None,
            attention_gate=VoiceAttentionGate(config=VoiceAttentionConfig(open_window_seconds=0, wake_terms=["xBot"])),
        )
        with patch("xagent.interfaces.voice.runtime._PLAYBACK_MICROPHONE_COOLDOWN_SECONDS", 0.0):
            asyncio.run(runtime.run_forever())
        self.assertIn("hello there", agent.decision_context)
        self.assertEqual(agent.kwargs["user_message"], "hello there")

    def test_tier_three_observes_without_chat(self):
        agent = ObservingAgent()
        config = voice_config()
        attention_gate = VoiceAttentionGate(
            config=VoiceAttentionConfig(
                open_window_seconds=0.0,
                wake_terms=["xBot"],
                use_decide_participation=False,
            )
        )
        runtime = VoiceRuntime(
            agent=agent,
            config=config,
            microphone=FakeMicrophone(),
            recognizer=FakeRecognizer([VoiceUtterance("background chatter")]),
            synthesizer=FakeSynthesizer(),
            player=FakePlayer(),
            options=VoiceRuntimeOptions(user_id="alice"),
            output=lambda *args, **kwargs: None,
            attention_gate=attention_gate,
        )
        asyncio.run(runtime.run_forever())
        self.assertFalse(hasattr(agent, "kwargs"))
        self.assertTrue(hasattr(agent, "observed"))

    def test_tier_one_dispatches(self):
        agent = FakeAgent()
        attention_gate = VoiceAttentionGate(
            config=VoiceAttentionConfig(open_window_seconds=60.0),
        )
        runtime = VoiceRuntime(
            agent=agent,
            config=voice_config(),
            microphone=FakeMicrophone(),
            recognizer=FakeRecognizer([VoiceUtterance("hello")]),
            synthesizer=FakeSynthesizer(),
            player=FakePlayer(),
            options=VoiceRuntimeOptions(user_id="alice"),
            output=lambda *args, **kwargs: None,
            attention_gate=attention_gate,
        )
        with patch("xagent.interfaces.voice.runtime._PLAYBACK_MICROPHONE_COOLDOWN_SECONDS", 0.0):
            asyncio.run(runtime.run_forever())
        self.assertEqual(agent.kwargs["room_name"], runtime.config.room_name)
        self.assertEqual(agent.kwargs["user_message"], "hello")


# --- merged from test_voice_stage5.py ---

class PreemptiveTests(unittest.TestCase):
    def test_transcript_match_is_exact(self):
        self.assertTrue(transcripts_compatible("hello there", "hello there"))
        self.assertFalse(transcripts_compatible("hello", "hello there"))

    def test_adopt_replays_buffered_events(self):
        async def run_case():
            async def chat_events(**kwargs):
                del kwargs
                yield {"type": "message_delta", "message_id": "1", "delta": "hi"}
                yield {"type": "message_done", "message_id": "1", "content": "hi"}

            controller = PreemptiveGenerationController(
                PreemptiveGenerationConfig(enabled=True, min_chars=3)
            )
            controller.configure(chat_events, stream=True)
            await controller.note_partial("ready")
            await asyncio.sleep(0.05)
            stream = await controller.adopt_events("ready")
            self.assertIsNotNone(stream)
            assert stream is not None
            events = [event async for event in stream]
            self.assertEqual(events[0]["type"], "message_delta")

        asyncio.run(run_case())




class PreemptiveRuntimeTests(unittest.TestCase):
    def test_default_partials_do_not_start_turns_and_final_speech_keeps_its_user(self):
        async def run_case():
            with tempfile.TemporaryDirectory() as root:
                agent = Agent(client=object(), workspace=root)
                model = CapturingModelClient([(ReplyType.SIMPLE_REPLY, "Hello Alice.")])
                agent.model_client = model
                runtime = VoiceRuntime(
                    agent=agent, config=voice_config(), microphone=FakeMicrophone(),
                    recognizer=FakeRecognizer([]), synthesizer=FakeSynthesizer(), player=FakePlayer(),
                    options=VoiceRuntimeOptions(user_id="alice"), output=lambda *a, **kw: None,
                )
                try:
                    for partial in ("please do this", "please do this later", "please do this later today"):
                        await runtime._preemptive.note_partial(partial)
                    self.assertEqual(model.calls, [])
                    self.assertEqual(await agent.message_storage.get_latest_message_cursor(), 0)
                    with patch("xagent.interfaces.voice.runtime._PLAYBACK_MICROPHONE_COOLDOWN_SECONDS", 0):
                        await runtime._reply_to_utterance(
                            VoiceUtterance("please do this later today"), endpoint_at=0, user_id="alice",
                        )
                    users = [message for message in await agent.message_storage.get_messages(10)
                             if message.role == RoleType.USER]
                    self.assertEqual([(message.sender_id, message.content) for message in users],
                                     [("alice", "please do this later today")])
                    self.assertEqual(len(model.calls), 1)
                finally:
                    await agent.working_context_compactor.cancel_refresh()
                    task = agent.memory_handler._maintenance_task
                    if task is not None:
                        await asyncio.gather(task, return_exceptions=True)

        asyncio.run(run_case())

    def test_adopted_partial_skips_second_chat(self):
        class CountingAgent(FakeAgent):
            def __init__(self):
                self.chat_calls = 0

            async def chat_events(self, **kwargs):
                self.chat_calls += 1
                async for event in super().chat_events(**kwargs):
                    yield event

        async def run_case():
            from xagent.interfaces.voice.preemptive import (
                PreemptiveGenerationConfig,
                PreemptiveGenerationController,
            )

            agent = CountingAgent()
            config = voice_config()
            runtime = VoiceRuntime(
                agent=agent,
                config=config,
                microphone=FakeMicrophone(),
                recognizer=FakeRecognizer([VoiceUtterance("hello")]),
                synthesizer=FakeSynthesizer(),
                player=FakePlayer(),
                options=VoiceRuntimeOptions(user_id="alice"),
                output=lambda *args, **kwargs: None,
            )
            abort_turn = getattr(agent, "abort", None)
            runtime._preemptive = PreemptiveGenerationController(
                PreemptiveGenerationConfig(enabled=True, min_chars=3),
                on_abort=abort_turn if callable(abort_turn) else None,
            )
            from xagent.interfaces.voice.speech_text import VOICE_CHANNEL_INSTRUCTIONS

            runtime._preemptive.configure(
                agent.chat_events,
                stream=True,
                channel="voice",
                inbox_kind="user_turn",
                channel_instructions=VOICE_CHANNEL_INSTRUCTIONS,
                room_name=config.room_name,
                max_agent_loops=config.performance.max_agent_loops,
            )
            await runtime._preemptive.note_partial("hello")
            await asyncio.sleep(0.05)
            with patch("xagent.interfaces.voice.runtime._PLAYBACK_MICROPHONE_COOLDOWN_SECONDS", 0.0):
                await runtime._reply_to_utterance(
                    VoiceUtterance("hello"),
                    endpoint_at=0.0,
                )
            self.assertEqual(agent.chat_calls, 1)

        asyncio.run(run_case())
