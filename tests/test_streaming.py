import random
import socket
import struct
import time
import unittest
from unittest.mock import patch

from chromecaster.mirroring import StreamOffer, build_offers
from chromecaster.streaming import (
    CAST_HEADER_SIZE,
    MAX_PACKET_PAYLOAD,
    MAX_UDP_PACKET,
    RTP_HEADER_SIZE,
    CastMediaTransport,
    CastStreamSender,
    FrameCipher,
    LossEntry,
    ntp_timestamp,
    parse_rtcp_feedback,
)
from chromecaster.streaming.transport import CastFeedback, PictureLossIndicator


def make_offer(**kwargs) -> StreamOffer:
    options = {"include_audio": False, "codecs": ("h264",), "rng": random.Random(42)}
    options.update(kwargs)
    return build_offers(**options)[0]


def rtcp_packet(fmt_or_count: int, packet_type: int, payload: bytes) -> bytes:
    assert (len(payload) + 4) % 4 == 0
    length_words = (len(payload) + 4) // 4 - 1
    return struct.pack(">BBH", 0x80 | fmt_or_count, packet_type, length_words) + payload


def make_cast_feedback(
    media_ssrc: int,
    checkpoint: int,
    losses: list[tuple[int, int, int]] | None = None,
    *,
    sender_ssrc: int = 0x11111111,
    playout_delay: int = 150,
    cst2: tuple[int, bytes] | None = None,
) -> bytes:
    losses = losses or []
    payload = struct.pack(
        ">IIIBBH", sender_ssrc, media_ssrc, int.from_bytes(b"CAST", "big"), checkpoint, len(losses), playout_delay
    )
    for frame_id, packet_id, bits in losses:
        payload += struct.pack(">BHB", frame_id, packet_id, bits)
    if cst2 is not None:
        feedback_count, bitvector = cst2
        payload += b"CST2" + struct.pack(">BB", feedback_count, len(bitvector)) + bitvector
        if len(payload) % 4:
            payload += b"\x00" * (4 - len(payload) % 4)
    return rtcp_packet(15, 206, payload)


def make_pli(media_ssrc: int, *, sender_ssrc: int = 0x11111111) -> bytes:
    return rtcp_packet(1, 206, struct.pack(">II", sender_ssrc, media_ssrc))


def make_rr(sender_ssrc: int = 0x11111111, report_count: int = 0) -> bytes:
    return rtcp_packet(report_count, 201, struct.pack(">I", sender_ssrc))


def parse_rtp(packet: bytes) -> dict:
    first, second, seq, timestamp, ssrc = struct.unpack_from(">BBHII", packet, 0)
    flags, frame_id, packet_id, last_packet_id, reference_id = struct.unpack_from(
        ">BBHHB", packet, RTP_HEADER_SIZE
    )
    offset = RTP_HEADER_SIZE + CAST_HEADER_SIZE
    extensions = []
    for _ in range(flags & 0x3F):
        header = struct.unpack_from(">H", packet, offset)[0]
        offset += 2
        extension_type, extension_size = header >> 10, header & 0x3FF
        extension_data = packet[offset : offset + extension_size]
        offset += extension_size
        extensions.append((extension_type, extension_data))
    return {
        "version": first >> 6,
        "marker": bool(second & 0x80),
        "payload_type": second & 0x7F,
        "seq": seq,
        "timestamp": timestamp,
        "ssrc": ssrc,
        "flags": flags,
        "keyframe": bool(flags & 0x80),
        "has_reference": bool(flags & 0x40),
        "frame_id": frame_id,
        "packet_id": packet_id,
        "last_packet_id": last_packet_id,
        "reference_id": reference_id,
        "extensions": extensions,
        "payload": packet[offset:],
    }


class FrameCipherTests(unittest.TestCase):
    def test_nist_aes_ctr_vector_with_zero_mask(self) -> None:
        # NIST SP 800-38A, F.5.1 CTR-AES128.Encrypt, block 1.
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        initial_counter = bytes.fromhex("f0f1f2f3f4f5f6f7f8f9fafbfcfdfeff")
        # IV = frame nonce (all zero for frame 0) XOR iv_mask, so pick iv_mask = counter.
        cipher = FrameCipher(key)
        plaintext = bytes.fromhex("6bc1bee22e409f96e93d7e117393172a")
        self.assertEqual(
            cipher.encrypt(0, initial_counter, plaintext).hex(),
            "874d6191b620e3261bef6864990db6ce",
        )
        self.assertEqual(cipher.decrypt(0, initial_counter, bytes.fromhex("874d6191b620e3261bef6864990db6ce")), plaintext)

    def test_frame_iv_construction(self) -> None:
        cipher = FrameCipher(b"\x01" * 16)
        mask = bytes(range(16))
        nonce = b"\x00" * 8 + struct.pack(">I", 0x01020304) + b"\x00" * 4
        expected = bytes(a ^ b for a, b in zip(nonce, mask))
        self.assertEqual(cipher.frame_iv(0x01020304, mask), expected)
        # Only the low 32 bits of a (hypothetical) oversized frame id are used.
        self.assertEqual(cipher.frame_iv((1 << 32) + 0x01020304, mask), expected)

    def test_roundtrip_and_wrong_frame(self) -> None:
        cipher = FrameCipher(bytes(range(16)))
        mask = bytes(range(16, 32))
        data = bytes(range(256)) + b"tail"  # not a multiple of the AES block size
        encrypted = cipher.encrypt(7, mask, data)
        self.assertEqual(len(encrypted), len(data))
        self.assertNotEqual(encrypted, data)
        self.assertEqual(cipher.decrypt(7, mask, encrypted), data)
        self.assertNotEqual(cipher.decrypt(8, mask, encrypted), data)

    def test_rejects_bad_key_and_mask(self) -> None:
        with self.assertRaises(ValueError):
            FrameCipher(b"short")
        cipher = FrameCipher(b"k" * 16)
        with self.assertRaises(ValueError):
            cipher.frame_iv(0, b"short")

    def test_ntp_timestamp(self) -> None:
        self.assertEqual(ntp_timestamp(0), 2_208_988_800 << 32)
        self.assertEqual(ntp_timestamp(0.5), (2_208_988_800 << 32) | (1 << 31))
        value = ntp_timestamp(1_700_000_000.25)
        self.assertEqual(value >> 32, 1_700_000_000 + 2_208_988_800)
        self.assertEqual(value & 0xFFFFFFFF, 1 << 30)


class SenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.offer = make_offer()
        self.clock_state = [1_000_000_000, 1_700_000_000.0]
        self.sent: list[bytes] = []
        self.keyframe_requests: list[bool] = []

    def make_sender(self, *, adaptive_playout_delay: bool = False) -> CastStreamSender:
        sender = CastStreamSender(
            self.offer,
            clock=lambda: (self.clock_state[0], self.clock_state[1]),
            on_keyframe_needed=lambda: self.keyframe_requests.append(True),
            adaptive_playout_delay=adaptive_playout_delay,
        )
        sender.attach(self.sent.append)
        return sender

    def test_keyframe_sends_sender_report_then_encrypted_rtp(self) -> None:
        sender = self.make_sender(adaptive_playout_delay=True)
        data = b"encoded-keyframe-payload"
        self.assertTrue(sender.send_frame(data, 500_000_000, True))
        self.assertEqual(len(self.sent), 2)

        report, packet = self.sent
        self.assertEqual(len(report), 28)
        first, packet_type, length_words, ssrc, ntp, rtp_ts, packets, octets = struct.unpack(
            ">BBHIQIII", report
        )
        self.assertEqual((first, packet_type, length_words), (0x80, 200, 6))
        self.assertEqual(ssrc, self.offer.ssrc)
        self.assertEqual(ntp, ntp_timestamp(1_700_000_000.0))
        self.assertEqual(rtp_ts, 90_000)  # 1 s running time * 90 kHz
        self.assertEqual((packets, octets), (0, 0))

        rtp = parse_rtp(packet)
        self.assertEqual(rtp["version"], 2)
        self.assertTrue(rtp["marker"])
        self.assertEqual(rtp["payload_type"], 96)
        self.assertEqual(rtp["ssrc"], self.offer.ssrc)
        self.assertEqual(rtp["timestamp"], 45_000)  # 0.5 s * 90 kHz
        self.assertEqual(rtp["flags"], 0xC1)
        self.assertTrue(rtp["keyframe"])
        self.assertTrue(rtp["has_reference"])
        self.assertEqual(rtp["extensions"], [(1, struct.pack(">H", 150))])
        self.assertEqual((rtp["frame_id"], rtp["packet_id"], rtp["last_packet_id"]), (0, 0, 0))
        self.assertEqual(rtp["reference_id"], 0)
        cipher = FrameCipher(self.offer.key)
        self.assertEqual(cipher.decrypt(0, self.offer.iv_mask, rtp["payload"]), data)

        stats = sender.snapshot()
        self.assertEqual((stats.frames_sent, stats.keyframes_sent, stats.packets_sent), (1, 1, 1))
        self.assertEqual(stats.bytes_sent, len(data))
        self.assertEqual(sender.checkpoint, -1)
        self.assertEqual(sender.in_flight, 1)

    def test_playout_delay_extension_is_omitted_without_negotiation(self) -> None:
        sender = self.make_sender()
        self.assertTrue(sender.send_frame(b"keyframe", 0, True))

        rtp = parse_rtp(self.sent[1])
        self.assertEqual(rtp["flags"], 0xC0)
        self.assertEqual(rtp["extensions"], [])

    def test_first_non_keyframe_is_dropped_and_requests_keyframe(self) -> None:
        sender = self.make_sender()
        self.assertFalse(sender.send_frame(b"delta", 0, False))
        # Only the Sender Report goes out; no RTP packet for the undecodable frame.
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][1], 200)
        self.assertEqual(self.keyframe_requests, [True])
        stats = sender.snapshot()
        self.assertEqual((stats.frames_sent, stats.frames_dropped), (0, 1))

        self.assertTrue(sender.send_frame(b"key", 0, True))
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1][1] & 0x7F, 96)
        self.assertEqual(sender.snapshot().frames_dropped, 1)
        self.assertEqual(sender.snapshot().frames_sent, 1)

    def test_fragmentation_sequence_and_flags(self) -> None:
        sender = self.make_sender()
        data = bytes((i * 37) & 0xFF for i in range(MAX_PACKET_PAYLOAD * 2 + 100))
        self.assertTrue(sender.send_frame(data, 1_000_000_000, True))
        self.assertEqual(len(self.sent), 4)  # SR + 3 packets
        report, *packets = self.sent
        self.assertEqual(len(packets), 3)

        parsed = [parse_rtp(packet) for packet in packets]
        self.assertEqual([p["packet_id"] for p in parsed], [0, 1, 2])
        self.assertEqual([p["last_packet_id"] for p in parsed], [2, 2, 2])
        self.assertEqual([p["marker"] for p in parsed], [False, False, True])
        self.assertEqual([p["keyframe"] for p in parsed], [True, True, True])
        self.assertEqual([p["frame_id"] for p in parsed], [0, 0, 0])
        sequences = [p["seq"] for p in parsed]
        self.assertEqual(sequences[1], (sequences[0] + 1) & 0xFFFF)
        self.assertEqual(sequences[2], (sequences[1] + 1) & 0xFFFF)
        self.assertEqual([len(p["payload"]) for p in parsed[:2]], [MAX_PACKET_PAYLOAD] * 2)
        self.assertLessEqual(len(parsed[2]["payload"]), MAX_PACKET_PAYLOAD)
        self.assertLessEqual(max(len(p) for p in packets), MAX_UDP_PACKET)

        cipher = FrameCipher(self.offer.key)
        encrypted = b"".join(p["payload"] for p in parsed)
        self.assertEqual(cipher.decrypt(0, self.offer.iv_mask, encrypted), data)
        self.assertEqual(sender.snapshot().bytes_sent, len(data))

    def test_delta_frame_headers(self) -> None:
        packets: list[bytes] = []
        sender = self.make_sender()
        sender.attach(packets.append)
        sender.send_frame(b"k", 0, True)  # SR + frame 0
        sender.send_frame(b"d1", 500_000_000, False)  # frame 1
        sender.send_frame(b"d2", 1_000_000_000, False)  # frame 2
        self.assertEqual(len(packets), 4)

        f1 = parse_rtp(packets[2])
        self.assertEqual((f1["frame_id"], f1["reference_id"]), (1, 0))
        self.assertEqual(f1["flags"], 0x40)
        self.assertFalse(f1["keyframe"])
        self.assertEqual(f1["timestamp"], 45_000)

        f2 = parse_rtp(packets[3])
        self.assertEqual((f2["frame_id"], f2["reference_id"]), (2, 1))
        self.assertEqual(f2["flags"], 0x40)
        self.assertEqual(f2["timestamp"], 90_000)

    def test_ack_checkpoint_frees_history_and_handles_wrap(self) -> None:
        sender = self.make_sender()
        feedback_count = 0
        for index in range(260):
            self.assertTrue(sender.send_frame(b"k" if index == 0 else b"d", index * 33_000_000, index == 0))
            # Keep in-flight low with periodic feedback for the first 240 frames.
            if index < 240 and index % 10 == 9:
                sender.on_feedback(index & 0xFF, [])
                feedback_count += 1
        self.assertEqual(feedback_count, 24)
        self.assertEqual(sender.checkpoint, 239)
        self.assertEqual(sender.next_frame_id, 260)
        self.assertEqual(sender.in_flight, 20)
        self.assertEqual(sorted(sender._history), list(range(240, 260)))  # only unacked frames

        # Acknowledging frame 258 (low 8 bits = 2) and then 259 (low 8 bits = 3).
        sender.on_feedback(2, [])
        self.assertEqual(sender.checkpoint, 258)
        self.assertEqual(sender.in_flight, 1)
        self.assertEqual(sorted(sender._history), [259])

        sender.on_feedback(3, [])
        self.assertEqual(sender.checkpoint, 259)
        self.assertEqual(sender.in_flight, 0)
        self.assertEqual(sender._history, {})
        self.assertEqual(sender.snapshot().feedback_messages, 26)

    def test_nack_retransmits_requested_packets_and_rate_limits(self) -> None:
        packets: list[bytes] = []
        sender = self.make_sender()
        sender.attach(packets.append)
        sender.send_frame(b"key", 0, True)
        big = b"x" * (MAX_PACKET_PAYLOAD * 2 + 10)  # 3 packets: ids 0, 1, 2
        sender.send_frame(big, 33_000_000, False)
        sender.send_frame(b"tail", 66_000_000, False)
        frame1_packets = packets[2:5]
        self.assertEqual(len(frame1_packets), 3)
        packets.clear()

        # NACK frame 1, starting at packet 0, with bit 1 -> packets 0 and 2.
        sender.on_feedback(0, [(1, 0, 0b00000010)])
        self.assertEqual(len(packets), 2)
        self.assertIs(packets[0], frame1_packets[0])
        self.assertIs(packets[1], frame1_packets[2])
        stats = sender.snapshot()
        self.assertEqual((stats.packets_retransmitted, stats.nack_entries), (2, 1))

        # An immediate duplicate NACK is rate-limited.
        packets.clear()
        sender.on_feedback(0, [(1, 0, 0b00000010)])
        self.assertEqual(packets, [])
        self.assertEqual(sender.snapshot().packets_retransmitted, 2)
        self.assertEqual(sender.snapshot().nack_entries, 2)

    def test_retransmissions_are_capped_per_packet(self) -> None:
        packets: list[bytes] = []
        sender = self.make_sender()
        sender.attach(packets.append)
        sender.send_frame(b"key", 0, True)
        sender.send_frame(b"delta", 33_000_000, False)
        packets.clear()

        with patch(
            "chromecaster.streaming.sender.time.monotonic",
            side_effect=[100.0, 100.01, 100.021, 100.05, 100.08],
        ):
            sender.on_feedback(0, [(1, 0, 0)])
            self.assertEqual(len(packets), 1)
            packets.clear()

            sender.on_feedback(0, [(1, 0, 0)])
            self.assertEqual(packets, [])

            sender.on_feedback(0, [(1, 0, 0)])
            self.assertEqual(len(packets), 1)
            packets.clear()

            sender.on_feedback(0, [(1, 0, 0)])
            self.assertEqual(packets, [])

            sender.on_feedback(1, [])

        self.assertEqual(sender.snapshot().packets_retransmitted, 2)
        self.assertEqual(sender._retransmission_state, {})

    def test_nack_all_packets_lost(self) -> None:
        packets: list[bytes] = []
        sender = self.make_sender()
        sender.attach(packets.append)
        sender.send_frame(b"key", 0, True)
        sender.send_frame(b"y" * (MAX_PACKET_PAYLOAD * 2 + 10), 33_000_000, False)
        frame1_packets = packets[2:5]
        packets.clear()
        sender.on_feedback(0, [(1, 0xFFFF, 0)])
        self.assertEqual(len(packets), 3)
        for resent, original in zip(packets, frame1_packets):
            self.assertIs(resent, original)

    def test_late_nack_is_ignored_after_ack(self) -> None:
        packets: list[bytes] = []
        sender = self.make_sender()
        sender.attach(packets.append)
        sender.send_frame(b"key", 0, True)
        sender.send_frame(b"one", 33_000_000, False)
        sender.send_frame(b"two", 66_000_000, False)
        sender.on_feedback(2, [])
        packets.clear()
        sender.on_feedback(2, [(1, 0, 0)])
        self.assertEqual(packets, [])
        stats = sender.snapshot()
        self.assertEqual(stats.late_feedback_ignored, 1)
        self.assertEqual(stats.packets_retransmitted, 0)

    def test_unacked_limit_drops_then_restarts_on_keyframe(self) -> None:
        packets: list[bytes] = []
        sender = self.make_sender()
        sender.attach(packets.append)
        self.assertTrue(sender.send_frame(b"key", 0, True))  # frame 0
        for index in range(1, 100):
            self.assertTrue(sender.send_frame(b"d", index * 33_000_000, False))
        self.assertEqual(sender.in_flight, 100)
        self.assertEqual(self.keyframe_requests, [])

        # Frames 100..109 are dropped while the receiver is not acknowledging.
        for index in range(100, 110):
            self.assertFalse(sender.send_frame(b"d", index * 33_000_000, False))
        self.assertTrue(self.keyframe_requests)
        self.assertEqual(sender.snapshot().frames_dropped, 10)
        self.assertEqual(sender.snapshot().frames_sent, 100)

        # A keyframe restarts the stream with the old unacked frames abandoned.
        self.assertTrue(sender.send_frame(b"key2", 110 * 33_000_000, True))
        self.assertEqual(sender.next_frame_id, 101)
        self.assertEqual(sender.in_flight, 1)
        self.assertEqual(sender.checkpoint, 99)
        self.assertEqual(sender.snapshot().keyframes_sent, 2)
        restarted = parse_rtp(packets[-1])
        self.assertEqual((restarted["frame_id"], restarted["flags"]), (100, 0xC0))

        # The receiver acknowledging the new keyframe (low 8 bits = 100) recovers.
        sender.on_feedback(100, [])
        self.assertEqual(sender.checkpoint, 100)
        self.assertEqual(sender.in_flight, 0)

        # Normal sending resumes.
        self.assertTrue(sender.send_frame(b"d", 111 * 33_000_000, False))
        self.assertEqual(sender.next_frame_id, 102)

    def test_pli_requests_keyframe(self) -> None:
        sender = self.make_sender()
        sender.on_pli()
        sender.on_pli()
        self.assertEqual(sender.snapshot().pli_requests, 2)
        self.assertEqual(len(self.keyframe_requests), 2)

    def test_sender_report_reflects_counts_and_periodic_timestamps(self) -> None:
        sender = self.make_sender()
        sender.send_frame(b"one", 500_000_000, True)
        self.sent.clear()
        self.clock_state[0] = 2_500_000_000
        self.clock_state[1] = 1_700_000_002.0
        sender.send_sender_report()
        report = self.sent[0]
        first, packet_type, length_words, ssrc, ntp, rtp_ts, packets, octets = struct.unpack(
            ">BBHIQIII", report
        )
        self.assertEqual((first, packet_type, length_words), (0x80, 200, 6))
        self.assertEqual(ssrc, self.offer.ssrc)
        self.assertEqual(ntp, ntp_timestamp(1_700_000_002.0))
        self.assertEqual(rtp_ts, 225_000)
        self.assertEqual(packets, 1)
        self.assertEqual(octets, 3)

    def test_requires_attach_and_accepts_audio_offer(self) -> None:
        sender = CastStreamSender(self.offer, clock=lambda: (0, 0.0))
        with self.assertRaises(RuntimeError):
            sender.send_frame(b"x", 0, True)
        sent: list[bytes] = []
        sender.attach(sent.append)
        sender.close()
        self.assertFalse(sender.send_frame(b"x", 0, True))
        self.assertEqual(sent, [])

        audio_offer = build_offers(rng=random.Random(1))[0]
        audio_sender = CastStreamSender(audio_offer, clock=lambda: (0, 0.0))
        self.assertEqual(audio_sender.kind, "audio")
        self.assertTrue(audio_sender.is_audio)

        with self.assertRaises(ValueError):
            CastStreamSender(
                StreamOffer(
                    index=0,
                    kind="data",
                    codec="opus",
                    ssrc=1,
                    payload_type=127,
                    clock_rate=48000,
                    target_delay_ms=150,
                    key=b"k" * 16,
                    iv_mask=b"i" * 16,
                ),
                clock=lambda: (0, 0.0),
            )


class AudioSenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.offer = build_offers(include_audio=True, codecs=(), rng=random.Random(7))[0]
        self.assertEqual(self.offer.kind, "audio")
        self.clock_state = [1_000_000_000, 1_700_000_000.0]
        self.sent: list[bytes] = []
        self.keyframe_requests: list[bool] = []
        self.sender = CastStreamSender(
            self.offer,
            clock=lambda: (self.clock_state[0], self.clock_state[1]),
            on_keyframe_needed=lambda: self.keyframe_requests.append(True),
            adaptive_playout_delay=True,
        )
        self.sender.attach(self.sent.append)

    def test_audio_packet_header_clock_and_sender_report(self) -> None:
        data = b"opus-packet-payload"
        # Audio frames are independent: even keyframe=False is sent as a keyframe.
        self.assertTrue(self.sender.send_frame(data, 1_250_000_000, False))
        self.assertEqual(len(self.sent), 2)
        report, packet = self.sent
        first, packet_type, length_words, ssrc, ntp, rtp_ts, packets, octets = struct.unpack(
            ">BBHIQIII", report
        )
        self.assertEqual((first, packet_type, length_words), (0x80, 200, 6))
        self.assertEqual(ssrc, self.offer.ssrc)
        self.assertEqual(ntp, ntp_timestamp(1_700_000_000.0))
        self.assertEqual(rtp_ts, 48_000)  # 1 s running time * 48 kHz
        self.assertEqual((packets, octets), (0, 0))

        rtp = parse_rtp(packet)
        self.assertEqual(rtp["version"], 2)
        self.assertTrue(rtp["marker"])
        self.assertEqual(rtp["payload_type"], 127)
        self.assertEqual(rtp["ssrc"], self.offer.ssrc)
        self.assertEqual(rtp["timestamp"], 60_000)  # 1.25 s * 48 kHz
        self.assertEqual(rtp["flags"], 0xC1)
        self.assertTrue(rtp["keyframe"])
        self.assertTrue(rtp["has_reference"])
        self.assertEqual(rtp["extensions"], [(1, struct.pack(">H", 150))])
        self.assertEqual((rtp["frame_id"], rtp["packet_id"], rtp["last_packet_id"]), (0, 0, 0))
        self.assertEqual(rtp["reference_id"], 0)
        cipher = FrameCipher(self.offer.key)
        self.assertEqual(cipher.decrypt(0, self.offer.iv_mask, rtp["payload"]), data)

        stats = self.sender.snapshot()
        self.assertEqual((stats.frames_sent, stats.packets_sent), (1, 1))
        self.assertEqual(stats.bytes_sent, len(data))
        self.assertEqual(stats.frames_dropped, 0)

    def test_audio_is_never_gated_on_keyframes_or_acks(self) -> None:
        for index in range(120):
            self.assertTrue(
                self.sender.send_frame(bytes([index]) * 40, index * 10_000_000, False)
            )
        self.assertEqual(self.keyframe_requests, [])
        self.assertEqual(self.sender.next_frame_id, 120)
        self.assertEqual(self.sender.in_flight, 120)
        stats = self.sender.snapshot()
        self.assertEqual((stats.frames_sent, stats.frames_dropped, stats.keyframes_sent), (120, 0, 120))

        rtp_packets = [parse_rtp(packet) for packet in self.sent[1:]]
        for index, rtp in enumerate(rtp_packets):
            self.assertEqual(rtp["frame_id"], index & 0xFF)
            self.assertEqual(rtp["reference_id"], index & 0xFF)
            self.assertEqual(rtp["flags"], 0xC1 if index % 100 == 0 else 0xC0)
            expected_ticks = index * 10_000_000 * 48_000 // 1_000_000_000
            self.assertEqual(rtp["timestamp"], expected_ticks & 0xFFFFFFFF)
            cipher = FrameCipher(self.offer.key)
            self.assertEqual(
                cipher.decrypt(index, self.offer.iv_mask, rtp["payload"]), bytes([index]) * 40
            )

        # The receiver's checkpoint acknowledges audio frames and frees history.
        self.sender.on_feedback(119, [])
        self.assertEqual(self.sender.checkpoint, 119)
        self.assertEqual(self.sender.in_flight, 0)
        self.assertEqual(self.sender._history, {})

    def test_audio_nack_retransmits_and_multi_packet_frames(self) -> None:
        big = b"o" * (MAX_PACKET_PAYLOAD + 25)
        self.assertTrue(self.sender.send_frame(big, 0, True))
        self.assertEqual(len(self.sent), 3)  # SR + 2 packets
        frame_packets = self.sent[1:]
        parsed = [parse_rtp(packet) for packet in frame_packets]
        self.assertEqual([p["packet_id"] for p in parsed], [0, 1])
        self.assertEqual([p["last_packet_id"] for p in parsed], [1, 1])
        self.assertEqual([p["marker"] for p in parsed], [False, True])
        self.sent.clear()

        # NACK packet 1 of frame 0 (packet_id=1, no following packets).
        self.sender.on_feedback(0xFF, [(0, 1, 0)])
        self.assertEqual(len(self.sent), 1)
        self.assertIs(self.sent[0], frame_packets[1])
        self.assertEqual(self.sender.snapshot().packets_retransmitted, 1)


class RtcpParserTests(unittest.TestCase):
    def test_compound_packet_with_rr_xr_pli_and_feedback(self) -> None:
        media_ssrc = 0x12345678
        xr_payload = struct.pack(">I", 0x11111111) + b"\x04\x00\x00\x02" + b"\x00" * 8
        compound = (
            make_rr()
            + rtcp_packet(0, 207, xr_payload)
            + make_pli(media_ssrc)
            + make_cast_feedback(
                media_ssrc,
                checkpoint=10,
                losses=[(11, 0, 0b00000010), (11, 0xFFFF, 0)],
                playout_delay=145,
                cst2=(7, bytes([0b00000001, 0b00000010])),
            )
        )
        events = parse_rtcp_feedback(compound)
        self.assertEqual(len(events), 2)
        pli, feedback = events
        self.assertIsInstance(pli, PictureLossIndicator)
        self.assertEqual(pli.media_ssrc, media_ssrc)
        self.assertIsInstance(feedback, CastFeedback)
        self.assertEqual(feedback.media_ssrc, media_ssrc)
        self.assertEqual(feedback.checkpoint_frame_id, 10)
        self.assertEqual(feedback.losses, (LossEntry(11, 0, 2), LossEntry(11, 0xFFFF, 0)))
        self.assertEqual(feedback.playout_delay_ms, 145)
        self.assertEqual(feedback.feedback_count, 7)
        self.assertEqual(feedback.acks, (0, 9))
        self.assertEqual(feedback.ack_frame_ids, (12, 21))

    def test_feedback_without_cst2(self) -> None:
        data = make_cast_feedback(0xABCD, checkpoint=3, losses=[(4, 2, 0)])
        [feedback] = parse_rtcp_feedback(data)
        assert isinstance(feedback, CastFeedback)
        self.assertEqual(feedback.media_ssrc, 0xABCD)
        self.assertEqual(feedback.checkpoint_frame_id, 3)
        self.assertEqual(feedback.losses, (LossEntry(4, 2, 0),))
        self.assertEqual(feedback.acks, ())
        self.assertEqual(feedback.ack_frame_ids, ())

    def test_unknown_psfb_application_message_is_ignored(self) -> None:
        # FMT=15 but identifier is not CAST (e.g. a different APP feedback message).
        payload = struct.pack(">IIIBBH", 1, 2, int.from_bytes(b"REMB", "big"), 0, 0, 0)
        self.assertEqual(parse_rtcp_feedback(rtcp_packet(15, 206, payload)), [])

    def test_truncated_or_garbage_input(self) -> None:
        good = make_cast_feedback(0x10, 5, [(6, 0, 0)])
        self.assertEqual(parse_rtcp_feedback(good[:6]), [])
        self.assertEqual(parse_rtcp_feedback(good[:-8]), [])  # loss field cut off
        self.assertEqual(parse_rtcp_feedback(b"\x00\x01\x02\x03\x04\x05\x06\x07"), [])
        self.assertEqual(parse_rtcp_feedback(b""), [])

        # Loss count claims two fields but only one is present.
        payload = struct.pack(">IIIBBH", 1, 2, int.from_bytes(b"CAST", "big"), 0, 2, 150)
        payload += struct.pack(">BHB", 1, 0, 0)
        self.assertEqual(parse_rtcp_feedback(rtcp_packet(15, 206, payload)), [])

        # CST2 octet count exceeds the packet.
        payload = struct.pack(">IIIBBH", 1, 2, int.from_bytes(b"CAST", "big"), 0, 0, 150)
        payload += b"CST2\x01\x05\xff"
        payload += b"\x00"  # word-align
        self.assertEqual(parse_rtcp_feedback(rtcp_packet(15, 206, payload)), [])

        # A malformed sub-packet after a good one stops parsing but keeps earlier events.
        compound = good + b"\x80\xc8\x00\x10"
        self.assertEqual(parse_rtcp_feedback(compound), parse_rtcp_feedback(good))


class TransportLoopbackTests(unittest.TestCase):
    def test_send_frames_receive_feedback_and_pli(self) -> None:
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(2.0)
        host, port = receiver.getsockname()
        offer = make_offer()
        sender = CastStreamSender(offer, clock=lambda: (1_000_000_000, 1_700_000_000.0))
        transport = CastMediaTransport(host, port)
        transport.add_stream(sender)
        transport.start()
        try:
            self.assertTrue(sender.send_frame(b"keyframe", 1_000_000_000, True))

            datagrams: list[bytes] = []
            sender_addr = None
            while len(datagrams) < 2:
                data, sender_addr = receiver.recvfrom(65536)
                datagrams.append(data)
            assert sender_addr is not None
            self.assertEqual(sender_addr[1], transport.local_port)
            self.assertEqual(datagrams[0][1], 200)  # RTCP Sender Report first
            rtp = parse_rtp(datagrams[1])
            self.assertEqual(rtp["payload_type"], 96)
            self.assertEqual(
                FrameCipher(offer.key).decrypt(0, offer.iv_mask, rtp["payload"]), b"keyframe"
            )

            receiver.sendto(make_cast_feedback(offer.ssrc, checkpoint=0), sender_addr)
            deadline = time.monotonic() + 2.0
            while sender.checkpoint != 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(sender.checkpoint, 0)
            self.assertEqual(sender.in_flight, 0)

            receiver.sendto(make_pli(offer.ssrc), sender_addr)
            deadline = time.monotonic() + 2.0
            while sender.snapshot().pli_requests == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(sender.snapshot().pli_requests, 1)
            self.assertGreaterEqual(transport.feedback_packets, 1)
            self.assertGreaterEqual(transport.rtcp_packets, 2)
            self.assertIsNotNone(transport.last_feedback_at)

            # Feedback for an unknown SSRC is ignored without breaking the receiver thread.
            receiver.sendto(make_cast_feedback(0xDEADBEEF, checkpoint=0), sender_addr)
            receiver.sendto(make_pli(offer.ssrc), sender_addr)
            deadline = time.monotonic() + 2.0
            while sender.snapshot().pli_requests < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(sender.snapshot().pli_requests, 2)
        finally:
            transport.close()
            receiver.close()

    def test_audio_and_video_streams_share_transport_feedback_dispatch(self) -> None:
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(2.0)
        host, port = receiver.getsockname()
        offers = build_offers(
            include_audio=True, codecs=("h264",), rng=random.Random(11)
        )
        audio_offer, video_offer = offers
        self.assertEqual((audio_offer.kind, video_offer.kind), ("audio", "video"))
        clock = lambda: (1_000_000_000, 1_700_000_000.0)
        video_requests: list[bool] = []
        video = CastStreamSender(
            video_offer, clock=clock, on_keyframe_needed=lambda: video_requests.append(True)
        )
        audio = CastStreamSender(audio_offer, clock=clock)
        transport = CastMediaTransport(host, port)
        transport.add_stream(video)
        transport.add_stream(audio)
        transport.start()
        try:
            transport.send_reports()
            reports: dict[int, bytes] = {}
            while len(reports) < 2:
                data, _addr = receiver.recvfrom(65536)
                self.assertEqual(data[1], 200)
                reports[struct.unpack_from(">I", data, 4)[0]] = data
            self.assertEqual(set(reports), {audio_offer.ssrc, video_offer.ssrc})

            self.assertTrue(video.send_frame(b"video", 1_000_000_000, True))
            self.assertTrue(audio.send_frame(b"audio", 1_000_000_000, True))
            seen: dict[int, dict] = {}
            sender_addr = None
            while len(seen) < 2:
                data, sender_addr = receiver.recvfrom(65536)
                rtp = parse_rtp(data)
                seen[rtp["ssrc"]] = rtp
            assert sender_addr is not None
            self.assertEqual(seen[audio_offer.ssrc]["payload_type"], 127)
            self.assertEqual(seen[video_offer.ssrc]["payload_type"], 96)
            self.assertEqual(
                FrameCipher(audio_offer.key).decrypt(
                    0, audio_offer.iv_mask, seen[audio_offer.ssrc]["payload"]
                ),
                b"audio",
            )
            self.assertEqual(
                FrameCipher(video_offer.key).decrypt(
                    0, video_offer.iv_mask, seen[video_offer.ssrc]["payload"]
                ),
                b"video",
            )

            receiver.sendto(make_cast_feedback(audio_offer.ssrc, checkpoint=0), sender_addr)
            receiver.sendto(make_cast_feedback(video_offer.ssrc, checkpoint=0), sender_addr)
            receiver.sendto(make_pli(video_offer.ssrc), sender_addr)
            deadline = time.monotonic() + 2.0
            while (
                audio.checkpoint != 0
                or video.checkpoint != 0
                or video.snapshot().pli_requests == 0
            ) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(audio.checkpoint, 0)
            self.assertEqual(video.checkpoint, 0)
            self.assertEqual(audio.in_flight, 0)
            self.assertEqual(video.in_flight, 0)
            self.assertEqual(video_requests, [True])
            self.assertEqual(audio.snapshot().feedback_messages, 1)
            self.assertEqual(video.snapshot().feedback_messages, 1)
        finally:
            transport.close()
            receiver.close()

    def test_rejects_duplicate_ssrc(self) -> None:
        transport = CastMediaTransport("127.0.0.1", 9)
        try:
            offer = make_offer()
            sender = CastStreamSender(offer, clock=lambda: (0, 0.0))
            transport.add_stream(sender)
            with self.assertRaises(ValueError):
                transport.add_stream(sender)
        finally:
            transport.close()


if __name__ == "__main__":
    unittest.main()
