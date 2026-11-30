import hashlib
import json
import re


def contentHashes(metadata):
    """Normalize explicitly labelled backend whole-file hashes; opaque version markers are not digests."""
    if not isinstance(metadata, dict):
        return {}
    valid = {}
    lengths = {'md5': 32, 'sha1': 40, 'sha256': 64, 'sha512': 128}
    for fields in (metadata, metadata.get('contentHashes'), metadata.get('hash_info'), metadata.get('hashinfo')):
        if isinstance(fields, str) and fields.startswith('{'):
            try:
                fields = json.loads(fields)
            except ValueError:
                continue
        if not isinstance(fields, dict):
            continue
        for key, value in fields.items():
            algorithm = str(key).lower().replace('-', '')
            if (algorithm in lengths and isinstance(value, str) and len(value) == lengths[algorithm]
                    and re.fullmatch('[0-9a-fA-F]+', value)):
                value = value.lower()
                if valid.setdefault(algorithm, value) != value:
                    raise ValueError('conflicting content hashes for ' + algorithm)
    return valid


def contentHashesDiffer(source, target):
    sourceHashes = contentHashes(source)
    targetHashes = contentHashes(target)
    return any(sourceHashes[key] != targetHashes[key] for key in sourceHashes.keys() & targetHashes.keys())


def fileFingerprint(namespace, *components):
    """Build an opaque, deterministic version marker from backend metadata."""
    if not any(component not in (None, "", {}, []) for component in components):
        return None
    payload = json.dumps(
        [str(namespace), *components],
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return "{}:sha256:{}".format(
        namespace, hashlib.sha256(payload).hexdigest()
    )
