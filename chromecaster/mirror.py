"""Desktop mirroring (video + system audio) over Cast Streaming.

Flow: ScreenCast portal (PipeWire) + PulseAudio sink monitor -> one GStreamer
pipeline (H.264 video, selected audio codec on a shared running-time clock) -> Cast RTP
packetization + AES-128-CTR -> UDP; RTCP feedback (ACK/NACK/PLI) is handled by
the transport and dispatched per stream. Audio and video share the same clock
and wall-time Sender Reports, which keeps them in sync on the receiver.
"""

from __future__ import annotations

import logging
import signal
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

from .cast_channel import NS_RECEIVER, CastChannel
from .discovery import Device
from .mirroring import (
    ADAPTIVE_PLAYOUT_DELAY,
    MIRRORING_APP_ID,
    MirrorSession,
    MirroringError,
    StreamOffer,
    build_offers,
    describe_session,
    find_app,
    negotiate,
    stop_mirroring,
)
from .pipeline import (
    MirrorPipeline,
    MirrorPipelineConfig,
    PipelineError,
    default_monitor_source,
)
from .portal import PortalError, ScreenCastSession, open_screencast
from .streaming import CastMediaTransport, CastStreamSender, SenderStats

log = logging.getLogger(__name__)


class MirrorRunError(RuntimeError):
    """A mirroring session could not be run (bad options, rejected streams, ...)."""


@dataclass
class MirrorOptions:
    """User-facing options for one mirroring session."""

    fps: int = 30
    width: int = 0
    height: int | None = None
    bitrate_kbps: int = 12000
    delay_ms: int = 150
    encoder: str = "auto"
    source: str = "monitor"
    include_audio: bool = True
    audio_codec: str = "opus"
    audio_bitrate_kbps: int = 128
    audio_monitor: str | None = None
    test_pattern: bool = False
    show_stats: bool = False
    stats_interval: float = 5.0
    duration: float | None = None
    timeout: float = 20.0
    verbose: bool = False

    def validate(self) -> None:
        if self.fps <= 0:
            raise MirrorRunError("--fps must be positive")
        if self.width < 0:
            raise MirrorRunError("--width cannot be negative (0 means automatic)")
        if self.height is not None and self.height <= 0:
            raise MirrorRunError("--height must be positive")
        if self.bitrate_kbps <= 0:
            raise MirrorRunError("--bitrate must be positive")
        if self.audio_bitrate_kbps <= 0:
            raise MirrorRunError("--audio-bitrate must be positive")
        if self.audio_codec not in {"opus", "aac"}:
            raise MirrorRunError("--audio-codec must be 'opus' or 'aac'")
        if self.delay_ms < 20:
            raise MirrorRunError("--delay must be at least 20 ms")
        if not 0 <= self.delay_ms <= 5000:
            raise MirrorRunError("--delay must be at most 5000 ms")
        if self.stats_interval <= 0:
            raise MirrorRunError("--stats-interval must be positive")
        if self.duration is not None and self.duration <= 0:
            raise MirrorRunError("--duration must be positive")
        if self.timeout <= 0:
            raise MirrorRunError("--timeout must be positive")


def _even_round(value: float) -> int:
    # Round half up (not banker's rounding) so an odd requested width grows
    # rather than shrinks by a pixel.
    return max(2, int(value / 2.0 + 0.5) * 2)


def _even_floor(value: float) -> int:
    return max(2, int(value) // 2 * 2)


def choose_output_size(
    source_size: tuple[int, int] | None,
    *,
    width: int = 0,
    height: int | None = None,
) -> tuple[int, int]:
    """Pick the encoded frame size.

    With ``width=0`` and a ``height`` the height is fixed and the width follows
    the source aspect ratio (so no borders for a monitor of matching proportions).
    With only ``width`` given, height follows the source aspect ratio. With
    neither given the height defaults to 1080. If both are given they are used
    as-is (videoscale adds borders if needed).
    """
    if width < 0:
        raise ValueError("width cannot be negative")
    if height is not None and height <= 0:
        raise ValueError("height must be positive")
    source_w, source_h = (source_size or (16, 9))
    if source_w <= 0 or source_h <= 0:
        source_w, source_h = 16, 9
    if width == 0 and height is None:
        height = 1080
    aspect = source_w / source_h

    if width > 0 and height is not None:
        return _even_round(width), _even_round(height)
    if width > 0:
        return _even_round(width), _even_round(width / aspect)
    assert height is not None
    target_h = _even_round(height)
    return _even_round(target_h * aspect), target_h


def apply_receiver_limits(
    width: int,
    height: int,
    bitrate_kbps: int,
    constraints: dict[str, Any] | None,
) -> tuple[int, int, int]:
    """Clamp bitrate and frame size to what the receiver reported in its ANSWER."""
    video = (constraints or {}).get("video")
    if not isinstance(video, dict):
        return width, height, bitrate_kbps

    max_bitrate = video.get("maxBitRate")
    if isinstance(max_bitrate, (int, float)) and max_bitrate > 0:
        bitrate_kbps = max(1, min(bitrate_kbps, int(max_bitrate) // 1000 or 1))

    dims = video.get("maxDimensions")
    if isinstance(dims, dict):
        max_w = dims.get("width")
        max_h = dims.get("height")
        limit_w = int(max_w) if isinstance(max_w, (int, float)) and max_w > 0 else 0
        limit_h = int(max_h) if isinstance(max_h, (int, float)) and max_h > 0 else 0
        scale = 1.0
        if limit_w and width > limit_w:
            scale = min(scale, limit_w / width)
        if limit_h and height > limit_h:
            scale = min(scale, limit_h / height)
        if scale < 1.0:
            new_w = _even_floor(width * scale)
            new_h = _even_floor(height * scale)
            if limit_w and new_w > limit_w:
                new_w = _even_floor(limit_w)
            if limit_h and new_h > limit_h:
                new_h = _even_floor(limit_h)
            width, height = new_w, new_h
    return width, height, bitrate_kbps


def apply_audio_limits(bitrate_kbps: int, constraints: dict[str, Any] | None) -> int:
    """Clamp the audio bitrate to the receiver's ANSWER constraints, if any."""
    audio = (constraints or {}).get("audio")
    if not isinstance(audio, dict):
        return bitrate_kbps
    max_bitrate = audio.get("maxBitRate")
    if isinstance(max_bitrate, (int, float)) and max_bitrate > 0:
        bitrate_kbps = max(1, min(bitrate_kbps, int(max_bitrate) // 1000 or 1))
    return bitrate_kbps


def format_stats_line(
    stats: SenderStats, *, prefix: str = "[stats]", show_keyframes: bool = True
) -> str:
    keyframes = f"keyframes={stats.keyframes_sent} " if show_keyframes else ""
    return (
        f"{prefix} frames={stats.frames_sent} {keyframes}"
        f"dropped={stats.frames_dropped} packets={stats.packets_sent} "
        f"retransmitted={stats.packets_retransmitted} nacks={stats.nack_entries} "
        f"plis={stats.pli_requests} feedback={stats.feedback_messages}"
    )


def _format_summary(
    stats: SenderStats,
    *,
    elapsed: float,
    checkpoint: int,
    kind: str = "video",
) -> str:
    fps = stats.frames_sent / elapsed if elapsed > 0 else 0.0
    kbps = stats.bytes_sent * 8 / elapsed / 1000 if elapsed > 0 else 0.0
    megabytes = stats.bytes_sent / (1024 * 1024)
    rate_unit = "fps" if kind == "video" else "frames/s"
    keyframes = f"keyframes={stats.keyframes_sent}, " if kind == "video" else ""
    return (
        f"Summary [{kind}]: {elapsed:.1f} s, {stats.frames_sent} frames ({fps:.1f} {rate_unit}), "
        f"{megabytes:.2f} MB payload ({kbps:.0f} kbps), {keyframes}"
        f"dropped={stats.frames_dropped}, retransmitted={stats.packets_retransmitted}, "
        f"NACKs={stats.nack_entries}, PLIs={stats.pli_requests}, "
        f"feedback={stats.feedback_messages}, receiver checkpoint={checkpoint}"
    )


def _install_signal_handlers(callback: Any) -> list[int]:
    """Call ``callback`` on SIGINT/SIGTERM from inside the GLib main loop.

    Returns the GLib source ids so the caller can remove them during cleanup.
    """
    try:
        add_signal = GLib.unix_signal_add
    except AttributeError:
        try:
            gi.require_version("GLibUnix", "2.0")
            from gi.repository import GLibUnix

            add_signal = GLibUnix.signal_add
        except (ValueError, ImportError):
            log.debug("No GLib Unix signal support; relying on Python signal handling")
            return []
    sources: list[int] = []
    for signum in (signal.SIGINT, signal.SIGTERM):
        source_id = add_signal(GLib.PRIORITY_DEFAULT, signum, callback)
        if source_id:
            sources.append(source_id)
    return sources


def run_mirror(device: Device, options: MirrorOptions) -> int:
    """Run one mirroring session (video + audio); returns a process exit code."""
    portal_session: ScreenCastSession | None = None
    channel: CastChannel | None = None
    session: MirrorSession | None = None
    pipeline: MirrorPipeline | None = None
    transport: CastMediaTransport | None = None
    senders: list[tuple[str, CastStreamSender]] = []
    keepalive_thread: threading.Thread | None = None
    stop_event = threading.Event()
    closed_on_tv = threading.Event()
    loop = GLib.MainLoop()
    timed_out_source: list[int | None] = [None]
    sr_source: list[int | None] = [None]
    stats_source: list[int | None] = [None]
    signal_sources: list[int] = []
    bus: Any = None
    bus_watch_id: int | None = None
    exit_code = 0
    started_at: float | None = None
    stopped_at: float | None = None
    summary_lines: list[str] = []

    def request_shutdown(*_args: Any) -> bool:
        if not stop_event.is_set():
            stop_event.set()
            try:
                GLib.idle_add(loop.quit)
            except Exception:  # noqa: BLE001
                pass
        # Keep swallowing SIGINT/SIGTERM while cleanup runs so a second Ctrl+C
        # cannot interrupt the STOP/portal teardown.
        return True

    try:
        options.validate()
        print(f"Target: {device.name} ({device.host}:{device.port})", flush=True)

        audio_enabled = options.include_audio
        audio_source: str | None = None
        if audio_enabled and not options.test_pattern:
            audio_source = options.audio_monitor or default_monitor_source()
            if not audio_source:
                print(
                    "warning: no default audio output monitor found (is pactl available?); "
                    "continuing without audio (use --no-audio to silence this warning)",
                    file=sys.stderr,
                    flush=True,
                )
                audio_enabled = False
            else:
                print(f"Audio capture: {audio_source}", flush=True)

        source_size: tuple[int, int] | None
        if options.test_pattern:
            source_size = (1920, 1080)
        else:
            print(
                "Opening screen capture (if prompted, choose a screen and click Share)...",
                flush=True,
            )
            portal_session = open_screencast(source=options.source, remember=True, timeout=300.0)
            stream = portal_session.primary_stream
            source_size = stream.size
            size_text = f"{stream.size[0]}x{stream.size[1]}" if stream.size else "unknown size"
            print(
                f"Screen capture: PipeWire node {stream.node_id} ({size_text})",
                flush=True,
            )

        width, height = choose_output_size(source_size, width=options.width, height=options.height)
        offers = build_offers(
            fps=options.fps,
            width=width,
            height=height,
            bitrate_kbps=options.bitrate_kbps,
            audio_bitrate=options.audio_bitrate_kbps * 1000,
            delay_ms=options.delay_ms,
            codecs=("h264",),
            include_audio=audio_enabled,
            audio_codec=options.audio_codec,
        )

        channel = CastChannel(device.host, device.port)
        channel.connect()
        session = negotiate(channel, offers, timeout=options.timeout)
        chosen = session.chosen(offers)
        video_offer: StreamOffer | None = next(
            (offer for offer in chosen if offer.kind == "video" and offer.codec == "h264"),
            None,
        )
        if video_offer is None:
            raise MirrorRunError(
                "the TV did not accept the offered H.264 video stream "
                f"(sendIndexes={session.send_indexes})"
            )
        audio_offer: StreamOffer | None = None
        if audio_enabled:
            audio_offer = next(
                (
                    offer
                    for offer in chosen
                    if offer.kind == "audio" and offer.codec == options.audio_codec
                ),
                None,
            )
            if audio_offer is None:
                print(
                    f"note: the TV did not accept the {options.audio_codec.upper()} "
                    "audio stream; continuing video-only.",
                    flush=True,
                )
        bitrate_kbps = options.bitrate_kbps
        width, height, bitrate_kbps = apply_receiver_limits(
            width, height, bitrate_kbps, session.constraints
        )
        audio_bitrate_kbps = (
            apply_audio_limits(options.audio_bitrate_kbps, session.constraints)
            if audio_offer is not None
            else options.audio_bitrate_kbps
        )

        config = MirrorPipelineConfig(
            width=width,
            height=height,
            fps=options.fps,
            bitrate_kbps=bitrate_kbps,
            encoder=options.encoder,
            test_pattern=options.test_pattern,
            portal_fd=portal_session.fd if portal_session is not None else None,
            portal_node=portal_session.primary_stream.node_id if portal_session is not None else None,
            audio=audio_offer is not None,
            audio_source=audio_source,
            audio_bitrate_kbps=audio_bitrate_kbps,
            audio_codec=options.audio_codec,
        )
        pipeline = MirrorPipeline(
            config,
            on_frame=lambda _data, _pts, _key: None,
            on_audio_frame=(lambda _data, _pts: None) if audio_offer is not None else None,
        )
        video_sender = CastStreamSender(
            video_offer,
            clock=pipeline.clock,
            on_keyframe_needed=pipeline.request_keyframe,
            adaptive_playout_delay=session.supports_rtp_extension(
                video_offer.index, ADAPTIVE_PLAYOUT_DELAY
            ),
        )
        senders.append(("video", video_sender))
        audio_sender: CastStreamSender | None = None
        if audio_offer is not None:
            audio_sender = CastStreamSender(
                audio_offer,
                clock=pipeline.clock,
                adaptive_playout_delay=session.supports_rtp_extension(
                    audio_offer.index, ADAPTIVE_PLAYOUT_DELAY
                ),
            )
            senders.append(("audio", audio_sender))

        transport = CastMediaTransport(device.host, session.udp_port)
        for _kind, stream_sender in senders:
            transport.add_stream(stream_sender)

        def on_frame(data: bytes, pts_ns: int, keyframe: bool) -> None:
            video_sender.send_frame(data, pts_ns, keyframe)

        def on_audio_frame(data: bytes, pts_ns: int) -> None:
            if audio_sender is not None:
                audio_sender.send_frame(data, pts_ns, True)

        pipeline.on_frame = on_frame
        if audio_sender is not None:
            pipeline.on_audio_frame = on_audio_frame

        accepted = (
            f"TV accepted: H.264 {width}x{height} @ {options.fps} fps, "
            f"max {bitrate_kbps} kbps"
        )
        if audio_sender is not None:
            accepted += f" + {audio_offer.codec.upper()} {audio_bitrate_kbps} kbps stereo"
        accepted += (
            f", target delay {options.delay_ms} ms, UDP port {session.udp_port} "
            f"(encoder: {pipeline.encoder})"
        )
        print(accepted, flush=True)
        if log.isEnabledFor(logging.DEBUG):
            for line in describe_session(session, offers).splitlines():
                log.debug("%s", line)

        # -- GStreamer main loop and bus ------------------------------------
        bus = pipeline.bus
        bus.add_signal_watch()

        def on_bus_message(_bus: Any, message: Any) -> bool:
            nonlocal exit_code
            if message.type == Gst.MessageType.ERROR:
                error, debug = message.parse_error()
                text = error.message or str(error)
                lowered = text.lower()
                if "target not found" in lowered or "streaming stopped" in lowered:
                    print("Screen sharing was stopped.", flush=True)
                else:
                    print(f"error: GStreamer: {text}", file=sys.stderr, flush=True)
                    if debug:
                        log.debug("GStreamer error details: %s", debug)
                    exit_code = 1
                request_shutdown()
            elif message.type == Gst.MessageType.EOS:
                log.debug("GStreamer pipeline reached EOS")
                request_shutdown()
            elif message.type == Gst.MessageType.WARNING:
                warning, debug = message.parse_warning()
                log.debug("GStreamer warning: %s (%s)", warning.message, debug)
            return True

        bus_watch_id = bus.connect("message", on_bus_message)

        def on_sender_report_timer() -> bool:
            if stop_event.is_set() or transport is None:
                return False
            transport.send_reports()
            return True

        def on_stats_timer() -> bool:
            if options.show_stats:
                for kind, stream_sender in senders:
                    print(
                        format_stats_line(
                            stream_sender.snapshot(),
                            prefix=f"[stats {kind}]",
                            show_keyframes=(kind == "video"),
                        ),
                        flush=True,
                    )
            return True

        signal_sources = _install_signal_handlers(request_shutdown)

        transport.start()
        started_at = time.monotonic()
        if not stop_event.is_set():
            pipeline.start()
            transport.send_reports()
        sr_source[0] = GLib.timeout_add(100, on_sender_report_timer)
        stats_source[0] = GLib.timeout_add(int(options.stats_interval * 1000), on_stats_timer)
        if options.duration is not None:

            def on_duration() -> bool:
                timed_out_source[0] = None
                request_shutdown()
                return False

            timed_out_source[0] = GLib.timeout_add(int(options.duration * 1000), on_duration)

        def keepalive_loop() -> None:
            assert channel is not None
            while not stop_event.is_set():
                try:
                    message = channel.recv(0.25)
                except ConnectionError as exc:
                    if not stop_event.is_set():
                        print(f"\nLost connection to the TV: {exc}", file=sys.stderr, flush=True)
                        request_shutdown()
                    return
                if message is None:
                    continue
                if message.namespace == NS_RECEIVER and message.type == "RECEIVER_STATUS":
                    if find_app(message, MIRRORING_APP_ID) is None:
                        closed_on_tv.set()
                        if not stop_event.is_set():
                            print("\nMirroring was closed on the TV.", flush=True)
                            request_shutdown()
                        return
                elif options.verbose:
                    log.debug(
                        "TV -> %s [%s] %s", message.source_id, message.namespace, message.payload
                    )

        keepalive_thread = threading.Thread(
            target=keepalive_loop, name="cast-keepalive", daemon=True
        )
        keepalive_thread.start()

        print("Mirroring is live. Press Ctrl+C to stop.", flush=True)
        loop.run()
        stopped_at = time.monotonic()
    except (MirrorRunError, MirroringError, PortalError, PipelineError, ConnectionError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr, flush=True)
        exit_code = 1
    except KeyboardInterrupt:
        exit_code = 130
    finally:
        stop_event.set()
        if senders and stopped_at is None:
            stopped_at = time.monotonic()

        # Stop timers first; the main loop is no longer running.
        for holder in (stats_source, sr_source, timed_out_source):
            source_id = holder[0]
            holder[0] = None
            if source_id is not None:
                try:
                    GLib.source_remove(source_id)
                except Exception:  # noqa: BLE001
                    pass
        for source_id in signal_sources:
            try:
                GLib.source_remove(source_id)
            except Exception:  # noqa: BLE001
                pass
        signal_sources.clear()
        if bus is not None and bus_watch_id is not None:
            try:
                bus.disconnect(bus_watch_id)
                bus.remove_signal_watch()
            except Exception:  # noqa: BLE001
                pass

        if pipeline is not None:
            pipeline.stop()
        if keepalive_thread is not None and keepalive_thread is not threading.current_thread():
            keepalive_thread.join(timeout=2.0)
        if transport is not None:
            transport.close()
        if session is not None and channel is not None and not closed_on_tv.is_set():
            try:
                confirmed = stop_mirroring(channel, session.session_id, timeout=5.0)
                if not confirmed:
                    print("Sent STOP to the TV, but it did not confirm before the timeout.", flush=True)
            except (ConnectionError, OSError) as exc:
                log.debug("Could not stop mirroring app cleanly: %s", exc)
        if channel is not None:
            channel.close()
        if portal_session is not None:
            portal_session.close()

        if senders and transport is not None and started_at is not None:
            elapsed = max((stopped_at or time.monotonic()) - started_at, 0.0)
            for kind, stream_sender in senders:
                stats = stream_sender.snapshot()
                summary_lines.append(
                    _format_summary(
                        stats,
                        elapsed=elapsed,
                        checkpoint=stream_sender.checkpoint,
                        kind=kind,
                    )
                )
                if stats.frames_sent > 0 and stats.feedback_messages == 0:
                    print(
                        f"warning: no RTCP feedback from the TV for the {kind} stream; "
                        "the UDP path may be blocked",
                        file=sys.stderr,
                        flush=True,
                    )

    for line in summary_lines:
        print(line, flush=True)
    return exit_code
