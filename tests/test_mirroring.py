import random
import unittest
from collections import deque
from typing import Any, Callable

from chromecaster.cast_channel import (
    NS_CONNECTION,
    NS_RECEIVER,
    NS_WEBRTC,
    RECEIVER_ID,
    CastMessage,
)
from chromecaster.mirroring import (
    MIRRORING_APP_ID,
    MirrorRejected,
    MirrorSession,
    MirroringError,
    StreamOffer,
    build_offers,
    describe_session,
    find_app,
    negotiate,
    stop_mirroring,
)


class FakeChannel:
    """In-memory stand-in for CastChannel that records sent messages."""

    def __init__(self, incoming: list[CastMessage] | None = None) -> None:
        self.incoming: deque[CastMessage] = deque(incoming or [])
        self.sent: list[tuple[str, str, dict[str, Any]]] = []

    def send(
        self,
        destination_id: str,
        namespace: str,
        payload: dict[str, Any],
        *,
        request_id: bool = False,
    ) -> int | None:
        if request_id:
            payload = {**payload, "requestId": len(self.sent) + 1}
        self.sent.append((destination_id, namespace, payload))
        return payload.get("requestId") if request_id else None

    def recv(self, timeout: float | None = None) -> CastMessage | None:
        return self.incoming.popleft() if self.incoming else None

    def wait_for(self, predicate: Callable[[CastMessage], bool], timeout: float = 20.0) -> CastMessage | None:
        while self.incoming:
            message = self.incoming.popleft()
            if predicate(message):
                return message
        return None


def receiver_status(apps: list[dict[str, Any]]) -> CastMessage:
    return CastMessage(
        source_id=RECEIVER_ID,
        destination_id="*",
        namespace=NS_RECEIVER,
        payload={"type": "RECEIVER_STATUS", "status": {"applications": apps}},
    )


def webrtc_message(payload: dict[str, Any], source_id: str = "web-5") -> CastMessage:
    return CastMessage(source_id=source_id, destination_id="sender-0", namespace=NS_WEBRTC, payload=payload)


APP = {
    "appId": MIRRORING_APP_ID,
    "displayName": "Mirroring",
    "sessionId": "session-123",
    "transportId": "web-5",
    "namespaces": [{"name": NS_WEBRTC}],
}
ANSWER_OK = webrtc_message(
    {
        "type": "ANSWER",
        "seqNum": 7,
        "result": "ok",
        "answer": {
            "udpPort": 54321,
            "sendIndexes": [0, 1],
            "constraints": {"video": {"maxBitRate": 5_000_000}},
        },
    }
)


class OfferTests(unittest.TestCase):
    def test_default_offers(self) -> None:
        offers = build_offers(rng=random.Random(1234))
        self.assertEqual([(o.kind, o.codec) for o in offers], [("audio", "opus"), ("video", "h264"), ("video", "vp8")])
        self.assertEqual([o.index for o in offers], [0, 1, 2])
        self.assertEqual(len({o.ssrc for o in offers}), 3)

        audio, h264, vp8 = offers
        data = audio.to_dict()
        self.assertEqual(data["type"], "audio_source")
        self.assertEqual(data["rtpProfile"], "cast")
        self.assertEqual(data["rtpPayloadType"], 127)
        self.assertEqual(data["timeBase"], "1/48000")
        self.assertEqual(data["targetDelay"], 150)
        self.assertEqual(data["sampleRate"], 48000)
        self.assertEqual(data["channels"], 2)
        self.assertEqual(data["bitRate"], 128_000)
        self.assertEqual(data["rtpExtensions"], ["adaptive_playout_delay"])
        self.assertEqual(len(data["aesKey"]), 32)
        self.assertEqual(len(data["aesIvMask"]), 32)
        int(data["aesKey"], 16)
        self.assertFalse(data["receiverRtcpEventLog"])
        self.assertEqual(len(audio.key), 16)
        self.assertNotEqual(audio.key, audio.iv_mask)

        for offer in (h264, vp8):
            video = offer.to_dict()
            self.assertEqual(video["type"], "video_source")
            self.assertEqual(video["rtpPayloadType"], 96)
            self.assertEqual(video["timeBase"], "1/90000")
            self.assertEqual(video["maxFrameRate"], "30000/1000")
            self.assertEqual(video["maxBitRate"], 6_000_000)
            self.assertEqual(video["resolutions"], [{"width": 1920, "height": 1080}])
            self.assertEqual(video["rtpExtensions"], ["adaptive_playout_delay"])

    def test_chrome_mirroring_payload_types_are_used_for_all_models(self) -> None:
        offers = build_offers(codecs=("h264", "vp8"), rng=random.Random(3))
        self.assertEqual([offer.payload_type for offer in offers], [127, 96, 96])

    def test_custom_offer_parameters(self) -> None:
        offers = build_offers(
            fps=60,
            width=1280,
            height=720,
            bitrate_kbps=3000,
            delay_ms=80,
            codecs=("h264",),
            include_audio=False,
            rng=random.Random(99),
        )
        self.assertEqual(len(offers), 1)
        video = offers[0]
        self.assertEqual(video.index, 0)
        self.assertEqual(video.codec, "h264")
        self.assertEqual(video.to_dict()["maxFrameRate"], "60000/1000")
        self.assertEqual(video.to_dict()["maxBitRate"], 3_000_000)
        self.assertEqual(video.to_dict()["resolutions"], [{"width": 1280, "height": 720}])
        self.assertEqual(video.target_delay_ms, 80)

    def test_aac_audio_offer(self) -> None:
        audio = build_offers(audio_codec="aac", codecs=(), rng=random.Random(15))[0]
        self.assertEqual(audio.codec, "aac")
        self.assertEqual(audio.to_dict()["sampleRate"], 48000)
        self.assertEqual(audio.to_dict()["rtpPayloadType"], 127)

    def test_rejects_unknown_audio_codec(self) -> None:
        with self.assertRaises(ValueError):
            build_offers(audio_codec="unknown")

    def test_keys_are_random(self) -> None:
        a = build_offers(codecs=("h264",), include_audio=False)[0]
        b = build_offers(codecs=("h264",), include_audio=False)[0]
        self.assertNotEqual(a.key, b.key)
        self.assertNotEqual(a.ssrc, b.ssrc)


class FindAppTests(unittest.TestCase):
    def test_finds_app(self) -> None:
        self.assertEqual(find_app(receiver_status([APP]), MIRRORING_APP_ID), APP)

    def test_returns_none_for_other_app_or_type(self) -> None:
        other = dict(APP, appId="CC1AD845")
        self.assertIsNone(find_app(receiver_status([other]), MIRRORING_APP_ID))
        self.assertIsNone(find_app(receiver_status([]), MIRRORING_APP_ID))
        not_status = CastMessage("receiver-0", "*", NS_RECEIVER, {"type": "LAUNCH_ERROR"})
        self.assertIsNone(find_app(not_status, MIRRORING_APP_ID))


class NegotiateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.offers = build_offers(rng=random.Random(7))

    def test_success(self) -> None:
        channel = FakeChannel([receiver_status([]), receiver_status([APP]), ANSWER_OK])
        session = negotiate(channel, self.offers, timeout=0.5)

        self.assertEqual(session.transport_id, "web-5")
        self.assertEqual(session.session_id, "session-123")
        self.assertEqual(session.udp_port, 54321)
        self.assertEqual(session.send_indexes, [0, 1])
        self.assertEqual(session.constraints, {"video": {"maxBitRate": 5_000_000}})
        self.assertEqual(session.rtp_extensions(0), ())
        self.assertFalse(session.supports_rtp_extension(0, "adaptive_playout_delay"))
        self.assertEqual([(o.kind, o.codec) for o in session.chosen(self.offers)], [("audio", "opus"), ("video", "h264")])
        self.assertEqual(session.response["type"], "ANSWER")

        launch, connect, offer = channel.sent
        self.assertEqual((launch[0], launch[1], launch[2]["type"], launch[2]["appId"]), (RECEIVER_ID, NS_RECEIVER, "LAUNCH", MIRRORING_APP_ID))
        self.assertIn("requestId", launch[2])
        self.assertEqual((connect[0], connect[1], connect[2]), ("web-5", NS_CONNECTION, {"type": "CONNECT"}))
        self.assertEqual((offer[0], offer[1], offer[2]["type"]), ("web-5", NS_WEBRTC, "OFFER"))
        self.assertEqual(offer[2]["offer"]["castMode"], "mirroring")
        self.assertEqual(offer[2]["offer"]["supportedStreams"], [o.to_dict() for o in self.offers])
        self.assertIsInstance(offer[2]["seqNum"], int)

    def test_rtp_extensions_are_mapped_to_accepted_streams(self) -> None:
        answer = webrtc_message(
            {
                "type": "ANSWER",
                "seqNum": 7,
                "result": "ok",
                "answer": {
                    "udpPort": 54321,
                    "sendIndexes": [1, 0],
                    "rtpExtensions": [[], ["adaptive_playout_delay"]],
                },
            }
        )
        session = negotiate(FakeChannel([receiver_status([APP]), answer]), self.offers, timeout=0.5)

        self.assertEqual(session.rtp_extensions(1), ())
        self.assertEqual(session.rtp_extensions(0), ("adaptive_playout_delay",))
        self.assertTrue(session.supports_rtp_extension(0, "adaptive_playout_delay"))
        self.assertFalse(session.supports_rtp_extension(1, "adaptive_playout_delay"))

    def test_ignores_other_messages_before_answer(self) -> None:
        chatter = webrtc_message({"type": "CAPABILITIES", "seqNum": 1, "capabilities": {}})
        heartbeat = CastMessage("receiver-0", "sender-0", "urn:x-cast:com.google.cast.heartbeat", {"type": "PONG"})
        channel = FakeChannel([receiver_status([APP]), chatter, heartbeat, ANSWER_OK])
        session = negotiate(channel, self.offers, timeout=0.5)
        self.assertEqual(session.udp_port, 54321)

    def test_rejected_offer_stops_app_and_raises(self) -> None:
        rejected = webrtc_message({"type": "ANSWER", "seqNum": 7, "result": "error", "error": "unsupported codec"})
        channel = FakeChannel([receiver_status([APP]), rejected, receiver_status([])])
        with self.assertRaises(MirrorRejected) as ctx:
            negotiate(channel, self.offers, timeout=0.5)
        self.assertEqual(ctx.exception.error, "unsupported codec")
        self.assertEqual(ctx.exception.response["result"], "error")
        stops = [m for m in channel.sent if m[2].get("type") == "STOP"]
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0][0], RECEIVER_ID)
        self.assertEqual(stops[0][2]["sessionId"], "session-123")

    def test_launch_error_raises(self) -> None:
        error = CastMessage(RECEIVER_ID, "sender-0", NS_RECEIVER, {"type": "LAUNCH_ERROR", "reason": "NOT_FOUND"})
        channel = FakeChannel([error])
        with self.assertRaises(MirroringError) as ctx:
            negotiate(channel, self.offers, timeout=0.5)
        self.assertIn("NOT_FOUND", str(ctx.exception))
        self.assertEqual([m[2]["type"] for m in channel.sent], ["LAUNCH"])

    def test_missing_webrtc_namespace_stops_app(self) -> None:
        app = dict(APP, namespaces=[{"name": "urn:x-cast:com.google.cast.media"}])
        channel = FakeChannel([receiver_status([app]), receiver_status([])])
        with self.assertRaises(MirroringError) as ctx:
            negotiate(channel, self.offers, timeout=0.5)
        self.assertIn("Cast Streaming", str(ctx.exception))
        self.assertNotIn("OFFER", [m[2]["type"] for m in channel.sent])
        self.assertIn("STOP", [m[2]["type"] for m in channel.sent])

    def test_answer_without_udp_port_is_malformed(self) -> None:
        bad = webrtc_message({"type": "ANSWER", "result": "ok", "answer": {"sendIndexes": []}})
        channel = FakeChannel([receiver_status([APP]), bad, receiver_status([])])
        with self.assertRaises(MirroringError) as ctx:
            negotiate(channel, self.offers, timeout=0.5)
        self.assertIn("malformed ANSWER", str(ctx.exception))

    def test_requires_offers(self) -> None:
        with self.assertRaises(ValueError):
            negotiate(FakeChannel(), [])

    def test_timeout_waiting_for_answer(self) -> None:
        channel = FakeChannel([receiver_status([APP]), receiver_status([])])
        with self.assertRaises(MirroringError) as ctx:
            negotiate(channel, self.offers, timeout=0.05)
        self.assertIn("ANSWER", str(ctx.exception))


class StopTests(unittest.TestCase):
    def test_stop_confirmed(self) -> None:
        channel = FakeChannel([receiver_status([])])
        self.assertTrue(stop_mirroring(channel, "session-123", timeout=0.1))
        self.assertEqual(channel.sent[0][1:], (NS_RECEIVER, {"type": "STOP", "sessionId": "session-123", "requestId": 1}))

    def test_stop_unconfirmed(self) -> None:
        self.assertFalse(stop_mirroring(FakeChannel(), "session-123", timeout=0.05))


class DescribeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.offers = build_offers(rng=random.Random(3))
        self.session = MirrorSession(
            transport_id="web-5",
            session_id="s",
            app=APP,
            answer={
                "udpPort": 43210,
                "sendIndexes": [0, 1],
                "display": {"dimensions": {"width": 3840, "height": 2160, "frameRate": "60"}, "scaling": "sender"},
                "constraints": {"video": {"maxDimensions": {"width": 1920, "height": 1080}}},
            },
            response={},
        )

    def test_describes_chosen_and_rejected(self) -> None:
        text = describe_session(self.session, self.offers)
        self.assertIn("udpPort=43210", text)
        self.assertIn("Negotiated RTP extensions: [0] none; [1] none", text)
        self.assertIn("sendIndexes=[0, 1]", text)
        self.assertIn("Receiver display: 3840x2160 @ 60 fps (scaling: sender)", text)
        self.assertIn("[0] audio opus: 48 kHz, 2 ch, 128 kbps", text)
        self.assertIn("[1] video h264: 1920x1080 @ 30 fps, max 6000 kbps", text)
        self.assertIn("Not accepted: [2] video vp8", text)
        self.assertIn('video: {"maxDimensions": {"height": 1080, "width": 1920}}', text)

    def test_reports_missing_constraints(self) -> None:
        session = MirrorSession("t", "s", APP, {"udpPort": 1, "sendIndexes": []}, {})
        text = describe_session(session, self.offers)
        self.assertIn("Accepted streams: none", text)
        self.assertIn("TV constraints: none reported", text)


if __name__ == "__main__":
    unittest.main()
