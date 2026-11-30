"""Exercise the production SMB driver against a disposable SMB2 file share."""
import configparser
import errno
import hashlib
import io
import logging
import multiprocessing
import os
import secrets
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

try:
    import smbclient
    from impacket.ntlm import compute_nthash
    from impacket.smbserver import SMBSERVER
    from smbprotocol.exceptions import LogonFailure, SMBOSError
except ImportError as exc:
    raise SystemExit("Install test dependencies in a separate venv: "
                     "python -m pip install -r tests/integration/requirements-smb.txt") from exc

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from service.storage.drivers import smb

for symbol, relative in ((smb.SmbDriver, "service/storage/drivers/smb.py"),
                         (smb.StorageDriver, "service/storage/drivers/base.py"),
                         (smb.fileFingerprint, "common/fileFingerprint.py")):
    if Path(sys.modules[symbol.__module__].__file__).resolve() != ROOT / relative:
        raise RuntimeError(f"Unexpected source for {symbol.__name__}")

_ORIGINAL_SMB_STAT = smb.SmbDriver._stat

HOST = "127.0.0.1"
SHARE = "FILES"
TARGET = "/batch/file.bin"


def serve(home, user, password, control):
    # No system accounts, default shares, RPC helpers or authentication logs.
    logging.disable(logging.CRITICAL)
    os.chdir(home.parent)
    config = configparser.ConfigParser(interpolation=None)
    config.read_dict({
        "global": {"server_name": "FIXTURE", "server_os": "TEST", "server_domain": "LOCAL",
                   "SMB2Support": "yes", "anonymous_logon": "no", "challenge": secrets.token_hex(8),
                   "credentials_file": "", "log_file": "None", "dump_hashes": "no"},
        SHARE: {"comment": "fixture", "share type": "0", "read only": "no", "path": str(home)},
    })
    with control, SMBSERVER((HOST, 0), config_parser=config) as peer:
        peer.daemon_threads = True
        peer.timeout = 0.1
        peer.processConfigFile()
        peer.addCredential(user, 0, "", compute_nthash(password).hex())
        control.send(peer.server_address[1])
        while not control.poll():
            peer.handle_request()


@contextmanager
def file_share():
    with tempfile.TemporaryDirectory(prefix="smb-loopback-") as tmp:
        home = Path(tmp).resolve() / "share"
        home.mkdir()
        user, password = "u" + secrets.token_hex(8), secrets.token_urlsafe(24)
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        peer = ctx.Process(target=serve, args=(home, user, password, child), daemon=True)
        with parent, child:
            peer.start()
            child.close()
            try:
                if not parent.poll(10):
                    raise TimeoutError("SMB loopback server did not start")
                config = dict(host=HOST, port=parent.recv(), share=SHARE, username=user, password=password)
                driver = smb.SmbDriver(config)
                try:
                    yield driver, home, config
                finally:
                    driver.close()
            finally:
                parent.close()  # EOF wakes the private server even on a failed assertion.
                peer.join(5)
                if peer.is_alive():
                    peer.kill()
                    peer.join(5)
                    raise RuntimeError("SMB loopback server did not stop")
                if peer.exitcode:
                    raise RuntimeError(f"SMB loopback server exited with code {peer.exitcode}")
                peer.close()


def files(home):
    return {path.relative_to(home).as_posix(): path.read_bytes() for path in home.rglob("*") if path.is_file()}


class SmbLoopbackTests(unittest.TestCase):
    def test_roundtrip_and_range(self):
        with file_share() as (driver, home, _):
            payload = hashlib.shake_256(b"smb fixture").digest(131077)
            for data in (payload, b"short\x00\xff"):
                driver.upload(TARGET, io.BytesIO(data), len(data))
                self.assertEqual(files(home), {TARGET.lstrip("/"): data})
                entry, = driver.list("/batch", details=True)
                self.assertEqual((entry["name"], entry["is_dir"], entry["size"]), ("file.bin", False, len(data)))
                self.assertEqual(driver.file_metadata(TARGET)["fingerprint"], entry["fingerprint"])
                restored = io.BytesIO()
                driver.download(TARGET, restored)
                self.assertEqual(restored.getvalue(), data)
                offset, length = (65533, 65536) if len(data) > 65536 else (2, 3)
                self.assertLess(offset + length, len(data))
                self.assertEqual(driver.read_range(TARGET, offset, length), data[offset:offset + length])
                self.assertEqual(driver.read_range(TARGET, offset, len(data) - offset), data[offset:])

    def test_short_upload_keeps_previous_file(self):
        with file_share() as (driver, home, _):
            (home / "batch").mkdir()
            (home / TARGET.lstrip("/")).write_bytes(b"old file")
            before = files(home)
            with self.assertRaisesRegex(OSError, "expected file size"):
                driver.upload(TARGET, io.BytesIO(b"partial"), 40)
            self.assertEqual(files(home), before)

    def test_staging_collision_keeps_both_files(self):
        with file_share() as (driver, home, _):
            target = home / TARGET.lstrip("/")
            target.parent.mkdir()
            target.write_bytes(b"previous target")
            stage = target.with_name(".taosync-fixture.part")
            stage.write_bytes(b"another upload")
            before = files(home)
            with patch.object(smb, "transfer_temp_name", return_value=stage.name):
                with self.assertRaises(OSError) as caught:
                    driver.upload(TARGET, io.BytesIO(b"new"), 3)
            self.assertEqual(caught.exception.errno, errno.EEXIST)
            self.assertEqual(files(home), before)

    def test_new_arrival_wins_over_staged_upload(self):
        with file_share() as (driver, home, _):
            target = home / TARGET.lstrip("/")

            def other_writer(_progress):
                with target.open("xb") as other:
                    other.write(b"concurrent writer")

            with self.assertRaises(OSError) as caught:
                driver.upload(TARGET, io.BytesIO(b"upload"), 6, progress=other_writer)
            self.assertEqual(caught.exception.errno, errno.EEXIST)
            self.assertEqual(files(home), {TARGET.lstrip("/"): b"concurrent writer"})

    def test_wrong_password_refuses_upload(self):
        with file_share() as (_, home, config):
            (home / "batch").mkdir()
            (home / TARGET.lstrip("/")).write_bytes(b"original")
            before = files(home)
            driver = smb.SmbDriver(dict(config, password=secrets.token_urlsafe(32)))
            try:
                with self.assertRaises(LogonFailure):
                    driver.upload(TARGET, io.BytesIO(b"new"), 3)
                self.assertEqual(files(home), before)
            finally:
                driver.close()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory(prefix="smb-test-cwd-") as cwd:
        old = Path.cwd()
        try:
            os.chdir(cwd)
            unittest.main(verbosity=2)
        finally:
            os.chdir(old)
