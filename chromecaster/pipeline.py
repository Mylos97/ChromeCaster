"""GStreamer capture + encode pipeline for desktop mirroring.

Video comes from ``pipewiresrc`` fed by the xdg-desktop-portal ScreenCast session (the
real desktop mirror) or from ``videotestsrc`` (``--test``). Optional audio comes from the
PulseAudio/PipeWire monitor of the default output sink, or from ``audiotestsrc`` in test
mode, and is encoded as 20 ms Opus frames or AAC-LC ADTS frames.

Both branches live in a single GStreamer pipeline, so their buffer PTS values are on the
same running-time clock and share the same base time. That shared timeline is what keeps
audio and video in sync at the receiver: RTCP Sender Reports map each stream's RTP
timestamps to the same wall-clock time.

Encoded frames leave through one ``appsink`` per stream: video as Annex B access units
(with the buffer PTS on the pipeline's running-time clock), audio as one encoded access
unit per buffer.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo

log = logging.getLogger(__name__)

Gst.init(None)

AUDIO_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_FRAME_MS = 20

# Prefer x264 for its better compression efficiency; keep OpenH264 as the portable
# fallback. VA-API needs a different upload pipeline (vapostproc/vah264enc).
_AUTO_ENCODERS = ("x264enc", "openh264enc")
_ENCODER_ALIASES = {
    "auto": None,
    "openh264": "openh264enc",
    "openh264enc": "openh264enc",
    "x264": "x264enc",
    "x264enc": "x264enc",
}
_KEYFRAME_REQUEST_MIN_INTERVAL_S = 0.20


class PipelineError(RuntimeError):
    """The capture/encode pipeline could not be built or started."""


@dataclass(frozen=True)
class MirrorPipelineConfig:
    """Everything needed to build the video + optional audio pipeline."""

    width: int
    height: int
    fps: int = 30
    bitrate_kbps: int = 12000
    encoder: str = "auto"
    gop_seconds: float = 2.0
    test_pattern: bool = False
    portal_fd: int | None = None
    portal_node: int | None = None
    audio: bool = False
    audio_source: str | None = None
    audio_bitrate_kbps: int = 128
    audio_codec: str = "opus"

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("video width/height must be positive")
        if self.width % 2 or self.height % 2:
            raise ValueError("H.264 4:2:0 video width/height must be even")
        if self.fps <= 0:
            raise ValueError("fps must be positive")
        if self.bitrate_kbps <= 0:
            raise ValueError("bitrate must be positive")
        if not self.test_pattern and (self.portal_fd is None or self.portal_node is None):
            raise ValueError("portal_fd and portal_node are required unless test_pattern=True")
        if self.audio:
            if self.audio_bitrate_kbps <= 0:
                raise ValueError("audio bitrate must be positive")
            if self.audio_codec not in {"opus", "aac"}:
                raise ValueError(f"unsupported audio codec {self.audio_codec!r}")
            if not self.test_pattern and not self.audio_source:
                raise ValueError("audio_source is required for audio capture unless test_pattern=True")


def find_h264_encoder(preferred: str = "auto") -> str:
    """Resolve the CLI encoder choice to an installed GStreamer element."""
    if preferred not in _ENCODER_ALIASES:
        raise PipelineError(f"unknown encoder {preferred!r}")
    fixed = _ENCODER_ALIASES[preferred]
    candidates = (fixed,) if fixed else _AUTO_ENCODERS
    registry = Gst.Registry.get()
    for name in candidates:
        if registry.find_feature(name, Gst.ElementFactory.__gtype__) is not None:
            return name
    if fixed:
        raise PipelineError(
            f"GStreamer element {fixed!r} is not installed "
            "(try: sudo apt install gstreamer1.0-plugins-bad)"
        )
    raise PipelineError(
        "no H.264 encoder available (install gstreamer1.0-plugins-bad for openh264enc)"
    )


def find_aac_encoder() -> str:
    """Resolve the AAC-LC encoder, which must be able to output ADTS frames."""
    registry = Gst.Registry.get()
    if registry.find_feature("voaacenc", Gst.ElementFactory.__gtype__) is not None:
        return "voaacenc"
    raise PipelineError(
        "GStreamer element 'voaacenc' is required for AAC audio "
        "(install gstreamer1.0-plugins-bad)"
    )


def default_monitor_source(run: Callable[..., Any] | None = None) -> str | None:
    """Return the PulseAudio/PipeWire monitor source of the default output sink.

    Uses ``pactl get-default-sink`` and falls back to parsing ``pactl info`` for
    older PulseAudio versions. Returns ``None`` when it cannot be determined.
    """
    runner = run or subprocess.run

    def call(args: list[str]) -> str:
        result = runner(args, capture_output=True, text=True, timeout=5)
        if getattr(result, "returncode", 1) != 0:
            return ""
        return (getattr(result, "stdout", "") or "").strip()

    try:
        sink = call(["pactl", "get-default-sink"])
    except (OSError, subprocess.SubprocessError):
        sink = ""
    if sink:
        sink = sink.splitlines()[0].strip()
        # Reject unexpected output (e.g. a key: value line from a wrapper script).
        if sink and ":" not in sink:
            return sink if sink.endswith(".monitor") else sink + ".monitor"

    try:
        info = call(["pactl", "info"])
    except (OSError, subprocess.SubprocessError):
        return None
    for line in info.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip().lower() == "default sink":
            sink = value.strip()
            if sink:
                return sink if sink.endswith(".monitor") else sink + ".monitor"
    return None


def _gst_quote(value: str) -> str:
    """Quote a property value for a gst-launch style description."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _video_source(config: MirrorPipelineConfig) -> str:
    if config.test_pattern:
        return (
            "videotestsrc is-live=true do-timestamp=true pattern=ball ! "
            'clockoverlay time-format="%H:%M:%S" font-desc="Sans 64" valignment=top halignment=center ! '
            'timeoverlay font-desc="Sans 48" valignment=bottom halignment=center'
        )
    keepalive_ms = max(1000 // config.fps, 20)
    return (
        f"pipewiresrc fd={config.portal_fd} path={config.portal_node} "
        f"do-timestamp=true keepalive-time={keepalive_ms} always-copy=true"
    )


def _audio_source(config: MirrorPipelineConfig) -> str:
    if config.test_pattern:
        return "audiotestsrc is-live=true do-timestamp=true wave=sine freq=440 volume=0.8"
    return (
        f"pulsesrc device={_gst_quote(config.audio_source or '')} do-timestamp=true "
        "buffer-time=40000 latency-time=10000"
    )


def _encoder_segment(encoder: str, config: MirrorPipelineConfig) -> str:
    gop = max(int(round(config.fps * config.gop_seconds)), config.fps)
    threads = min(os.cpu_count() or 4, 4)
    bitrate = config.bitrate_kbps * 1000
    if encoder == "openh264enc":
        return (
            f"openh264enc bitrate={bitrate} max-bitrate={bitrate * 13 // 10} "
            f"rate-control=bitrate usage-type=screen complexity=medium gop-size={gop} "
            f"multi-thread={threads} enable-frame-skip=false"
        )
    if encoder == "x264enc":
        return (
            f"x264enc tune=zerolatency speed-preset=veryfast bitrate={config.bitrate_kbps} "
            f"key-int-max={gop} threads={threads} bframes=0 rc-lookahead=0 sync-lookahead=0 "
            "sliced-threads=true"
        )
    raise PipelineError(f"unsupported encoder {encoder!r}")


def _audio_segment(config: MirrorPipelineConfig) -> str:
    source = (
        f"{_audio_source(config)} ! "
        "queue leaky=downstream max-size-buffers=8 max-size-bytes=0 max-size-time=0 ! "
        "audioconvert ! audioresample ! "
        f"audio/x-raw,format=S16LE,rate={AUDIO_RATE},channels={AUDIO_CHANNELS} ! "
    )
    if config.audio_codec == "aac":
        encoder = (
            f"{find_aac_encoder()} bitrate={config.audio_bitrate_kbps * 1000} ! "
            "audio/mpeg,mpegversion=4,stream-format=adts,"
            f"rate={AUDIO_RATE},channels={AUDIO_CHANNELS} ! "
        )
    else:
        encoder = (
            f"opusenc bitrate={config.audio_bitrate_kbps * 1000} "
            f"frame-size={AUDIO_FRAME_MS} ! "
        )
    return (
        source
        + encoder
        + "appsink name=asink sync=false emit-signals=true max-buffers=50 drop=true"
    )


def build_pipeline_description(config: MirrorPipelineConfig, encoder: str) -> str:
    """Return the gst-launch style description for the mirror pipeline."""
    description = (
        f"{_video_source(config)} ! "
        "queue leaky=downstream max-size-buffers=1 max-size-bytes=0 max-size-time=0 ! "
        "videoscale add-borders=true ! videoconvert ! "
        f"video/x-raw,format=I420,width={config.width},height={config.height},pixel-aspect-ratio=1/1 ! "
        f"videorate ! video/x-raw,framerate={config.fps}/1 ! "
        f"{_encoder_segment(encoder, config)} ! "
        "video/x-h264,stream-format=byte-stream,alignment=au ! "
        "h264parse config-interval=-1 ! "
        "video/x-h264,stream-format=byte-stream,alignment=au ! "
        "appsink name=vsink sync=false emit-signals=true max-buffers=4 drop=true"
    )
    if config.audio:
        description += " " + _audio_segment(config)
    return description


def has_h264_idr(data: bytes) -> bool:
    """True if an Annex B access unit contains an IDR slice (NAL type 5)."""
    pos = 0
    size = len(data)
    while True:
        start = data.find(b"\x00\x00\x01", pos)
        if start < 0:
            return False
        header_pos = start + 3
        if header_pos < size and (data[header_pos] & 0x1F) == 5:
            return True
        pos = header_pos


def is_keyframe(data: bytes, delta_unit_flag: bool) -> bool:
    """Best-effort keyframe detection for an H.264 access unit."""
    if delta_unit_flag:
        return False
    if b"\x00\x00\x01" in data:
        return has_h264_idr(data)
    # Not Annex B (or no start code at all): trust GStreamer's buffer flag.
    return True


class MirrorPipeline:
    """Owns the GStreamer pipeline and delivers encoded frames via callbacks."""

    def __init__(
        self,
        config: MirrorPipelineConfig,
        on_frame: Callable[[bytes, int, bool], None],
        *,
        on_audio_frame: Callable[[bytes, int], None] | None = None,
    ) -> None:
        self.config = config
        self.on_frame = on_frame
        self.on_audio_frame = on_audio_frame
        self.encoder = find_h264_encoder(config.encoder)
        description = build_pipeline_description(config, self.encoder)
        log.debug("GStreamer pipeline: %s", description)
        try:
            self.pipeline: Any = Gst.parse_launch(description)
        except Exception as exc:  # GLib.Error
            raise PipelineError(f"could not build the GStreamer pipeline: {exc}") from exc
        self.sink = self.pipeline.get_by_name("vsink")
        if self.sink is None:
            raise PipelineError("GStreamer pipeline has no appsink named 'vsink'")
        self._last_keyframe_request = 0.0
        self._keyframe_lock = threading.Lock()
        self._started = False
        self._sink_pad = self.sink.get_static_pad("sink")
        self.sink.connect("new-sample", self._on_new_sample)
        self.audio_sink: Any = None
        if config.audio:
            self.audio_sink = self.pipeline.get_by_name("asink")
            if self.audio_sink is None:
                raise PipelineError("GStreamer pipeline has no appsink named 'asink'")
            self.audio_sink.connect("new-sample", self._on_new_audio_sample)

    # -- clock -------------------------------------------------------------

    def clock(self) -> tuple[int, float]:
        """Return ``(running_time_ns, unix_time_s)`` sampled together.

        Running time is the pipeline clock minus its base time; buffer PTS values
        of both the video and audio branches are on the same running-time timeline.
        """
        gst_clock = self.pipeline.get_clock()
        if gst_clock is None:
            return 0, time.time()
        base = self.pipeline.get_base_time()
        if base == Gst.CLOCK_TIME_NONE or base is None:
            base = 0
        running_ns = max(int(gst_clock.get_time()) - int(base), 0)
        return running_ns, time.time()

    # -- keyframe requests ---------------------------------------------------

    def request_keyframe(self) -> bool:
        """Ask the video encoder for a keyframe (rate-limited, thread-safe)."""
        now = time.monotonic()
        with self._keyframe_lock:
            if now - self._last_keyframe_request < _KEYFRAME_REQUEST_MIN_INTERVAL_S:
                return False
            self._last_keyframe_request = now
        peer = self._sink_pad.get_peer() if self._sink_pad is not None else None
        if peer is None:
            return False
        event = GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0)
        try:
            sent = bool(peer.send_event(event))
        except Exception:  # noqa: BLE001 - never let feedback kill the caller
            log.debug("Could not send force-key-unit event", exc_info=True)
            return False
        if not sent:
            log.debug("force-key-unit event was not accepted by the encoder")
        return sent

    # -- samples -----------------------------------------------------------

    @staticmethod
    def _pull_sample(sink: Any) -> tuple[bytes, int, bool] | None:
        """Pull one appsink sample as ``(data, pts_or_-1, delta_unit)``."""
        sample = sink.emit("pull-sample")
        if sample is None:
            return None
        buf = sample.get_buffer()
        if buf is None:
            return None
        delta_unit = bool(buf.has_flags(Gst.BufferFlags.DELTA_UNIT))
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return None
        try:
            data = bytes(info.data)
        finally:
            buf.unmap(info)
        pts = buf.pts
        if pts is None or pts == Gst.CLOCK_TIME_NONE:
            pts = -1
        return data, int(pts), delta_unit

    def _on_new_sample(self, sink: Any) -> Any:
        try:
            pulled = self._pull_sample(sink)
            if pulled is None:
                return Gst.FlowReturn.OK
            data, pts, delta_unit = pulled
            if pts < 0:
                pts = self.clock()[0]
            keyframe = is_keyframe(data, delta_unit)
            if data:
                self.on_frame(data, pts, keyframe)
        except Exception:  # noqa: BLE001 - log and keep the streaming thread alive
            log.exception("Failed to process an encoded video frame")
        return Gst.FlowReturn.OK

    def _on_new_audio_sample(self, sink: Any) -> Any:
        try:
            pulled = self._pull_sample(sink)
            if pulled is None:
                return Gst.FlowReturn.OK
            data, pts, _delta_unit = pulled
            if pts < 0:
                pts = self.clock()[0]
            if data and self.on_audio_frame is not None:
                self.on_audio_frame(data, pts)
        except Exception:  # noqa: BLE001 - log and keep the streaming thread alive
            log.exception("Failed to process an encoded audio frame")
        return Gst.FlowReturn.OK

    # -- lifecycle ---------------------------------------------------------

    @property
    def bus(self) -> Any:
        return self.pipeline.get_bus()

    @property
    def started(self) -> bool:
        return self._started

    def start(self) -> None:
        result = self.pipeline.set_state(Gst.State.PLAYING)
        if result == Gst.StateChangeReturn.FAILURE:
            self.pipeline.set_state(Gst.State.NULL)
            raise PipelineError("could not start the GStreamer pipeline")
        self._started = True

    def stop(self) -> None:
        if self.pipeline is not None:
            try:
                self.pipeline.set_state(Gst.State.NULL)
            except Exception:  # noqa: BLE001
                log.debug("Error while stopping GStreamer pipeline", exc_info=True)
        self._started = False
