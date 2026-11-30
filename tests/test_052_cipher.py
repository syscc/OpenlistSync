"""Offline v1 backup wire compatibility, including a simulated pre-AESSIV runtime."""
import hashlib
import importlib.util
import io
import sys
import types
import unittest
from unittest.mock import patch

try:
    from cryptography.exceptions import InvalidTag
except ModuleNotFoundError as exc:
    if exc.name != "cryptography":
        raise
    raise unittest.SkipTest("cryptography extra unavailable") from exc

from service.storage import backupCipher as codec


class Cipher052Tests(unittest.TestCase):
    def test_rfc5297_appendix_a(self):
        vectors = [
            ("fffefdfcfbfaf9f8f7f6f5f4f3f2f1f0f0f1f2f3f4f5f6f7f8f9fafbfcfdfeff",
             ["101112131415161718191a1b1c1d1e1f2021222324252627"],
             "112233445566778899aabbccddee",
             "85632d07c6e8f37f950acd320a2ecc9340c02b9690c4dc04daef7f6afe5c"),
            ("7f7e7d7c7b7a79787776757473727170404142434445464748494a4b4c4d4e4f",
             ["00112233445566778899aabbccddeeffdeaddadadeaddadaffeeddccbbaa99887766554433221100",
              "102030405060708090a0", "09f911029d74e35bd84156c5635688c0"],
             "7468697320697320736f6d6520706c61696e7465787420746f20656e6372797074207573696e67205349562d414553",
             "7bdb6e3b432667eb06f4d14bff2fbd0fcb900f2fddbe404326601965c889bf17"
             "dba77ceb094fa663b7a3f748ba8af829ea64ad544a272e9c485b62a3fd5c0d"),
        ]
        for key, aad, plain, wire in vectors:
            cipher = codec._CompatAESSIV(bytes.fromhex(key))
            aad = [bytes.fromhex(item) for item in aad]
            plain, wire = bytes.fromhex(plain), bytes.fromhex(wire)
            self.assertEqual(cipher.encrypt(plain, aad), wire)
            self.assertEqual(cipher.decrypt(wire, aad), plain)

    @unittest.skipIf(codec.AESSIV is None, "native AESSIV is not installed")
    def test_native_and_fallback_interoperate(self):
        for size in (32, 48, 64):
            key = bytes(range(size))
            native, compat = codec.AESSIV(key), codec._CompatAESSIV(key)
            for length in (0, 1, 15, 16, 17, 200):
                data = bytes(range(length))
                for aad in (None, [], [b""], [b"name"], [b"one", b"two"]):
                    with self.subTest(size=size, length=length, aad=aad):
                        wire = compat.encrypt(data, aad)
                        self.assertEqual(native.decrypt(wire, aad), data)
                        self.assertEqual(compat.decrypt(native.encrypt(data, aad), aad), data)

    def test_fallback_rejects_unauthenticated_data(self):
        cipher = codec._CompatAESSIV(bytes(range(64)))
        wire = cipher.encrypt(b"archive", [b"one", b"two"])
        for damaged in (wire[:15], bytes([wire[0] ^ 1]) + wire[1:], wire[:-1] + bytes([wire[-1] ^ 1])):
            with self.assertRaises(InvalidTag):
                cipher.decrypt(damaged, [b"one", b"two"])
        with self.assertRaises(InvalidTag):
            cipher.decrypt(wire, [b"two", b"one"])
        with self.assertRaises(InvalidTag):
            codec._CompatAESSIV(bytes(reversed(range(64)))).decrypt(wire, [b"one", b"two"])

    def test_missing_aessiv_import_with_legacy_api_contracts(self):
        # Load a fresh codec without disturbing drivers or the native codec in this process.
        aead = types.ModuleType("cryptography.hazmat.primitives.ciphers.aead")
        aead.AESGCM = codec.AESGCM
        spec = importlib.util.spec_from_file_location("service.storage._legacy_cipher", codec.__file__)
        legacy = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {aead.__name__: aead}):
            spec.loader.exec_module(legacy)
        self.assertIsNone(legacy.AESSIV)

        def require_backend(primitive):
            def make(*args, backend, **kwargs):
                self.assertIsNotNone(backend)
                return primitive(*args, backend=backend, **kwargs)
            return make

        class BytesOnlyGCM:
            def __init__(inner, key):
                inner.aes = codec.AESGCM(key)

            def encrypt(inner, nonce, data, aad):
                self.assertTrue(all(isinstance(arg, bytes) for arg in (nonce, data, aad)))
                return inner.aes.encrypt(nonce, data, aad)

            def decrypt(inner, nonce, data, aad):
                self.assertTrue(all(isinstance(arg, bytes) for arg in (nonce, data, aad)))
                return inner.aes.decrypt(nonce, data, aad)

        legacy.HKDF, legacy.Scrypt = map(require_backend, (codec.HKDF, codec.Scrypt))
        legacy.AESGCM = BytesOnlyGCM
        old = legacy.BackupCipher("codec tests")
        current = codec.BackupCipher("codec tests")
        self.assertIsInstance(old._names, legacy._CompatAESSIV)
        if codec.AESSIV is not None:
            self.assertIsInstance(current._names, codec.AESSIV)
        name = "tsb-1-j7dfhi4icyrbhlvv7dzcurwhqe2w3h3l3znbhgwnvk6q"
        self.assertEqual(old.storage_name("example.txt"), (name, None))
        self.assertEqual(old.decode_name(name, False), "example.txt")
        long_name = "文" * 47
        physical, record = old.storage_name(long_name)
        self.assertEqual(current.storage_name(long_name), (physical, record))
        self.assertEqual(current.decode_record(physical, record), long_name)
        self.assertEqual(old.decode_record(physical, record), long_name)
        # Recompute even the public sidecar hash: the SIV tag must still reject this.
        changed = record[:-1] + bytes([record[-1] ^ 1])
        with self.assertRaises(legacy.BackupNamespaceError):
            old.decode_record("tsb-2-" + hashlib.sha256(changed).hexdigest(), changed)

        salt = bytes(range(32))
        for payload, answer in [(b"", "86f5dabed0d9087ce3c75732cecebcf7"),
                                (b"abc", "f47a3298f08090a4a547e7de21952dc4a20b91"),
                                (b"x" * 65537, None)]:
            with patch.object(legacy.os, "urandom", return_value=salt):
                wire = b"".join(iter(old.encrypt_reader(io.BytesIO(payload)).read, b""))
            if answer:
                self.assertEqual(wire, b"TSBK\x01" + salt + bytes.fromhex(answer))
            old.authenticate_prefix(bytearray(wire[:legacy.OWNERSHIP_PREFIX_SIZE]))
            for cipher in (old, current):
                target = io.BytesIO()
                writer = cipher.decrypt_writer(target)
                writer.write(wire)
                writer.finish()
                self.assertEqual(target.getvalue(), payload)
            damaged = wire[:-1] + bytes([wire[-1] ^ 1])
            writer = old.decrypt_writer(io.BytesIO())
            writer.write(damaged)
            with self.assertRaises(legacy.InvalidBackupData):
                writer.finish()
