"""Cast Streaming negotiation (the low-latency "mirroring" protocol).

Launch the receiver's built-in mirroring app, send a Cast Streaming OFFER describing the
streams we intend to send, and parse the receiver's ANSWER.

Protocol outline (see Google's OpenScreen ``cast/streaming`` reference):
  * Cast v2 control channel over TLS on port 8009.
  * ``LAUNCH`` app ``0F5096E8`` (the built-in mirroring receiver).
  * ``OFFER`` / ``ANSWER`` JSON on ``urn:x-cast:com.google.cast.webrtc``.
  * Media then flows over UDP (see :mod:`chromecaster.streaming` and
    :mod:`chromecaster.mirror`).
"""

from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

from .cast_channel import (
    NS_CONNECTION,
    NS_RECEIVER,
    NS_WEBRTC,
    RECEIVER_ID,
    CastChannel,
    CastMessage,
)

log = logging.getLogger(__name__)

MIRRORING_APP_ID = "0F5096E8"
# Chrome's Cast mirroring sender uses this legacy payload-type pair for every receiver.
PAYLOAD_TYPE_AUDIO = 127
PAYLOAD_TYPE_VIDEO = 96
CLOCK_RATE_VIDEO = 90000
CLOCK_RATE_AUDIO = 48000
ADAPTIVE_PLAYOUT_DELAY = "adaptive_playout_delay"


class MirroringError(RuntimeError):
    """The receiver could not start or accept a mirroring session."""


class MirrorRejected(MirroringError):
    """The receiver answered the OFFER with a failure."""

    def __init__(self, message: str, *, error: Any = None, response: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.error = error
        self.response = response or {}


@dataclass
class StreamOffer:
    """One stream described in a Cast Streaming OFFER."""

    index: int
    kind: str  # "audio" or "video"
    codec: str
    ssrc: int
    payload_type: int
    clock_rate: int
    target_delay_ms: int
    key: bytes
    iv_mask: bytes
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "index": self.index,
            "type": f"{self.kind}_source",
            "codecName": self.codec,
            "rtpProfile": "cast",
            "rtpPayloadType": self.payload_type,
            "ssrc": self.ssrc,
            "targetDelay": self.target_delay_ms,
            "aesKey": self.key.hex(),
            "aesIvMask": self.iv_mask.hex(),
            "timeBase": f"1/{self.clock_rate}",
            "receiverRtcpEventLog": False,
        }
        data.update(self.extra)
        return data


def build_offers(
    *,
    fps: int = 30,
    width: int = 1920,
    height: int = 1080,
    bitrate_kbps: int = 6000,
    audio_bitrate: int = 128_000,
    delay_ms: int = 150,
    codecs: tuple[str, ...] | list[str] = ("h264", "vp8"),
    include_audio: bool = True,
    audio_codec: str = "opus",
    rng: random.Random | None = None,
) -> list[StreamOffer]:
    """Build the supported-streams list for a mirroring OFFER.

    Audio is offered first (index 0) so that codec selection order is stable, then one
    video offer per codec; the receiver picks one of each via ``sendIndexes``.
    """
    if audio_codec not in {"opus", "aac"}:
        raise ValueError(f"unsupported audio codec {audio_codec!r}")

    rand = rng or random.SystemRandom()
    offers: list[StreamOffer] = []

    def key() -> bytes:
        return rand.randbytes(16)

    if include_audio:
        offers.append(
            StreamOffer(
                index=len(offers),
                kind="audio",
                codec=audio_codec,
                ssrc=rand.randint(1, 500_000),
                payload_type=PAYLOAD_TYPE_AUDIO,
                clock_rate=CLOCK_RATE_AUDIO,
                target_delay_ms=delay_ms,
                key=key(),
                iv_mask=key(),
                extra={
                    "sampleRate": CLOCK_RATE_AUDIO,
                    "channels": 2,
                    "bitRate": audio_bitrate,
                    "rtpExtensions": [ADAPTIVE_PLAYOUT_DELAY],
                },
            )
        )
    for codec in codecs:
        offers.append(
            StreamOffer(
                index=len(offers),
                kind="video",
                codec=codec,
                ssrc=rand.randint(500_001, 1_000_000),
                payload_type=PAYLOAD_TYPE_VIDEO,
                clock_rate=CLOCK_RATE_VIDEO,
                target_delay_ms=delay_ms,
                key=key(),
                iv_mask=key(),
                extra={
                    "channels": 1,
                    "maxFrameRate": f"{fps * 1000}/1000",
                    "maxBitRate": bitrate_kbps * 1000,
                    "resolutions": [{"width": width, "height": height}],
                    "rtpExtensions": [ADAPTIVE_PLAYOUT_DELAY],
                },
            )
        )
    return offers


@dataclass
class MirrorSession:
    """A negotiated Cast Streaming session, as accepted by the receiver."""

    transport_id: str
    session_id: str
    app: dict[str, Any]
    answer: dict[str, Any]
    response: dict[str, Any]

    @property
    def udp_port(self) -> int:
        return int(self.answer["udpPort"])

    @property
    def send_indexes(self) -> list[int]:
        return [int(i) for i in self.answer.get("sendIndexes", [])]

    @property
    def constraints(self) -> dict[str, Any]:
        value = self.answer.get("constraints")
        return value if isinstance(value, dict) else {}

    def rtp_extensions(self, stream_index: int) -> tuple[str, ...]:
        """Return extensions negotiated for a stream, aligned with ``sendIndexes``."""
        try:
            position = self.send_indexes.index(stream_index)
        except ValueError:
            return ()

        extensions = self.answer.get("rtpExtensions")
        if not isinstance(extensions, list) or position >= len(extensions):
            return ()
        stream_extensions = extensions[position]
        if not isinstance(stream_extensions, list):
            return ()
        return tuple(name for name in stream_extensions if isinstance(name, str))

    def supports_rtp_extension(self, stream_index: int, name: str) -> bool:
        return name in self.rtp_extensions(stream_index)

    def chosen(self, offers: list[StreamOffer]) -> list[StreamOffer]:
        """Offers the receiver accepted, in ``sendIndexes`` order."""
        return [offers[i] for i in self.send_indexes if 0 <= i < len(offers)]


def find_app(message: CastMessage, app_id: str) -> dict[str, Any] | None:
    """Return the running application entry with ``app_id`` from a RECEIVER_STATUS."""
    if message.namespace != NS_RECEIVER or message.type != "RECEIVER_STATUS":
        return None
    applications = (message.payload.get("status") or {}).get("applications") or []
    for app in applications:
        if isinstance(app, dict) and app.get("appId") == app_id:
            return app
    return None


def negotiate(channel: CastChannel, offers: list[StreamOffer], *, timeout: float = 20.0) -> MirrorSession:
    """Launch the mirroring receiver, send the OFFER and return the accepted session.

    On any failure after launch, a best-effort STOP is sent so the TV does not stay on
    the mirroring screen.
    """
    if not offers:
        raise ValueError("at least one stream offer is required")

    channel.send(
        RECEIVER_ID,
        NS_RECEIVER,
        {"type": "LAUNCH", "appId": MIRRORING_APP_ID},
        request_id=True,
    )
    deadline = time.monotonic() + timeout
    app: dict[str, Any] | None = None
    while app is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MirroringError("timed out waiting for the receiver to launch the mirroring app")
        message = channel.recv(remaining)
        if message is None:
            continue
        if message.namespace == NS_RECEIVER and message.type == "LAUNCH_ERROR":
            reason = message.payload.get("reason") or message.payload
            raise MirroringError(f"receiver refused to launch the mirroring app: {reason}")
        app = find_app(message, MIRRORING_APP_ID)
    session_id = app.get("sessionId")

    try:
        namespaces = {
            entry.get("name")
            for entry in (app.get("namespaces") or [])
            if isinstance(entry, dict) and entry.get("name")
        }
        if namespaces and NS_WEBRTC not in namespaces:
            raise MirroringError(
                "the mirroring app does not advertise Cast Streaming "
                f"({NS_WEBRTC}); this device may not support low-latency mirroring"
            )
        transport_id = app.get("transportId")
        if not isinstance(transport_id, str) or not isinstance(session_id, str):
            raise MirroringError(f"unexpected mirroring app description from receiver: {app!r}")

        channel.send(transport_id, NS_CONNECTION, {"type": "CONNECT"})
        seq = random.randint(1, 1 << 20)
        channel.send(
            transport_id,
            NS_WEBRTC,
            {
                "type": "OFFER",
                "seqNum": seq,
                "offer": {
                    "castMode": "mirroring",
                    "supportedStreams": [offer.to_dict() for offer in offers],
                },
            },
        )
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MirroringError("timed out waiting for the receiver's ANSWER to the OFFER")
            message = channel.recv(remaining)
            if message is None:
                continue
            if message.namespace != NS_WEBRTC:
                log.debug("Ignoring %s message while waiting for ANSWER: %s", message.namespace, message.payload)
                continue
            if message.type == "ANSWER":
                if message.payload.get("result") != "ok":
                    error = message.payload.get("error") or message.payload
                    raise MirrorRejected(
                        f"receiver rejected the stream offer: {error}",
                        error=error,
                        response=message.payload,
                    )
                answer = message.payload.get("answer")
                if not isinstance(answer, dict) or "udpPort" not in answer:
                    raise MirroringError(f"malformed ANSWER from receiver: {message.payload!r}")
                return MirrorSession(
                    transport_id=transport_id,
                    session_id=session_id,
                    app=app,
                    answer=answer,
                    response=message.payload,
                )
            log.debug("Ignoring mirroring message while waiting for ANSWER: %s", message.payload)
    except Exception:
        if isinstance(session_id, str):
            try:
                stop_mirroring(channel, session_id, timeout=3.0)
            except (MirroringError, ConnectionError, OSError):
                pass
        raise


def stop_mirroring(channel: CastChannel, session_id: str, *, timeout: float = 5.0) -> bool:
    """Ask the receiver to stop the mirroring app; True if the TV confirmed."""
    channel.send(
        RECEIVER_ID,
        NS_RECEIVER,
        {"type": "STOP", "sessionId": session_id},
        request_id=True,
    )
    message = channel.wait_for(
        lambda m: m.namespace == NS_RECEIVER
        and m.type == "RECEIVER_STATUS"
        and find_app(m, MIRRORING_APP_ID) is None,
        timeout,
    )
    return message is not None


def _format_frame_rate(value: Any) -> str:
    try:
        rate = Fraction(str(value))
    except (ValueError, ZeroDivisionError):
        return str(value)
    if rate.denominator == 1:
        return str(rate.numerator)
    text = f"{float(rate):.3f}".rstrip("0").rstrip(".")
    return text


def describe_offer(offer: StreamOffer) -> str:
    """One human-readable line for an offer."""
    if offer.kind == "audio":
        extra = offer.extra
        return (
            f"[{offer.index}] audio {offer.codec}: {offer.clock_rate // 1000} kHz, "
            f"{extra.get('channels', '?')} ch, {int(extra.get('bitRate', 0)) // 1000} kbps, "
            f"target delay {offer.target_delay_ms} ms"
        )
    extra = offer.extra
    resolutions = extra.get("resolutions") or []
    size = ""
    if resolutions:
        width = resolutions[0].get("width")
        height = resolutions[0].get("height")
        size = f"{width}x{height} @ {_format_frame_rate(extra.get('maxFrameRate', '?'))} fps, "
    return (
        f"[{offer.index}] video {offer.codec}: {size}"
        f"max {int(extra.get('maxBitRate', 0)) // 1000} kbps, "
        f"target delay {offer.target_delay_ms} ms"
    )


def describe_session(session: MirrorSession, offers: list[StreamOffer]) -> str:
    """Multi-line summary of what the receiver accepted and any limits it reported."""
    chosen = session.chosen(offers)
    chosen_indexes = {offer.index for offer in chosen}
    lines = [f"TV answered: udpPort={session.udp_port}, sendIndexes={session.send_indexes}"]
    lines.append(
        "Negotiated RTP extensions: "
        + (
            "; ".join(
                f"[{offer.index}] {', '.join(session.rtp_extensions(offer.index)) or 'none'}"
                for offer in chosen
            )
            or "none"
        )
    )
    display = session.answer.get("display")
    if isinstance(display, dict) and isinstance(display.get("dimensions"), dict):
        dims = display["dimensions"]
        scaling = display.get("scaling")
        lines.append(
            f"Receiver display: {dims.get('width')}x{dims.get('height')} @ {dims.get('frameRate', '?')} fps"
            + (f" (scaling: {scaling})" if scaling else "")
        )
    if chosen:
        lines.append("Accepted streams:")
        lines.extend(f"  {describe_offer(offer)}" for offer in chosen)
    else:
        lines.append("Accepted streams: none")
    rejected = [offer for offer in offers if offer.index not in chosen_indexes]
    if rejected:
        lines.append(
            "Not accepted: " + ", ".join(f"[{o.index}] {o.kind} {o.codec}" for o in rejected)
        )
    constraints = session.constraints
    if constraints:
        lines.append("TV constraints:")
        for kind in ("audio", "video"):
            if kind in constraints:
                lines.append(f"  {kind}: {json.dumps(constraints[kind], sort_keys=True)}")
    else:
        lines.append("TV constraints: none reported")
    return "\n".join(lines)
