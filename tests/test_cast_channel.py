import struct
import unittest

from chromecaster.cast_channel import (
    NS_RECEIVER,
    decode_cast_message,
    decode_varint,
    encode_cast_message,
    encode_varint,
)


def _len_delimited(field_number: int, data: bytes) -> bytes:
    return encode_varint(field_number << 3 | 2) + encode_varint(len(data)) + data


class VarintTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        for value in (0, 1, 127, 128, 300, 16_383, 16_384, 2**32 - 1, 2**63 - 1):
            encoded = encode_varint(value)
            decoded, pos = decode_varint(encoded)
            self.assertEqual(decoded, value)
            self.assertEqual(pos, len(encoded))

    def test_known_encoding(self) -> None:
        self.assertEqual(encode_varint(300), b"\xac\x02")

    def test_truncated_raises(self) -> None:
        with self.assertRaises(ValueError):
            decode_varint(b"\x80")

    def test_negative_rejected(self) -> None:
        with self.assertRaises(ValueError):
            encode_varint(-1)


class CastMessageTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        payload = {
            "type": "OFFER",
            "seqNum": 42,
            "offer": {"castMode": "mirroring", "supportedStreams": [{"index": 0}]},
        }
        frame = encode_cast_message("sender-0", "receiver-0", NS_RECEIVER, payload)
        size = struct.unpack(">I", frame[:4])[0]
        self.assertEqual(size, len(frame) - 4)

        message = decode_cast_message(frame[4:])
        self.assertEqual(message.source_id, "sender-0")
        self.assertEqual(message.destination_id, "receiver-0")
        self.assertEqual(message.namespace, NS_RECEIVER)
        self.assertEqual(message.payload, payload)
        self.assertEqual(message.type, "OFFER")
        self.assertIsNone(message.payload_binary)

    def test_unicode_payload(self) -> None:
        payload = {"type": "TEST", "title": "Wohnzimmer 📺 – ünïcode"}
        frame = encode_cast_message("a", "b", "urn:test", payload)
        self.assertEqual(decode_cast_message(frame[4:]).payload, payload)

    def test_skips_unknown_fields_and_reads_binary_payload(self) -> None:
        body = (
            b"\x08\x00"
            + _len_delimited(2, b"src-1")
            + _len_delimited(3, b"dst-1")
            + _len_delimited(4, b"urn:x-cast:com.example")
            + b"\x28\x01"  # payload_type = BINARY
            + b"\x4d\x01\x02\x03\x04"  # unknown fixed32 field 9
            + b"\x51" + b"\x00" * 8  # unknown fixed64 field 10
            + _len_delimited(7, b"\x00\x01\xfe\xff")
        )
        message = decode_cast_message(body)
        self.assertEqual(message.source_id, "src-1")
        self.assertEqual(message.destination_id, "dst-1")
        self.assertEqual(message.namespace, "urn:x-cast:com.example")
        self.assertEqual(message.payload, {})
        self.assertEqual(message.payload_binary, b"\x00\x01\xfe\xff")
        self.assertIsNone(message.type)

    def test_invalid_json_payload_is_empty(self) -> None:
        body = (
            b"\x08\x00"
            + _len_delimited(2, b"s")
            + _len_delimited(3, b"d")
            + _len_delimited(4, b"urn:test")
            + b"\x28\x00"
            + _len_delimited(6, b"not json")
        )
        self.assertEqual(decode_cast_message(body).payload, {})

    def test_malformed_protobuf_raises(self) -> None:
        with self.assertRaises(ValueError):
            decode_cast_message(b"\x12\x10abc")  # length-delimited field claims 16 bytes, has 3


if __name__ == "__main__":
    unittest.main()
