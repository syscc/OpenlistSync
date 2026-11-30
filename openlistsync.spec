# -*- mode: python ; coding: utf-8 -*-

import os
from importlib.util import find_spec
from PyInstaller.utils.hooks import collect_all, collect_submodules, copy_metadata


charset_datas, charset_binaries, charset_hiddenimports = collect_all('charset_normalizer')
tz_datas, tz_imports = [], []
if os.environ.get('OPENLISTSYNC_STATICX') == '1':
    tz_datas, _, tz_imports = collect_all('tzdata')
    if not tz_datas:
        raise RuntimeError('StaticX requires tzdata resources')

# Keep optional storage entry points and wheel metadata only when installed.
storage_datas = []
storage_imports = collect_submodules('service.storage.drivers')
for dist, modules in (
    ('cryptography', ['cryptography']),
    ('smbprotocol', ['smbclient', 'smbprotocol.ioctl', 'spnego']),
    ('paramiko', ['paramiko', 'nacl._sodium']),
):
    if find_spec(modules[0]) is not None:
        storage_datas += copy_metadata(dist, recursive=True)
        storage_imports += modules


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=charset_binaries,
    datas=[
        ('web/dist/', 'front'),
        ('locales/', 'locales'),
    ] + charset_datas + storage_datas + tz_datas,
    hiddenimports=charset_hiddenimports + storage_imports + tz_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='openlistsync',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['web/dist/native-icons/logo.ico'],
)
