import configparser
import io
import ipaddress
import logging
import os
import re
import stat
import sys
import tempfile
import threading
from contextlib import nullcontext
from urllib.parse import urlsplit

from common.commonUtils import generatePasswd, readOrSet

sysConfig = None
DEFAULT_PASSWORD = 'RANDOM'
CONFIG_LOCK = threading.RLock()
# Orders consent changes against the start of an anonymous stats POST.
_STATS_SEND_LOCK = threading.Lock()
_stats_consent_epoch = 0
CONFIG_PATH = 'data/config.ini'
EDITABLE_SETTINGS = ('task_save', 'timeout', 'source_full_scan_days', 'aliyun_auth_server', 'anonymous_stats')
MAX_INTEGER_SETTING = 2**31 - 1


def _get_env_password():
    for key in ('OPENLISTSYNC_PASSWORD', 'TAO_PASSWORD', 'TAO_PASSWD'):
        value = os.getenv(key)
        if value is not None and value.strip():
            return value
    return DEFAULT_PASSWORD


def getPasswordStr():
    """
    获取加密字符串
    :return: 加密字符串
    """
    fileName = 'data/secret.key'
    passwdStr = readOrSet(fileName, generatePasswd(256))
    return passwdStr


def _auth_server(value):
    if not isinstance(value, str):
        raise ValueError('Invalid authorization service URL')
    value = value.strip(' ').rstrip('/')
    if (any(c.isspace() or not c.isprintable() for c in value)
            or any(c in value for c in '\\?#') or re.search(r'%(?![0-9a-fA-F]{2})', value)):
        raise ValueError('Invalid authorization service URL')
    url = urlsplit(value)
    host = url.hostname
    if re.search(r'[<>"{}|^`\[\]]', url.path):
        raise ValueError('Invalid authorization service URL')
    if not host or url.username is not None or url.port == 0 or url.netloc.endswith(':') or '%' in url.netloc:
        raise ValueError('Invalid authorization service URL')
    if url.netloc.startswith('['):
        if not re.fullmatch(r'\[[^\]]+\](?::[0-9]+)?', url.netloc):
            raise ValueError('Invalid authorization service URL')
        loopback = ipaddress.IPv6Address(host).is_loopback
    else:
        ascii_host = host.encode('idna').decode('ascii').rstrip('.')
        if (len(ascii_host) > 253 or not all(re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?', label)
                                            for label in ascii_host.split('.'))):
            raise ValueError('Invalid authorization service URL')
        try:
            loopback = ipaddress.IPv4Address(host).is_loopback
        except ValueError:
            loopback = host == 'localhost'
    if url.scheme != 'https' and not (url.scheme == 'http' and loopback):
        raise ValueError('HTTPS is required except on loopback')
    return value


def _normalize_setting(setting, value):
    if setting == 'anonymous_stats':
        if type(value) is bool:
            return value
        raise ValueError('Invalid boolean setting')
    if setting == 'aliyun_auth_server':
        return _auth_server(value)
    if setting == 'source_full_scan_days':
        if type(value) in (int, float) and 0 <= value <= sys.float_info.max:
            return float(value)
    elif type(value) is int and 0 <= value <= MAX_INTEGER_SETTING:
        return value
    raise ValueError('Invalid numeric setting')


def _read_value(setting, raw, name):
    try:
        if setting == 'aliyun_auth_server':
            return _auth_server(raw)
        if setting == 'anonymous_stats':
            if raw.lower() not in ('true', 'false'):
                raise ValueError
            return raw.lower() == 'true'
        value = float(raw) if setting == 'source_full_scan_days' else int(raw)
        if setting in EDITABLE_SETTINGS:
            return _normalize_setting(setting, value)
        if setting == 'max_copy' and not 1 <= value <= 100:
            raise ValueError
        return value
    except (TypeError, ValueError, OverflowError):
        logging.getLogger().warning("Invalid configuration value for %s; retaining lower-priority value", name)
        return None


def _ini_parser():
    parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(';', '#'))
    parser.optionxform = str
    return parser


def getConfig():
    global sysConfig
    with CONFIG_LOCK:
        if sysConfig is not None:
            return sysConfig
        passwdStr = getPasswordStr()
        dbname = 'data/openlistsync.db'
        sCfg = {
            'port': 8023,
            'expires': 2,
            'log_level': 1,
            'console_level': 2,
            'log_save': 7,
            'task_save': 0,
            'timeout': 72,
            'source_full_scan_days': 15,
            'aliyun_auth_server': 'https://taoapi.dr34m.cn',
            'max_copy': 5,
            'anonymous_stats': False
        }
        password = _get_env_password()
        env_names = {
            'port': ('OPENLISTSYNC_PORT',),
            'expires': ('OPENLISTSYNC_EXPIRES',),
            'log_level': ('OPENLISTSYNC_LOG_LEVEL',),
            'console_level': ('OPENLISTSYNC_CONSOLE_LEVEL',),
            'log_save': ('OPENLISTSYNC_LOG_SAVE',),
            'task_save': ('OPENLISTSYNC_TASK_SAVE',),
            'timeout': ('OPENLISTSYNC_TASK_TIMEOUT', 'OPENLISTSYNC_TIMEOUT'),
            'source_full_scan_days': ('OPENLISTSYNC_SOURCE_FULL_SCAN_DAYS',),
            'aliyun_auth_server': ('OPENLISTSYNC_ALIYUN_AUTH_SERVER',),
            'max_copy': ('OPENLISTSYNC_MAX_COPY',),
            'anonymous_stats': ('OPENLISTSYNC_ANONYMOUS_STATS',),
        }
        for setting, names in env_names.items():
            for env_name in names:
                raw = os.getenv(env_name)
                if raw is None:
                    continue
                parsed = _read_value(setting, raw, env_name)
                if parsed is not None:
                    sCfg[setting] = parsed
                    break
        if os.path.exists(CONFIG_PATH):
            try:
                cfg = _ini_parser()
                cfg.read(CONFIG_PATH, encoding='utf8')
                section_name = 'OpenlistSync'
                if section_name in cfg:
                    # Apply inherited options first, even if a local override
                    # uses different case or the task_timeout alias.
                    settings = list(cfg.defaults().items())
                    cfg.defaults().clear()
                    settings.extend(cfg.items(section_name))
                    for key, raw_value in settings:
                        val = str(raw_value).strip()
                        key_lower = key.lower()
                        if key_lower in {'password', 'openlistsync_password',
                                         'tao_password', 'tao_passwd'}:
                            if val:
                                password = val
                        elif key_lower == 'task_timeout' or key_lower in sCfg:
                            setting = 'timeout' if key_lower == 'task_timeout' else key_lower
                            parsed = _read_value(setting, val, key)
                            if parsed is not None:
                                sCfg[setting] = parsed
                        else:
                            os.environ[key] = val
            except (OSError, configparser.Error, UnicodeError) as e:
                logging.getLogger().error(
                    f"配置文件读取失败，将使用当前有效配置_/_config.ini read error: {type(e).__name__}")
        if not password or not password.strip():
            password = DEFAULT_PASSWORD
        sysConfig = {
            'db': {'dbname': dbname},
            'server': {
                'passwdStr': passwdStr,
                'password': password,
                **sCfg
            }
        }
    return sysConfig


def getSettings():
    with CONFIG_LOCK:
        server = getConfig()['server']
        return {key: server[key] for key in EDITABLE_SETTINGS}


def anonymousStatsConsent():
    with CONFIG_LOCK:
        if sysConfig is not None and sysConfig['server'].get('anonymous_stats') is True:
            return _stats_consent_epoch
        return None


def startAnonymousStatsRequest(consent, start_request):
    """Serialize POST start against revocation; callback must not await response."""
    with _STATS_SEND_LOCK:
        if consent is None or anonymousStatsConsent() != consent:
            return False
        # Revocation either precedes this check or waits for the POST write.
        start_request()
        return True


def _patch_ini(text, changes):
    # ConfigParser.write discards comments and rewrites unrelated options. Validate
    # with the same parser as startup, then splice only the requested value spans.
    parser = _ini_parser()
    lines = list(io.StringIO(text, newline=''))
    parser.read_file(lines)
    in_section = False
    option_indent = None
    changed_option = False
    found = set()
    insert_at = len(lines)
    insert_indent = ''
    for index, line in enumerate(lines):
        comment = re.search(r'(?<!\S)[#;]', line)
        code = line[:comment.start()] if comment else line
        if not code.strip():
            continue
        indent = len(code) - len(code.lstrip())
        if option_indent is not None and indent > option_indent:
            if changed_option:
                # Continuation of an edited value, not a new option/section.
                lines[index] = line[:indent] + line[len(code.rstrip()):]
            continue
        header = parser.SECTCRE.match(code.strip())
        if header:
            if in_section:
                insert_at = index
                insert_indent = line[:indent]
            in_section = header['header'] == 'OpenlistSync'
            option_indent = None
            continue
        option_indent = indent
        name, delimiter, raw = re.split(r'([=:])', code, maxsplit=1)
        key = name.strip().lower()
        key = 'timeout' if key == 'task_timeout' else key
        changed_option = in_section and key in changes
        if changed_option:
            found.add(key)
            padding = raw[:len(raw) - len(raw.lstrip(' \t'))]
            suffix = line[len(code.rstrip()):]
            lines[index] = name + delimiter + padding + str(changes[key]) + suffix

    newline = re.search(r'\r\n|\r|\n', text)
    newline = newline[0] if newline else '\n'
    additions = [] if parser.has_section('OpenlistSync') else ['[OpenlistSync]']
    for key, value in changes.items():
        if key not in found:
            additions.append(f'{insert_indent}{key}={value}')
    if additions:
        if insert_at and not lines[insert_at - 1].endswith(('\r', '\n')):
            lines[insert_at - 1] += newline
        lines[insert_at:insert_at] = [item + newline for item in additions]
    return ''.join(lines)


def _persist_settings(changes):
    try:
        with open(CONFIG_PATH, encoding='utf-8', newline='') as source:
            original = source.read()
            mode = stat.S_IMODE(os.fstat(source.fileno()).st_mode)
    except FileNotFoundError:
        original, mode = '', None
    text = _patch_ini(original, changes)
    directory = os.path.dirname(CONFIG_PATH)
    fd, temporary = tempfile.mkstemp(prefix='config-', suffix='.ini', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as output:
            output.write(text)
            output.flush()
            if mode is not None:
                os.chmod(temporary, mode)
            os.fsync(output.fileno())
        os.replace(temporary, CONFIG_PATH)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def updateSettings(values):
    global _stats_consent_epoch
    if not isinstance(values, dict) or not values or set(values).difference(EDITABLE_SETTINGS):
        raise ValueError('Unsupported settings')
    normalized = {key: _normalize_setting(key, value) for key, value in values.items()}
    # Acquire the send gate first so unrelated configuration reads never wait on the network.
    gate = _STATS_SEND_LOCK if 'anonymous_stats' in normalized else nullcontext()
    with gate, CONFIG_LOCK:
        server = getConfig()['server']
        changes = {key: value for key, value in normalized.items() if value != server[key]}
        if changes:
            _persist_settings(changes)
            server.update(changes)
            if 'anonymous_stats' in changes:
                _stats_consent_epoch += 1
        return getSettings()
