#!/bin/sh
# Install after the base requirements. The caller supplies the target, not the builder's CPU.
set -eu
case "${1:?missing target architecture}" in
    amd64|x86_64|arm64|aarch64)
        python -m pip install --no-cache-dir -r requirements-storage.txt
        python -c 'import smbclient, smbprotocol.ioctl, spnego, paramiko; from cryptography.fernet import Fernet; from cryptography.hazmat.primitives.ciphers.aead import AESGCM, AESSIV'
        ;;
    armhf|armv7|x86|i386|s390x|ppc64le)
        echo "Base profile for $1: SMB, SFTP and crypt wheels are not bundled."
        ;;
    *) echo "Unknown target architecture: $1" >&2; exit 1 ;;
esac
python -m pip check
python -m pip list --format=freeze
