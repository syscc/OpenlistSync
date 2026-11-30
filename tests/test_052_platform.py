"""Offline checks of the workflow shell and spec; no real APK, keystore or build."""
import base64
import hashlib
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import yaml


ROOT = Path(__file__).resolve().parents[1]
JOBS = yaml.safe_load((ROOT / '.github/workflows/build.yml').read_text())['jobs']


def step(job, name):
    return next(s['run'] for s in JOBS[job]['steps'] if s.get('name') == name)


class StaticxTests(unittest.TestCase):
    def test_only_staticx_explicitly_collects_tzdata(self):
        script = step('build-staticx', '在Docker中进行静态打包')
        self.assertIn('-e OPENLISTSYNC_STATICX=1', script)
        self.assertIn('"tzdata==2026.3"', script)
        hooks = MagicMock()
        hooks.collect_all.side_effect = lambda name: ([(name, name)], [], [name])
        hooks.collect_submodules.return_value = []
        hooks.copy_metadata.return_value = []
        spec = (ROOT / 'openlistsync.spec').read_text()
        for enabled in ('0', '1'):
            analysis = MagicMock()
            with patch.dict(os.environ, OPENLISTSYNC_STATICX=enabled), patch.dict(sys.modules, {
                'PyInstaller.utils.hooks': hooks,
            }):
                exec(compile(spec, 'openlistsync.spec', 'exec'),
                     {'Analysis': analysis, 'EXE': MagicMock(), 'PYZ': MagicMock()})
            args = analysis.call_args.kwargs
            self.assertEqual(('tzdata', 'tzdata') in args['datas'], enabled == '1')
            self.assertEqual('tzdata' in args['hiddenimports'], enabled == '1')


@unittest.skipUnless(os.name == 'posix', 'tests GitHub Ubuntu shell steps')
class AndroidSigningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='ols-sign-fixture-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(PATH=os.defpath, HOME=tmp.name, RUNNER_TEMP=tmp.name,
                        VERSION='fixture', GITHUB_OUTPUT=str(self.root / 'outputs'),
                        GITHUB_ENV=str(self.root / 'environment'), ANDROID_HOME=tmp.name,
                        GITHUB_STEP_SUMMARY=str(self.root / 'summary'),
                        BUILDOZER_SPEC=str(ROOT / 'buildozer.spec'),
                        APP_NAME='fixture', EXPECTED_SHA256='')

    def run_step(self, name, prefix='', **env):
        return subprocess.run(['bash', '-c', prefix + step('build-android', name)],
                              cwd=self.root, env=dict(self.env, **env), capture_output=True)

    def test_fixed_secret_is_optional_but_malformed_input_is_rejected(self):
        # No subprocess may fall back to the host keytool in these synthetic tests.
        for version, secret, ok in [('v0.4.0', '', True), ('v0.4.1', '', True),
                                    ('fixture-dev', '', True), ('v0.4.0', '!', False),
                                    ('v0.4.0', base64.b64encode(b'bad keystore').decode(), False)]:
            with self.subTest(version=version, secret=secret):
                proc = self.run_step('准备Android签名密钥', 'keytool() { return 1; }\n',
                                     VERSION=version, ANDROID_DEBUG_KEYSTORE_BASE64=secret)
                self.assertEqual(proc.returncode == 0, ok, proc.stderr)

    def test_private_key_directory_and_cleanup_scope(self):
        previous = self.root / '.android' / 'debug.keystore'
        previous.parent.mkdir()
        previous.write_bytes(b'old fixture, not a keystore')
        fixture = b'new fixture, not a keystore'
        proc = self.run_step('准备Android签名密钥', 'keytool() { printf fixture-cert; }\n',
                             ANDROID_DEBUG_KEYSTORE_BASE64=base64.b64encode(fixture).decode())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        outputs = dict(line.split('=', 1) for line in (self.root / 'outputs').read_text().splitlines())
        key_dir = Path(outputs['key_dir'])
        self.assertEqual(key_dir.parent, self.root)
        self.assertEqual((self.root / 'environment').read_text().strip(), 'ANDROID_USER_HOME=' + str(key_dir))
        key = key_dir / 'debug.keystore'
        self.assertEqual(key.read_bytes(), fixture)
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(outputs['cert_sha256'], hashlib.sha256(b'fixture-cert').hexdigest())
        self.assertEqual(self.run_step('清理本次Android临时签名密钥', KEY_DIR=str(key_dir)).returncode, 0)
        self.assertFalse(key.exists())
        self.assertEqual(previous.read_bytes(), b'old fixture, not a keystore')

    def test_verify_precedes_accepting_apk(self):
        apk = self.root / 'bin' / 'fixture.apk'
        apk.parent.mkdir()
        apk.write_bytes(b'not an APK')
        verifier = self.root / 'build-tools' / '34' / 'apksigner'
        verifier.parent.mkdir(parents=True)
        verifier.write_text('#!/bin/sh\ntest "$*" = "verify --verbose --print-certs --print-certs-pem bin/fixture.apk" || exit 2\n'
                            'printf "%s\\n" "$REPORT"\nexit "$STATUS"\n')
        verifier.chmod(0o700)
        aapt = verifier.parent / 'aapt'
        aapt.write_text('''#!/bin/sh
test "$*" = "dump badging bin/fixture.apk" || exit 2
echo "package: name='com.github.openlistsync' versionName='fixture'"
arch=arm
echo "native-code: '${arch}64-v8a' '${arch}eabi-v7a'"
''')
        aapt.chmod(0o700)
        pem = subprocess.check_output([
            'openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
            '-subj', '/CN=fixture', '-keyout', os.devnull,
        ], text=True, stderr=subprocess.DEVNULL).strip()
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
        count = 'Number of signers: 1\n'
        report = count + 'V2 Signer: certificate SHA-256 digest: ' + digest + '\n' + pem
        for expected, output, code, ok in [
            ('', report, '0', True), (digest.upper(), report, '0', True),
            (digest, report.replace('V2 Signer:', 'Signer #1'), '0', True),
            ('', '', '0', False), ('', pem, '0', False), ('', count + digest, '0', False),
            ('', count + '-----BEGIN CERTIFICATE-----\ninvalid\n-----END CERTIFICATE-----', '0', False),
            ('', report + '\n' + pem, '0', False), ('', report.replace(count, 'Number of signers: 2\n'), '0', False),
            ('', report, '1', False), (digest, report, '1', False), ('0' * 64, report, '0', False),
        ]:
            with self.subTest(expected=expected, output=output, code=code):
                proc = self.run_step('整理Android产物', 'sha256sum() { shasum -a 256 "$@"; }\n',
                                     EXPECTED_SHA256=expected, REPORT=output, STATUS=code)
                self.assertEqual(proc.returncode == 0, ok, proc.stderr)
                dist = self.root / 'dist' / 'fixture-fixture-android-debug.apk'
                self.assertEqual(dist.exists(), ok)
                if ok:
                    self.assertEqual(dist.read_bytes(), apk.read_bytes())
                    dist.unlink()
