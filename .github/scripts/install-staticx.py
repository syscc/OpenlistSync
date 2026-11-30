"""Install the StaticX build tool inside the native Debian packaging container."""
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path


VERSION = '0.14.2'
SDIST = ('https://files.pythonhosted.org/packages/73/47/'
         'bd8f50b3aeae7ec294aeeb14607951f8971fb3196064dd547f2c513b31df/staticx-0.14.2.tar.gz'
         '#sha256=bf7d5d35d5777a72b2d4c408eb25f9c61049b28b94a388a012122dba00fffa93')
# Debian ABI -> pointer size, ELF e_machine, compatible native wheel platform(s).
ARM = {'arm64': (64, 183, ('linux_aarch64',)), 'armhf': (32, 40, ('linux_armv7l', 'linux_armv8l'))}


def validate_elf_image(header, bits, machine):
    ident = b'\x7fELF' + bytes((2 if bits == 64 else 1, 1, 1))
    if len(header) < 20 or not header.startswith(ident) or int.from_bytes(header[18:20], 'little') != machine:
        raise ValueError(f'Expected a little-endian {bits}-bit ELF for machine {machine}')


def check_assets(wheel, bits, machine):
    with zipfile.ZipFile(wheel) as archive:
        for profile in ('release', 'debug'):
            for binary in ('bootloader', 'libnssfix.so'):
                name = f'staticx/assets/{profile}/{binary}'
                if profile == 'debug' and name not in archive.namelist():
                    continue
                with archive.open(name) as asset:
                    validate_elf_image(asset.read(20), bits, machine)


def main():
    from packaging.tags import sys_tags

    arch = subprocess.check_output(['dpkg', '--print-architecture'], text=True).strip()
    pip = [sys.executable, '-m', 'pip']
    if arch == 'amd64':
        subprocess.run([*pip, 'install', f'staticx=={VERSION}'], check=True)
        return
    if arch not in ARM:
        raise RuntimeError(f'Unsupported StaticX packaging target: {arch}')
    bits, machine, allowed = ARM[arch]
    platform = next((tag.platform for tag in sys_tags() if tag.platform in allowed), None)
    if struct.calcsize('P') * 8 != bits or not platform:
        raise RuntimeError(f'Python interpreter does not match the target ABI: {arch}')

    with tempfile.TemporaryDirectory(prefix='staticx-native-') as tmp:
        # Upstream labels even its locally compiled ARM assets manylinux1. Only
        # correct the tag of this hash-pinned, native build; never publish the wheel.
        subprocess.run([*pip, 'wheel', '--no-deps', '--no-cache-dir', '--no-build-isolation',
                        '--wheel-dir', tmp, SDIST], cwd=tmp, check=True)
        built, = Path(tmp).glob(f'staticx-{VERSION}-*.whl')
        check_assets(built, bits, machine)
        subprocess.run([sys.executable, '-m', 'wheel', 'tags', '--platform-tag', platform,
                        '--remove', built.name], cwd=tmp, check=True)
        native, = Path(tmp).glob(f'staticx-{VERSION}-*-{platform}.whl')
        subprocess.run([*pip, 'install', str(native)], check=True)


if __name__ == '__main__':
    main()
