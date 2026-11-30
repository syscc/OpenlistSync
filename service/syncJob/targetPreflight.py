"""Inspect only the destination ancestors touched by this run, using their stored names."""
import posixpath
import unicodedata


def alias_key(path):
    return unicodedata.normalize('NFC', path.casefold())


class TargetView:
    def __init__(self, root, read, spec, allowed_size):
        self.root = root.rstrip('/') or '/'
        self.read = read
        self.spec = spec
        self.allowed_size = allowed_size
        self.directories = {}
        self.requested = {}

    def children(self, path):
        if path not in self.directories:
            try:
                entries = self.read(path.rstrip('/') + '/')
            except FileNotFoundError:
                # A listed directory that can't be opened is not a new, empty directory.
                parent, name = posixpath.split(path)
                if not name or alias_key(name) in self.children(parent or '/'):
                    raise
                entries = {}
            by_name = {}
            for name, size in entries.items():
                by_name.setdefault(alias_key(name.rstrip('/')), []).append((name, size))
            self.directories[path] = by_name
        return self.directories[path]

    def inspect(self, path, is_dir):
        """Return the first spelling/type collision. Never treat an unreadable branch as absent."""
        path = path.rstrip('/') or '/'
        relative = posixpath.relpath(path, self.root)
        if relative.startswith('../') or relative == '..':
            raise ValueError('planned write is outside the destination root')
        # Two source spellings must never race to publish to one possible target.
        parent = path
        while parent != self.root:
            key = alias_key(parent)
            previous = self.requested.setdefault(key, parent)
            if previous != parent:
                raise ValueError('multiple source spellings resolve to one destination: ' + parent)
            parent = posixpath.dirname(parent)
        current = self.root
        entries = self.children(current)
        if relative == '.':
            return None
        for part in relative.split('/'):
            matches = entries.get(alias_key(part), ())
            if not matches:
                return None
            if len(matches) != 1:
                raise ValueError('ambiguous destination entry: ' + posixpath.join(current, part))
            stored, size = matches[0]
            old_dir = stored.endswith('/')
            actual = posixpath.join(current, stored.rstrip('/'))
            wanted = posixpath.join(current, part)
            old_relative = posixpath.relpath(actual, self.root) + ('/' if old_dir else '')
            if self.spec and self.spec.match_file(old_relative):
                raise ValueError('destination is excluded: ' + actual)
            if not old_dir and not self.allowed_size(size):
                raise ValueError('destination is outside the file-size filter: ' + actual)
            if actual != wanted or old_dir != (wanted != path or is_dir):
                return wanted, actual
            if wanted == path:
                return None
            current = actual
            entries = self.children(current)
        return None
