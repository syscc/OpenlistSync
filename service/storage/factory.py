"""Load storage drivers on demand; OpenList startup needs no storage extras."""
from importlib import import_module

_DRIVERS = {
    'local': ('LocalDriver', ()),
    'smb': ('SmbDriver', ('smbclient', 'cryptography.fernet')),
    'ftp': ('FtpDriver', ('cryptography.fernet',)),
    'sftp': ('SftpDriver', ('paramiko', 'cryptography.fernet')),
    'aliyun': ('AliyunDriveDriver', ('cryptography.fernet',)),
    'crypt': ('CryptDriver', ('cryptography.fernet',)),
}

SECRET_FIELDS = {
    'local': set(), 'smb': {'password'}, 'ftp': {'password'},
    'sftp': {'password', 'private_key', 'private_key_passphrase'},
    'aliyun': {'client_secret', 'refresh_token', 'refresh_proof', 'access_token'},
}


def _driver(kind):
    if kind not in _DRIVERS:
        raise ValueError('unsupported storage driver: ' + kind)
    name, dependencies = _DRIVERS[kind]
    for module in dependencies:
        import_module(module)
    return getattr(import_module('service.storage.drivers.' + kind), name)


def getDriverTypes():
    available = []
    for kind in _DRIVERS:
        try:
            _driver(kind)
        except ImportError:
            continue
        available.append(kind)
    return available


def createDriver(driverType, config, **callbacks):
    if driverType == 'crypt':
        raise ValueError('crypt requires a validated backing mount')
    try:
        driver = _driver(driverType)
    except ImportError:
        raise ValueError('dependencies unavailable for storage driver: ' + driverType) from None
    return driver(config, **(callbacks if driverType == 'aliyun' else {}))
