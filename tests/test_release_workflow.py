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
ALL_JOBS = ('get-version', 'build-frontend', 'build-windows', 'build-darwin',
            'build-docker', 'merge-docker', 'build-staticx', 'build-android')
PUBLISHED_SHA = '8c65ee372d76d02adebc6d15ca6c19902db50275'


def condition(expression, version, results=None, *, apk_only=False, reuse=False, event='push'):
    """Evaluate only the predicates and boolean operators used by these YAML gates."""
    values = {'needs.get-version.outputs.VERSION': version, 'env.VERSION': version,
              'github.event_name': event, 'github.ref': 'refs/heads/main'}
    values.update({f'needs.{job}.result': value for job, value in (results or {}).items()})
    text = expression.removeprefix('${{').removesuffix('}}').strip().replace('always()', 'True')
    text = text.replace("!contains(needs.get-version.outputs.VERSION, 'dev')", str('dev' not in version.lower()))
    for key, value in [('inputs.v040_apk_only', apk_only), ('inputs.reuse_v040_image', reuse)]:
        text = text.replace('!' + key, str(not value)).replace(key, str(value))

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
    return condition(check.get('if', 'true'), version)


class ReleaseWorkflowTests(unittest.TestCase):
    def test_android_result_truth_table(self):
        for version in ('v0.4.0', 'v0.4.1', 'v1.0.0', 'v0.5.0-rc1'):
            with self.subTest(version=version):
                self.assertEqual('success', android_job_result(version))

    def test_release_requires_every_required_job_and_expected_android_result(self):
        results = {job: 'success' for job in ALL_JOBS}
        for version in ('v0.4.0', 'v0.4.1'):
            self.assertTrue(release_condition(version, results))
            for job in ALL_JOBS:
                for result in ('failure', 'skipped', 'cancelled'):
                    with self.subTest(version=version, job=job, result=result):
                        self.assertFalse(release_condition(version, {**results, job: result}))
        self.assertFalse(release_condition('v0.4.1-dev', results))

    def test_release_dependencies_and_apk_check(self):
        release = JOBS['create-release']
        self.assertEqual(set(release['needs']), set(ALL_JOBS))
        check = next(s for s in release['steps'] if s.get('name') == '检查Android发布产物')
        publish = next(s for s in release['steps'] if 'action-gh-release@' in s.get('uses', ''))
        self.assertLess(release['steps'].index(check), release['steps'].index(publish))
        for version in ('v0.4.0', 'v0.4.1', 'v1.0.0'):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp:
                self.assertTrue(apk_check_enabled(version))
                dist = Path(tmp) / 'dist'
                dist.mkdir()
                (dist / 'unrelated.apk').touch()
                env = dict(WORKFLOW['env'], PATH=os.defpath, VERSION=version)
                for present in (False, True):
                    if present:
                        (dist / f'openlistsync-{version}-android-debug.apk').touch()
                    proc = subprocess.run(['bash', '-e', '-c', check['run']], cwd=tmp, env=env, capture_output=True)
                    self.assertEqual(proc.returncode == 0, present, proc.stderr)

    def test_android_optional_fixed_secret_and_apk_signature_gate_remain(self):
        steps = JOBS['build-android']['steps']
        signing = next(step for step in steps
                       if step.get('name') == '准备Android签名密钥')
        self.assertEqual(
            '${{ secrets.ANDROID_DEBUG_KEYSTORE_BASE64 }}',
            signing['env']['ANDROID_DEBUG_KEYSTORE_BASE64'],
        )
        artifact_step = next(step for step in steps if step.get('name') == '整理Android产物')
        self.assertEqual(artifact_step['env']['EXPECTED_SHA256'],
                         '${{ steps.' + signing['id'] + '.outputs.cert_sha256 }}')
        build = next(step for step in steps if step.get('name') == '编译Android Debug APK')
        self.assertIn('android debug', build['run'])

    @unittest.skipUnless(os.name == 'posix', 'workflow version step uses Bash')
    def test_docker_push_keeps_all_version_txt_tags(self):
        script = next(step['run'] for step in JOBS['get-version']['steps']
                      if step.get('id') == 'getVersion')
        script = script.replace('${{ inputs.v040_apk_only }}', 'false').replace('${{ inputs.reuse_v040_image }}', 'false')
        self.assertIn('docker buildx imagetools create ${{ env.TAG_LIST }}',
                      next(step['run'] for step in JOBS['merge-docker']['steps']
                           if step.get('name') == '创建清单并推送'))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'output'
            for version in ('v0.4.0', 'v0.4.1'):
                (Path(tmp) / 'version.txt').write_text(f'{version},latest\n')
                output.write_text('')
                env = dict(WORKFLOW['env'], PATH=os.defpath, GITHUB_OUTPUT=str(output), GITHUB_SHA='dispatch-sha')
                subprocess.run(['bash', '-eu', '-c', script], cwd=tmp, env=env, check=True)
                values = dict(line.split('=', 1) for line in output.read_text().splitlines())
                self.assertEqual(values['VERSION'], version)
                self.assertEqual(values['SOURCE_SHA'], env['GITHUB_SHA'])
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

    def test_v040_apk_only_gates_jobs_and_checkout_refs(self):
        # PyYAML's YAML 1.1 resolver reads the unquoted `on` key as True.
        dispatch = WORKFLOW.get('on', WORKFLOW.get(True))['workflow_dispatch']['inputs']
        self.assertIn('v040_apk_only', dispatch)
        self.assertIn('reuse_v040_image', dispatch)
        for name in ('v040_apk_only', 'reuse_v040_image'):
            self.assertEqual(dispatch[name]['type'], 'boolean')
            self.assertIs(dispatch[name]['default'], False)
        version_script = next(s['run'] for s in JOBS['get-version']['steps'] if s.get('id') == 'getVersion')
        source = self._run_version_gate(version_script, 'v0.4.0,latest', 'true', 'false', '8c65ee372d76d02adebc6d15ca6c19902db50275')
        self.assertEqual(source, PUBLISHED_SHA)
        with self.assertRaises(subprocess.CalledProcessError):
            self._run_version_gate(version_script, 'v0.4.0,latest', 'true', 'false', '0' * 40)
        for vers, apk_only, reuse in (('v0.4.1,latest', 'true', 'false'),
                                      ('v0.4.0,latest', 'true', 'true')):
            with self.subTest(vers=vers, apk_only=apk_only, reuse=reuse):
                with self.assertRaises(subprocess.CalledProcessError):
                    self._run_version_gate(version_script, vers, apk_only, reuse,
                                           PUBLISHED_SHA)

        results = {job: 'success' for job in ALL_JOBS}
        for reuse, allowed in ((False, {'get-version', 'build-frontend', 'build-android'}),
                              (True, {'get-version'})):
            active = {job for job, cfg in JOBS.items()
                      if condition(cfg.get('if', 'true'), 'v0.4.0', results, apk_only=True,
                                   reuse=reuse, event='workflow_dispatch')}
            self.assertEqual(active, allowed)
        version_script = next(s['run'] for s in JOBS['get-version']['steps'] if s.get('id') == 'getVersion')
        self.assertIn(f'PUBLISHED_SHA={PUBLISHED_SHA}', version_script)
        self.assertIn('test "$GITHUB_EVENT_NAME" = workflow_dispatch', version_script)
        self.assertIn('test "$GITHUB_REF" = refs/heads/main', version_script)
        self.assertIn('git rev-parse --verify \'FETCH_HEAD^{commit}\'', version_script)
        self.assertIn('test "$(git show "$PUBLISHED_SHA:version.txt" | head -n 1)" = \'v0.4.0,latest\'', version_script)
        self.assertIn("test \"${{ inputs.reuse_v040_image }}\" != 'true'", version_script)
        self.assertIn("test \"$cuVersion\" = 'v0.4.0'", version_script)
        self.assertIn('git fetch --no-tags --depth=1 origin refs/tags/v0.4.0', version_script)
        self.assertIn('echo "SOURCE_SHA=$PUBLISHED_SHA"', version_script)
        self.assertEqual(JOBS['get-version']['outputs']['SOURCE_SHA'], '${{ steps.getVersion.outputs.SOURCE_SHA }}')
        for job in ('build-frontend', 'build-android'):
            checkout = next(s for s in JOBS[job]['steps'] if s.get('uses', '').startswith('actions/checkout@'))
            self.assertEqual(checkout['with']['ref'], '${{ needs.get-version.outputs.SOURCE_SHA }}')
            self.assertIs(checkout['with']['persist-credentials'], False)
        self.assertEqual(WORKFLOW['permissions'], {'contents': 'read'})
        self.assertEqual({job for job, cfg in JOBS.items() if cfg.get('permissions', {}).get('contents') == 'write'},
                         {'create-release'})

    def _run_version_gate(self, script, version_file, apk_only, reuse, tag_sha):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'version.txt').write_text(version_file + '\n')
            (root / 'bin').mkdir()
            (root / 'bin' / 'git').write_text(
                '#!/bin/sh\ncase "$*" in\n'
                '"fetch --no-tags --depth=1 origin refs/tags/v0.4.0") echo fetched > fetched ;;\n'
                '"rev-parse --verify FETCH_HEAD^{commit}") cat tag-sha ;;\n'
                '"show ' + PUBLISHED_SHA + ':version.txt") echo v0.4.0,latest ;;\n'
                '*) exit 2 ;;\nesac\n')
            (root / 'bin' / 'git').chmod(0o700)
            (root / 'tag-sha').write_text(tag_sha)
            output = root / 'output'
            env = dict(WORKFLOW['env'], PATH=str(root / 'bin') + os.pathsep + os.defpath,
                       GITHUB_OUTPUT=str(output), GITHUB_EVENT_NAME='workflow_dispatch',
                       GITHUB_REF='refs/heads/main', GITHUB_SHA='dispatch-sha')
            rendered = script.replace('${{ inputs.v040_apk_only }}', apk_only)
            rendered = rendered.replace('${{ inputs.reuse_v040_image }}', reuse)
            proc = subprocess.run(['bash', '-eu', '-c', rendered], cwd=root, env=env,
                                  capture_output=True)
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, rendered, proc.stdout, proc.stderr)
            return dict(line.split('=', 1) for line in output.read_text().splitlines())['SOURCE_SHA']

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
