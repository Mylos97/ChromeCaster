"""Payload encryption and timestamps for Cast Streaming media packets."""

from __future__ import annotations

import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

NTP_UNIX_EPOCH_OFFSET = 2_208_988_800

# Cast Streaming encrypts each frame independently with AES-128-CTR. The 16-byte nonce is
# 8 zero bytes, the 32-bit frame id (big-endian) and 4 zero bytes; the per-frame IV is
# that nonce XORed with the 16-byte aesIvMask that was sent in the OFFER.
_NONCE_PREFIX_SUFFIX = b"\x00" * 8
_NONCE_TRAILER = b"\x00" * 4


class FrameCipher:
    """AES-128-CTR with Cast Streaming's per-frame nonce construction."""

    def __init__(self, key: bytes) -> None:
        if len(key) != 16:
            raise ValueError("frame cipher key must be 16 bytes")
        self._key = bytes(key)

    def frame_iv(self, frame_id: int, iv_mask: bytes) -> bytes:
        """IV for ``frame_id``: (frame id nonce) XOR ``iv_mask``."""
        if len(iv_mask) != 16:
            raise ValueError("iv mask must be 16 bytes")
        nonce = _NONCE_PREFIX_SUFFIX + struct.pack(">I", frame_id & 0xFFFFFFFF) + _NONCE_TRAILER
        return bytes(a ^ b for a, b in zip(nonce, iv_mask))

    def encrypt(self, frame_id: int, iv_mask: bytes, data: bytes) -> bytes:
        iv = self.frame_iv(frame_id, iv_mask)
        encryptor = Cipher(algorithms.AES(self._key), modes.CTR(iv)).encryptor()
        return encryptor.update(data) + encryptor.finalize()

    def decrypt(self, frame_id: int, iv_mask: bytes, data: bytes) -> bytes:
        iv = self.frame_iv(frame_id, iv_mask)
        decryptor = Cipher(algorithms.AES(self._key), modes.CTR(iv)).decryptor()
        return decryptor.update(data) + decryptor.finalize()


def ntp_timestamp(unix_seconds: float) -> int:
    """Convert a Unix timestamp to a 64-bit NTP timestamp (seconds since 1900, 32-bit fraction)."""
    seconds = int(unix_seconds)
    fraction = int((unix_seconds - seconds) * (1 << 32)) & 0xFFFFFFFF
    return (((seconds + NTP_UNIX_EPOCH_OFFSET) & 0xFFFFFFFF) << 32) | fraction
