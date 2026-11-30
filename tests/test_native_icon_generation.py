import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'web/scripts/generate-native-icons.sh'
PUBLIC = ROOT / 'web/public'


class NativeIconGenerationTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix' and Path('/bin/sh').is_file(), 'requires a POSIX shell')
    def test_release_icons_generate_only_from_the_public_svg(self):
        converter = shutil.which('rsvg-convert')
        imagemagick = shutil.which('magick') or shutil.which('convert')
        if not converter or not imagemagick:
            self.skipTest('release icon generators are not installed')

        with tempfile.TemporaryDirectory(prefix='ols-native-icon-test-') as tmp:
            web_root = Path(tmp) / 'web'
            (web_root / 'public').mkdir(parents=True)
            shutil.copyfile(PUBLIC / 'logo.svg', web_root / 'public/logo.svg')
            script = web_root / 'scripts/generate-native-icons.sh'
            script.parent.mkdir()
            shutil.copyfile(SCRIPT, script)
            result = subprocess.run(
                ['/bin/sh', str(script)], cwd=tmp, text=True, capture_output=True, check=False
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            output = web_root / 'dist/native-icons'
            for name in ('logo.png', 'logo_foreground.png', 'logo_background.png'):
                data = (output / name).read_bytes()
                self.assertTrue(data.startswith(b'\x89PNG\r\n\x1a\n'))
                self.assertEqual((int.from_bytes(data[16:20], 'big'), int.from_bytes(data[20:24], 'big')),
                                 (512, 512))
            ico = (output / 'logo.ico').read_bytes()
            self.assertEqual((int.from_bytes(ico[:2], 'little'), int.from_bytes(ico[2:4], 'little')), (0, 1))
            self.assertEqual(int.from_bytes(ico[4:6], 'little'), 7)
            self.assertFalse((output / 'logo_foreground_content.png').exists())
            self.assertEqual(sorted(path.name for path in (web_root / 'public').iterdir()), ['logo.svg'])

    @unittest.skipUnless(os.name == 'posix' and Path('/bin/sh').is_file(), 'requires a POSIX shell')
    def test_missing_renderer_fails_without_creating_icons(self):
        with tempfile.TemporaryDirectory(prefix='ols-native-icon-no-tools-') as tmp:
            web_root = Path(tmp) / 'web'
            (web_root / 'public').mkdir(parents=True)
            shutil.copyfile(PUBLIC / 'logo.svg', web_root / 'public/logo.svg')
            script = web_root / 'scripts/generate-native-icons.sh'
            script.parent.mkdir()
            shutil.copyfile(SCRIPT, script)
            minimal_path = Path(tmp) / 'bin'
            minimal_path.mkdir()
            for utility in ('dirname', 'pwd', 'mkdir', 'rm'):
                os.symlink(shutil.which(utility), minimal_path / utility)
            result = subprocess.run(
                ['/bin/sh', str(script)], cwd=tmp, env={'PATH': str(minimal_path)},
                text=True, capture_output=True, check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('rsvg-convert', result.stderr)
            self.assertFalse((web_root / 'dist/native-icons').exists())


if __name__ == '__main__':
    unittest.main()
