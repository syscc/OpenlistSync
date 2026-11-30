"""Standalone FTP/explicit FTPS interoperability tests using disposable loopback servers."""
import io
import logging
import os
import secrets
import ssl
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

try:
    import trustme
    from OpenSSL import SSL
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler, TLS_FTPHandler
    from pyftpdlib.ioloop import IOLoop
    from pyftpdlib.servers import FTPServer
except ImportError as exc:
    raise SystemExit(f"Missing FTP integration dependency ({exc}). Install in the test venv: "
                     "python -m pip install -r tests/integration/requirements-ftp.txt") from exc

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from service.storage.drivers import ftp

for symbol, relative in ((ftp.FtpDriver, "service/storage/drivers/ftp.py"),
                         (ftp.StorageDriver, "service/storage/drivers/base.py"),
                         (ftp.fileFingerprint, "common/fileFingerprint.py")):
    source = Path(sys.modules[symbol.__module__].__file__).resolve()
    if source != ROOT / relative:
        raise RuntimeError(f"Wrong source for {symbol.__name__}: {source} (expected {ROOT / relative})")

HOST = "127.0.0.1"
TARGET = "outer/nested/payload.bin"


@contextmanager
def loopback(tls=False, trusted=True, cert_host=HOST):
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ftp-loopback-")))
        home = work / "home"
        home.mkdir()
        commands = set()

        class Handler(TLS_FTPHandler if tls else FTPHandler):
            def pre_process_command(self, line, cmd, arg):
                # Observe receipt, including rejected commands, without retaining credentials or paths.
                if cmd in ("USER", "PASS", "MLSD", "STOR", "RETR", "AUTH", "PROT"):
                    commands.add(f"{cmd} {arg.upper()}" if cmd in ("AUTH", "PROT") else cmd)
                return super().pre_process_command(line, cmd, arg)

        user, password = secrets.token_hex(12), secrets.token_urlsafe(24)
        Handler.authorizer = DummyAuthorizer()
        Handler.authorizer.add_user(user, password, str(home), perm="elradfmw")
        if tls:
            issuer = trustme.CA()
            Handler.tls_control_required = Handler.tls_data_required = True
            Handler.ssl_context = SSL.Context(SSL.TLS_SERVER_METHOD)
            issuer.issue_cert(cert_host).configure_cert(Handler.ssl_context)
            trust_anchor = issuer if trusted else trustme.CA()

            # Some LibreSSL builds ignore SSL_CERT_FILE. Change only the source of
            # default roots; the driver still creates its own verifying SSLContext.
            def load_test_roots(context, purpose=ssl.Purpose.SERVER_AUTH):
                trust_anchor.configure_trust(context)

            stack.enter_context(patch.object(ssl.SSLContext, "load_default_certs", load_test_roots))

        server = stack.enter_context(FTPServer((HOST, 0), Handler, ioloop=IOLoop.factory()))
        driver = ftp.FtpDriver(dict(host=HOST, port=server.address[1], username=user,
                                    password=password, tls=tls, passive=True, timeout=5))
        stop, errors = threading.Event(), []

        def serve():
            try:
                while not stop.is_set():
                    server.ioloop.loop(timeout=0.05, blocking=False)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=serve, name="ftp-loopback", daemon=True)
        worker.start()
        try:
            yield driver, home, commands
        finally:
            stop.set()
            worker.join(timeout=5)
            if worker.is_alive():
                raise RuntimeError("loopback server did not stop")
            if errors:
                raise RuntimeError("loopback server failed") from errors[0]


def tree(home):
    return {p.relative_to(home).as_posix(): None if p.is_dir() else p.read_bytes()
            for p in home.rglob("*")}


class FtpLoopbackTests(unittest.TestCase):
    def round_trip(self, tls):
        with loopback(tls=tls) as (driver, home, commands):
            for data in (bytes(range(256)) * 257 + b"\x00", b"\xff\x00short\r\n"):
                driver.upload(TARGET, io.BytesIO(data), size=len(data))
                self.assertEqual(tree(home), {"outer": None, "outer/nested": None, TARGET: data})
                dest = io.BytesIO()
                driver.download(TARGET, dest)
                self.assertEqual(dest.getvalue(), data)

                self.assertEqual(driver.list("outer"), [{"name": "nested", "is_dir": True, "size": None}])
                entry, = driver.list("outer/nested", details=True)
                self.assertEqual((entry["name"], entry["is_dir"], entry["size"]), ("payload.bin", False, len(data)))
                self.assertEqual(entry["modified_at"], int((home / TARGET).stat().st_mtime))
                self.assertTrue(entry["fingerprint"])
                self.assertEqual(driver.file_metadata(TARGET), entry)

            self.assertTrue({"USER", "PASS", "MLSD", "RETR", "STOR"} <= commands, commands)
            if tls:
                self.assertTrue({"AUTH TLS", "PROT P"} <= commands, commands)
            before = tree(home)
            with self.assertRaisesRegex(OSError, "expected file size"):
                driver.upload(TARGET, io.BytesIO(b"partial"), size=20)
            self.assertEqual(tree(home), before)

    def test_plain_ftp(self):
        self.round_trip(tls=False)

    def test_explicit_ftps(self):
        self.round_trip(tls=True)

    def assert_tls_refused(self, **identity):
        with loopback(tls=True, **identity) as (driver, home, commands):
            target = home / TARGET
            target.parent.mkdir(parents=True)
            target.write_bytes(b"keep this file")
            before = tree(home)
            with self.assertRaises(ssl.SSLCertVerificationError):
                driver.upload(TARGET, io.BytesIO(b"replace"), size=7)
            self.assertIn("AUTH TLS", commands)
            self.assertTrue(commands.isdisjoint({"USER", "PASS", "STOR"}), commands)
            self.assertEqual(tree(home), before)

    def test_untrusted_ftps_refuses_upload(self):
        self.assert_tls_refused(trusted=False)

    def test_trusted_ftps_with_wrong_hostname_refuses_upload(self):
        self.assert_tls_refused(cert_host="other.invalid")


if __name__ == "__main__":
    logging.getLogger("pyftpdlib").disabled = True
    old_cwd = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="ftp-test-cwd-") as cwd:
        try:
            os.chdir(cwd)
            unittest.main(verbosity=2)
        finally:
            os.chdir(old_cwd)
