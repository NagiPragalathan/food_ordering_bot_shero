"""The receiving side of a browser push, as a browser does it (RFC 8291):
shared by the push tests."""

from __future__ import annotations

import json
import os
import struct

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.services import push

FCM = "https://fcm.googleapis.com/fcm/send/abc-123"


class Browser:
    def __init__(self, endpoint: str = FCM):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.point = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self.auth = os.urandom(16)
        self.endpoint = endpoint

    def subscription(self) -> dict:
        return {"endpoint": self.endpoint,
                "keys": {"p256dh": push.b64(self.point), "auth": push.b64(self.auth)}}

    def open(self, body: bytes) -> dict:
        salt, (size, id_len) = body[:16], struct.unpack("!IB", body[16:21])
        sender_point = body[21:21 + id_len]
        sender = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender_point)
        shared = self.key.exchange(ec.ECDH(), sender)
        ikm = HKDF(algorithm=hashes.SHA256(), length=32, salt=self.auth,
                   info=b"WebPush: info\x00" + self.point + sender_point).derive(shared)
        key = HKDF(algorithm=hashes.SHA256(), length=16, salt=salt,
                   info=b"Content-Encoding: aes128gcm\x00").derive(ikm)
        nonce = HKDF(algorithm=hashes.SHA256(), length=12, salt=salt,
                     info=b"Content-Encoding: nonce\x00").derive(ikm)
        plain = AESGCM(key).decrypt(nonce, body[21 + id_len:], None)
        assert size == 4096 and plain.endswith(b"\x02")
        return json.loads(plain[:-1])
