import posixpath
import threading


class ScanState:
    """Raw cloud directory identities owned by one synchronization run."""

    def __init__(self):
        self.lock = threading.RLock()
        self.directories = {}
        self.revision = 0

    def get(self, path):
        with self.lock:
            value = self.directories.get(path)
            if value is None:
                return None
            return dict(value[0]), [dict(item) for group in value[1].values() for item in group]

    def lookup(self, path, name):
        with self.lock:
            value = self.directories.get(path)
            if value is None:
                return None
            return dict(value[0]), [dict(item) for item in value[1].get(name, [])]

    @staticmethod
    def _latest(items):
        # Match AliyunDriver._resolve's duplicate-name policy.
        return sorted(items, key=lambda item: item.get('updated_at') or '')[-1]

    @staticmethod
    def _child_path(parent_path, name):
        return parent_path.rstrip('/') + '/' + name if parent_path != '/' else '/' + name

    def _invalidate_subtree(self, path):
        prefix = path.rstrip('/') + '/'
        for key in list(self.directories):
            if key == path or key.startswith(prefix):
                del self.directories[key]

    def record(self, path, parent, entries, revision=None):
        with self.lock:
            # A listing started before a write must not erase that write.
            if revision is not None and revision != self.revision:
                return False

            by_name = {}
            for item in entries:
                by_name.setdefault(item['name'], []).append(dict(item))

            invalidated = False
            # Verify the resolved path against a cached immediate-parent listing.
            parent_path, name = posixpath.split(path)
            parent_listing = self.directories.get(parent_path or '/') if name else None
            if parent_listing is not None:
                matches = parent_listing[1].get(name, [])
                latest = self._latest(matches) if matches else None
                observed_id = (latest.get('file_id') if latest and latest.get('type') == 'folder'
                               else None)
                if observed_id != parent.get('file_id'):
                    # The cached ancestor proves this scan resolved through an older identity.
                    self._invalidate_subtree(parent_path or '/')
                    invalidated = True

            existing = self.directories.get(path)
            if existing is not None:
                old_children = {}
                for name, items in existing[1].items():
                    latest = self._latest(items)
                    if latest.get('type') == 'folder':
                        old_children[name] = latest.get('file_id')
                new_children = {}
                for name, items in by_name.items():
                    latest = self._latest(items)
                    if latest.get('type') == 'folder':
                        new_children[name] = latest.get('file_id')
                for name in set(old_children) | set(new_children):
                    if old_children.get(name) != new_children.get(name):
                        self._invalidate_subtree(self._child_path(path, name))
                        invalidated = True

            if existing is not None and existing[0].get('file_id') != parent.get('file_id'):
                prefix = path.rstrip('/') + '/'
                for key in list(self.directories):
                    if key.startswith(prefix):
                        del self.directories[key]
                invalidated = True
            # Cached descendants are tied to the identity of the first directory
            # below this listing. Resolve duplicates exactly as _resolve does.
            child_paths = set()
            prefix = path.rstrip('/') + '/'
            for key in self.directories:
                if key != path and key.startswith(prefix):
                    remainder = key[len(prefix):]
                    child_paths.add(self._child_path(path, remainder.split('/', 1)[0]))
            for child_path in child_paths:
                name = child_path.rsplit('/', 1)[-1]
                matches = by_name.get(name, [])
                latest = self._latest(matches) if matches else None
                observed_id = (latest.get('file_id') if latest and latest.get('type') == 'folder'
                               else None)
                cached = self.directories.get(child_path)
                if cached is None or cached[0].get('file_id') != observed_id:
                    # Without the direct listing we cannot establish which child
                    # identity the deeper cached paths belong to.
                    self._invalidate_subtree(child_path)
                    invalidated = True

            self.directories[path] = (dict(parent), by_name)
            if invalidated:
                # Reject in-flight listings whose observations predate invalidation.
                self.revision += 1
            return True

    def put(self, path, item):
        with self.lock:
            parent_path, name = posixpath.split(path)
            value = self.directories.get(parent_path or '/')
            if value is not None:
                value[1][name] = [dict(item, name=name)]
            self.revision += 1

    def invalidate(self, path):
        with self.lock:
            for key in list(self.directories):
                if key == path or key.startswith(path.rstrip('/') + '/'):
                    del self.directories[key]
            self.revision += 1
            return self.revision

    def remove(self, path):
        with self.lock:
            parent_path, name = posixpath.split(path)
            value = self.directories.get(parent_path or '/')
            if value is not None:
                value[1].pop(name, None)
            self.invalidate(path)
