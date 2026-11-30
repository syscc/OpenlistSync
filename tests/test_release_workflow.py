"""Offline structural checks for version-specific GitHub Release workflow policy."""
import ast
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / '.github/workflows/build.yml').read_text())
JOBS = WORKFLOW['jobs']
REQUIRED_JOBS = (
    'get-version', 'build-frontend', 'build-windows', 'build-darwin',
    'build-docker', 'merge-docker', 'build-staticx',
)
ALL_JOBS = REQUIRED_JOBS + ('build-android',)


def condition(expression, version, results=None):
    """Evaluate only the predicates and boolean operators used by these YAML gates."""
    values = {'needs.get-version.outputs.VERSION': version, 'env.VERSION': version}
    values.update({f'needs.{job}.result': value for job, value in (results or {}).items()})
    text = expression.removeprefix('${{').removesuffix('}}').strip().replace('always()', 'True')
    text = text.replace("!contains(needs.get-version.outputs.VERSION, 'dev')", str('dev' not in version.lower()))

    def compare(match):
        name, op, value = match.groups()
        equal = values[name].lower() == value.lower()
        return str(equal if op == '==' else not equal)

    def boolean(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.BoolOp):
            terms = [boolean(term) for term in node.values]
            return {ast.And: all, ast.Or: any}[type(node.op)](terms)
        raise AssertionError(f'Unsupported workflow predicate: {ast.dump(node)}')

    text = re.sub(r"([\w.-]+)\s*(==|!=)\s*'([^']*)'", compare, text)
    text = re.sub(r'\b(true|false)\b', lambda m: m.group().title(), text)
    return boolean(ast.parse(text.replace('&&', ' and ').replace('||', ' or '), mode='eval').body)


def android_job_result(version):
    return 'success' if condition(JOBS['build-android']['if'], version) else 'skipped'


def release_condition(version, results):
    return condition(JOBS['create-release']['if'], version, results)


def apk_check_enabled(version):
    check = next(step for step in JOBS['create-release']['steps'] if step.get('name') == '检查Android发布产物')
    return condition(check['if'], version)


class ReleaseWorkflowTests(unittest.TestCase):
    def test_android_result_truth_table(self):
        self.assertEqual('skipped', android_job_result('v0.4.0'))
        for version in ('v0.4.1', 'v1.0.0', 'v0.5.0-rc1'):
            with self.subTest(version=version):
                self.assertEqual('success', android_job_result(version))

    def test_release_requires_every_required_job_and_expected_android_result(self):
        for version, android_result in (
            ('v0.4.0', 'skipped'),
            ('v0.4.1', 'success'),
        ):
            with self.subTest(version=version, case='all successful/expected Android'):
                results = {job: 'success' for job in ALL_JOBS}
                results['build-android'] = android_result
                self.assertTrue(release_condition(version, results))

            for failed_job in REQUIRED_JOBS:
                with self.subTest(version=version, failed_job=failed_job):
                    results = {job: 'success' for job in ALL_JOBS}
                    results['build-android'] = android_result
                    results[failed_job] = 'failure'
                    self.assertFalse(release_condition(version, results))

            for skipped_job in REQUIRED_JOBS:
                with self.subTest(version=version, skipped_job=skipped_job):
                    results = {job: 'success' for job in ALL_JOBS}
                    results['build-android'] = android_result
                    results[skipped_job] = 'skipped'
                    self.assertFalse(release_condition(version, results))

        # v0.4.0 must not accept an Android artifact-producing success.
        results = {job: 'success' for job in ALL_JOBS}
        results['build-android'] = 'success'
        self.assertFalse(release_condition('v0.4.0', results))

        # Non-v0.4.0 versions must not release if Android was skipped or failed.
        for android_result in ('skipped', 'failure'):
            with self.subTest(android_result=android_result):
                results = {job: 'success' for job in ALL_JOBS}
                results['build-android'] = android_result
                self.assertFalse(release_condition('v0.4.1', results))

        # Dev versions are excluded even if every job result otherwise qualifies.
        results = {job: 'success' for job in ALL_JOBS}
        self.assertFalse(release_condition('v0.4.1-dev', results))

    def test_release_dependencies_and_apk_check(self):
        release = JOBS['create-release']
        self.assertEqual(set(release['needs']), set(ALL_JOBS))
        # Without a status function Actions implicitly adds success() and skips v0.4.0.
        self.assertIn('always()', release['if'])
        self.assertFalse(apk_check_enabled('v0.4.0'))
        for version in ('v0.4.1', 'v1.0.0'):
            with self.subTest(apk_version=version):
                self.assertTrue(apk_check_enabled(version))

    def test_android_non_dev_signing_secret_and_apk_signature_gate_remain(self):
        steps = JOBS['build-android']['steps']
        signing = next(step for step in steps
                       if step.get('name') == '准备Android签名密钥')
        signing_script = signing['run']
        self.assertEqual(
            '${{ secrets.ANDROID_DEBUG_KEYSTORE_BASE64 }}',
            signing['env']['ANDROID_DEBUG_KEYSTORE_BASE64'],
        )
        self.assertIn('elif [[ "$VERSION" != *dev* ]]; then', signing_script)
        self.assertIn('ANDROID_DEBUG_KEYSTORE_BASE64', signing_script)
        self.assertIn('exit 1', signing_script)

        artifact_step = next(step for step in steps
                             if step.get('name') == '整理Android产物')
        signature_script = artifact_step['run']
        self.assertIn('verify --print-certs', signature_script)
        self.assertIn('EXPECTED_SHA256', signature_script)
        self.assertIn('证书指纹未通过校验', signature_script)

    @unittest.skipUnless(os.name == 'posix', 'workflow version step uses Bash')
    def test_docker_push_keeps_all_version_txt_tags(self):
        script = next(step['run'] for step in JOBS['get-version']['steps']
                      if step.get('id') == 'getVersion')
        self.assertIn('for version in "${versionList[@]}"', script)
        self.assertIn('tagList+="-t $DOCKER_USER/$DOCKER_NAME:$version "', script)
        self.assertIn('docker buildx imagetools create ${{ env.TAG_LIST }}',
                      next(step['run'] for step in JOBS['merge-docker']['steps']
                           if step.get('name') == '创建清单并推送'))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'output'
            for version in ('v0.4.0', 'v0.4.1'):
                (Path(tmp) / 'version.txt').write_text(f'{version},latest\n')
                output.write_text('')
                env = dict(WORKFLOW['env'], PATH=os.defpath, GITHUB_OUTPUT=str(output))
                subprocess.run(['bash', '-eu', '-c', script], cwd=tmp, env=env, check=True)
                values = dict(line.split('=', 1) for line in output.read_text().splitlines())
                self.assertEqual(values['VERSION'], version)
                self.assertEqual(values['TAG_LIST'].split(),
                                 ['-t', f'syscc/openlistsync:{version}', '-t', 'syscc/openlistsync:latest'])

    @unittest.skipUnless(os.name == 'posix', 'Linux artifact step uses Bash')
    def test_archive_uses_pushed_platform_digest_not_local_imageid(self):
        steps = JOBS['build-docker']['steps']
        build = next(s for s in steps if s.get('id') == 'build-image')
        extract = next(s for s in steps if s.get('name') == '从镜像中提取可执行文件')
        self.assertIn('push-by-digest=true', build['with']['outputs'])
        self.assertEqual(extract['env']['IMAGE_DIGEST'],
                         '${{ needs.get-version.outputs.REUSE_DIGEST || steps.build-image.outputs.digest }}')
        self.assertEqual(extract['env']['TARGET_PLATFORM'], '${{ matrix.platform }}')
        digest = 'sha256:' + 'a' * 64
        env = dict(WORKFLOW['env'], PATH=os.defpath, TARGET_PLATFORM='linux/386', PLATFORM_PAIR='linux-386',
                   VERSION='fixture', IMAGE_DIGEST=digest, REF=f'syscc/openlistsync@{digest}', COPYFILE_DISABLE='1')
        stub = '''docker() {
            case "$*" in
                "pull --platform $TARGET_PLATFORM $REF") touch pulled ;;
                "create --platform $TARGET_PLATFORM $REF /bin/true") test -f pulled || return 1; echo cid ;;
                "cp cid:/app/$APP_NAME $APP_NAME") cp -p fixture "$APP_NAME" ;;
                "rm -v cid") touch cleaned ;;
                *) return 1 ;;
            esac
        }
        '''
        for payload, mode, ok in ((b'fixture', 0o700, True), (b'', 0o700, False), (b'fixture', 0o600, False)):
            with self.subTest(payload=payload, mode=mode), tempfile.TemporaryDirectory() as tmp:
                fixture = Path(tmp) / 'fixture'
                fixture.write_bytes(payload)
                fixture.chmod(mode)
                proc = subprocess.run(['bash', '-eu', '-c', stub + extract['run']], cwd=tmp, env=env, capture_output=True)
                self.assertEqual(proc.returncode == 0, ok, proc.stderr)
                self.assertTrue((Path(tmp) / 'cleaned').is_file())
                archive = Path(tmp) / 'openlistsync-fixture-linux-386.tar.gz'
                self.assertEqual(archive.is_file(), ok)
                if ok:
                    with tarfile.open(archive) as packed:
                        self.assertEqual(packed.getnames(), ['openlistsync'])
                        self.assertEqual(packed.extractfile('openlistsync').read(), payload)

    def test_recovery_checks_published_source_and_never_pushes_an_image_or_manifest(self):
        reuse, normal = '${{ inputs.reuse_v040_image }}', '${{ !inputs.reuse_v040_image }}'
        version = JOBS['get-version']
        proof = next(s for s in version['steps'] if s.get('id') == 'reuse')
        self.assertEqual(proof['if'], reuse)
        self.assertEqual(version['outputs']['REUSE_DIGEST'], '${{ steps.reuse.outputs.digest }}')
        self.assertIn('git diff --quiet "$PUBLISHED_SOURCE" "$GITHUB_SHA"', proof['run'])
        self.assertIn("'v0.4.0,latest'", proof['run'])
        build = next(s for s in JOBS['build-docker']['steps'] if s.get('id') == 'build-image')
        merge = {s['name']: s for s in JOBS['merge-docker']['steps']}
        self.assertEqual(build['if'], normal)
        self.assertEqual(merge['创建清单并推送']['if'], normal)
        verify = merge['验证既有清单（只读）']
        self.assertEqual(verify['if'], reuse)
        self.assertEqual(verify['env']['EXPECTED_DIGEST'], '${{ needs.get-version.outputs.REUSE_DIGEST }}')
        self.assertEqual(verify['shell'], 'python')
        self.assertIn("for tag in ('v0.4.0', 'latest')", verify['run'])


if __name__ == '__main__':
    unittest.main()
