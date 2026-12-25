import hashlib
import io
import json
import unittest
from unittest.mock import Mock

from common.directoryCache import cloud_listing
from service.storage.backupCipher import BackupNamespaceError
from service.storage.drivers.aliyun import AliyunAPIError, AliyunDriveDriver
from service.storage.drivers.scanState import ScanState
from service.storage.storageService import _prepareAliyunConfig


class Aliyun052Tests(unittest.TestCase):
    config = dict(client_id="fixture", client_secret="fixture", refresh_token="fixture", drive_id="drive")

    def driver(self, **settings):
        driver = AliyunDriveDriver(dict(self.config, **settings))
        self.addCleanup(driver.session.close)
        driver._request = Mock(side_effect=AssertionError("unexpected provider request"))
        driver.session.put = Mock(side_effect=AssertionError("unexpected part"))
        return driver

    def test_download_closes_response_when_status_check_fails(self):
        driver = self.driver()
        driver._resolve = Mock(return_value={"type": "file", "file_id": "file", "size": 1})
        driver._request = Mock(return_value={"url": "https://download.invalid/file"})
        response = Mock()
        response.raise_for_status.side_effect = RuntimeError("bad response")
        driver.session.get = Mock(return_value=response)
        with self.assertRaises(RuntimeError):
            driver.download("/file", io.BytesIO())
        response.close.assert_called_once_with()

    def test_threshold_contract_and_strict_boundary(self):
        for settings, threshold in (({}, 10 * 1024**2), ({"rapid_upload_min_mb": 2}, 2 * 1024**2),
                                    *(({"rapid_upload_threshold": {"value": 3, "unit": unit}}, 3 * factor)
                                      for unit, factor in (("KB", 1024), ("MB", 1024**2), ("GB", 1024**3)))):
            with self.subTest(settings=settings):
                driver = self.driver(**settings)
                self.assertEqual(driver.rapid_upload_min_bytes, threshold)
                driver._request.side_effect = None
                for size in (threshold - 1, threshold, threshold + 1):
                    stream = io.BytesIO(b"x" * 1024)
                    driver._create_upload({}, stream, size, None)
                    self.assertEqual(stream.tell(), 1024 if size > threshold else 0)
                    self.assertEqual("pre_hash" in driver._request.call_args.args[1], size > threshold)

    def test_bad_thresholds_rejected(self):
        for value in (-1, 2**31, None, True, 1.5, "0"):
            for setting in ({"rapid_upload_min_mb": value},
                            {"rapid_upload_threshold": {"value": value, "unit": "MB"}}):
                with self.subTest(setting=setting), self.assertRaises(ValueError):
                    self.driver(**setting)
        for value in (None, {}, {"value": 1, "unit": "TB"}, {"value": 1, "unit": []}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.driver(rapid_upload_threshold=value)

    def test_legacy_edit_replaces_new_representation_and_vice_versa(self):
        threshold = dict(value=7, unit="KB")
        old = dict(self.config, rapid_upload_min_mb=9)
        current = _prepareAliyunConfig({"rapid_upload_threshold": threshold}, {"config": old})
        self.assertNotIn("rapid_upload_min_mb", current)
        self.assertEqual(current["rapid_upload_threshold"], threshold)
        old_form = _prepareAliyunConfig({"rapid_upload_min_mb": 0}, {"config": current})
        self.assertNotIn("rapid_upload_threshold", old_form)
        self.assertEqual(old_form["rapid_upload_min_mb"], 0)
        self.assertEqual(old_form["refresh_token"], self.config["refresh_token"])

    def test_zero_threshold_skips_empty_but_prehashes_short_files(self):
        driver = self.driver(rapid_upload_threshold={"value": 0, "unit": "KB"})
        driver._request.side_effect = None
        for payload in (b"", b"x", b"abc"):
            with self.subTest(size=len(payload)):
                source = io.BytesIO(payload)
                _, replay, _ = driver._create_upload({}, source, len(payload), None)
                body = driver._request.call_args.args[1]
                self.assertEqual(body, {"pre_hash": hashlib.sha1(payload).hexdigest().upper()} if payload else {})
                self.assertEqual(replay.read(), payload)
        with self.assertRaisesRegex(ValueError, "negative"):
            driver._find_named = Mock(return_value=[])
            driver.upload("/bad", io.BytesIO(), -1)

    def test_stale_parent_only_retries_before_a_source_read(self):
        for rapid, allowed, retry_ok in ((False, True, True), (True, False, True),
                                         (False, True, False), (True, True, False)):
            with self.subTest(rapid=rapid, allowed=allowed, retry_ok=retry_ok):
                driver = self.driver(rapid_upload=rapid, rapid_upload_min_mb=0)
                payload = b"a" * 4096
                source = io.BytesIO(payload)
                source.allow_rapid_upload = allowed
                state = ScanState()
                state.record("/dir", {"file_id": "old"}, [])
                driver._resolve = Mock(side_effect=[dict(file_id=f, type='folder') for f in ('old', 'current')])
                driver._find_named = Mock(return_value=[])
                attempts, parts = [], []

                def request(endpoint, body):
                    if endpoint.endswith("/complete"):
                        return {"file_id": "new"}
                    self.assertTrue(endpoint.endswith("/create"))
                    self.assertEqual('refuse', body['check_name_mode'])
                    attempts.append((body["parent_file_id"], source.tell()))
                    if len(attempts) == 1 or not retry_ok:
                        raise AliyunAPIError("gone", "NotFound.ParentFile")
                    return dict(file_id="new", upload_id="session", part_info_list=[{"upload_url": "mock"}])

                def put(url, data, **kwargs):
                    parts.append(data.read())
                    return Mock(status_code=200)

                driver._request.side_effect = request
                driver.session.put.side_effect = put
                with driver.scan_scope(state):
                    if retry_ok:
                        driver.upload("/dir/x", source, len(payload))
                    else:
                        with self.assertRaises(AliyunAPIError):
                            driver.upload("/dir/x", source, len(payload))
                self.assertEqual(attempts, [("old", 1024)] if rapid and allowed else [("old", 0), ("current", 0)])
                self.assertEqual(parts, [payload] if retry_ok else [])

    def test_upload_new_refused_existing_object_is_never_adopted_or_deleted(self):
        driver = self.driver()
        state = ScanState()
        state.record("/dir", {"file_id": "parent"}, [])
        driver._resolve = Mock(return_value=dict(type='folder', file_id='parent'))
        driver._request.side_effect = None
        driver._request.return_value = {"file_id": "other", "exist": True}
        stream = io.BytesIO(b"x")
        with driver.scan_scope(state), self.assertRaises(BackupNamespaceError):
            driver.upload_new("/dir/x", stream, 1)
        self.assertEqual(driver._request.call_count, 1)
        self.assertEqual(driver._request.call_args.args[1]["check_name_mode"], "refuse")
        self.assertEqual(stream.tell(), 0)

    def test_new_upload_conflict_never_retries_as_an_overwrite(self):
        for response in ({'exist': True, 'file_id': 'concurrent'}, AliyunAPIError('conflict', 'AlreadyExist.File')):
            with self.subTest(response=type(response).__name__):
                driver = self.driver(rapid_upload=False, remove_way='delete')
                state = ScanState()
                state.record('/dir', {'file_id':'parent'}, [])
                driver._request.side_effect = [response]
                driver._resolve = Mock(side_effect=[dict(type='folder', file_id='parent')])
                driver._delete_id = Mock(); driver._abort_upload = Mock()
                source = io.BytesIO(b'test')
                with driver.scan_scope(state), self.assertRaises((FileExistsError, AliyunAPIError)):
                    driver.upload('/dir/file', source, 11*1024**2)
                self.assertEqual(driver._request.call_count, 1)
                self.assertEqual(source.tell(), 0)
                driver._delete_id.assert_not_called(); driver._abort_upload.assert_not_called()

    def test_missing_parent_retry_cannot_adopt_concurrent_file(self):
        driver = self.driver(rapid_upload=False)
        state = ScanState(); state.record('/dir', {'file_id':'stale'}, [])
        driver._find_named = Mock(return_value=[])
        driver._request.side_effect = [AliyunAPIError('gone', 'InvalidParentFileId'), {'exist':True, 'file_id':'other'}]
        driver._resolve = Mock(side_effect=[dict(file_id=f, type='folder') for f in ('stale', 'current')])
        driver._delete_id = Mock(); driver._abort_upload = Mock()
        with driver.scan_scope(state), self.assertRaises(FileExistsError):
            driver.upload('/dir/file', io.BytesIO(b'test'), 4)
        self.assertEqual([x.args[1]['check_name_mode'] for x in driver._request.call_args_list], ['refuse', 'refuse'])
        driver._delete_id.assert_not_called(); driver._abort_upload.assert_not_called()

    def test_missing_explicit_drive_cannot_fall_back_for_folder_picker(self):
        driver = self.driver(drive_id='', drive_type='backup')
        driver._request.side_effect = [{'default_drive_id':'different'}]
        with self.assertRaises(ValueError):
            driver._ensure_drive(strict=True)
        self.assertEqual(driver.drive_id, '')
        self.assertEqual(driver._request.call_count, 1)

    def test_replacement_cleans_only_the_observed_version_after_publish(self):
        original = dict(name='file', type='file', file_id='original', size=1, updated_at='first')
        published = dict(original, file_id='published')
        for listing, success in (([published, original], True),
                                 ([published, original, dict(original, file_id='concurrent')], False),
                                 ([published, dict(original, updated_at='changed')], False), ([original], False)):
            with self.subTest(listing=listing):
                driver = self.driver()
                state = ScanState()
                state.record('/dir', {'file_id': 'parent'}, [original])
                driver._resolve = Mock(return_value=dict(file_id='parent', type='folder'))
                driver._find_named = Mock(return_value=listing)
                driver._list_id = Mock(return_value=listing)
                driver._request.side_effect = [{'rapid_upload': True, 'file_id': 'published'}]
                driver._delete_id = Mock()
                with driver.scan_scope(state):
                    if success:
                        driver.upload('/dir/file', io.BytesIO(b'x'), 1)
                        driver._delete_id.assert_called_once_with('original')
                    else:
                        with self.assertRaises(OSError):
                            driver.upload('/dir/file', io.BytesIO(b'x'), 1)
                        driver._delete_id.assert_not_called()
                self.assertEqual(driver._request.call_count, 1)

    def test_recursive_listing_resolves_replacement_and_writes_to_current_identity(self):
        driver = self.driver()
        state = ScanState()
        rows = {'root': [dict(name='dir', type='folder', file_id='old')],
                'old': [dict(name='stale-file', type='file')], 'current': []}
        moved = {'done': False}
        def find_named(parent, name):
            if parent == 'root' and name == 'dir' and not moved['done']:
                moved['done'] = True
                rows['root'] = [dict(name='moved', type='folder', file_id='old'),
                                dict(name='dir', type='folder', file_id='current')]
                return [rows['root'][1]]
            return [entry for entry in rows.get(parent, []) if entry.get('name') == name]
        driver._find_named = Mock(side_effect=find_named)
        driver._list_id = Mock(side_effect=rows.__getitem__)
        with driver.scan_scope(state):
            driver.list('/')
            self.assertEqual(driver.list('/dir'), [])
            self.assertEqual(state.lookup('/dir', 'stale-file')[0]['file_id'], 'current')
            self.assertEqual(state.lookup('/dir', 'stale-file')[1], [])
            driver._request.side_effect = None
            driver._request.return_value = {'file_id': 'created'}
            driver.mkdir('/dir/sub')
            self.assertEqual(driver._request.call_args.args[1]['parent_file_id'], 'current')
            driver._request.return_value = {'file_id': 'new-file', 'rapid_upload': True}
            driver.upload_new('/dir/file', io.BytesIO(b'x'), 1)
            self.assertEqual(driver._request.call_args.args[1]['parent_file_id'], 'current')

    def test_multilevel_path_resolution_uses_exact_lookup_before_and_after_listing(self):
        driver = self.driver()
        components = [f'd{i}' for i in range(10)]
        matches = [dict(name=name, type='folder', file_id=f'id{index}') for index, name in enumerate(components)]
        driver._find_named = Mock(side_effect=[[item] for item in matches] * 2)
        driver._list_id = Mock(return_value=[dict(name='file', type='file', file_id='file-id')])
        result = driver.list('/' + '/'.join(components))
        self.assertEqual([entry['name'] for entry in result], ['file'])
        self.assertEqual(driver._find_named.call_count, 20)
        self.assertEqual(driver._list_id.call_count, 1)

    def test_relisting_unchanged_root_preserves_cached_descendants(self):
        state = ScanState()
        root = {'file_id': 'root'}
        child = {'name': 'child', 'type': 'folder', 'file_id': 'child-id'}
        state.record('/', root, [child])
        state.record('/child', child, [dict(name='file', type='file', file_id='file-id')])
        revision = state.revision
        self.assertTrue(state.record('/', root, [child], revision))
        self.assertIsNotNone(state.get('/child'))
        self.assertEqual(state.revision, revision)

    def test_list_rejects_entries_when_scan_revision_changes_mid_request(self):
        driver = self.driver()
        folder = dict(name='dir', type='folder', file_id='dir-id')
        driver._find_named = Mock(return_value=[folder])
        state = ScanState()
        state.record('/other', {'file_id': 'other'}, [])
        def list_and_mutate(parent_id):
            state.put('/other/file', {'file_id': 'written', 'type': 'file'})
            return [dict(name='stale', type='file', file_id='stale')]
        driver._list_id = Mock(side_effect=list_and_mutate)
        with driver.scan_scope(state), self.assertRaisesRegex(OSError, 'changed during scan'):
            driver.list('/dir')
        self.assertEqual(state.lookup('/other', 'file')[1][0]['file_id'], 'written')

    def test_list_endpoint_paginates_entries_and_empty_intermediate_page(self):
        driver = self.driver()
        driver._request.side_effect = [
            {'items': [dict(name='first', type='file', file_id='f1')], 'next_marker': 'page-2'},
            {'items': [], 'next_marker': 'page-3'},
            {'items': [dict(name='third', type='file', file_id='f3')], 'next_marker': ''},
        ]
        result = driver._fetch_list_id('parent')
        self.assertEqual([item['file_id'] for item in result], ['f1', 'f3'])
        self.assertEqual(driver._request.call_count, 3)
        self.assertEqual([call.args[1]['marker'] for call in driver._request.call_args_list],
                         ['', 'page-2', 'page-3'])

    def test_mkdir_uses_same_updated_at_duplicate_policy_as_resolve(self):
        driver = self.driver()
        older = dict(name='dir', type='folder', file_id='older', updated_at='2024-01-01')
        newer = dict(name='dir', type='folder', file_id='newer', updated_at='2025-01-01')
        driver._list_id = Mock(side_effect=[[newer, older], []])
        driver._request.side_effect = None
        driver._request.return_value = {'file_id': 'created'}
        driver.mkdir('/dir/sub')
        self.assertEqual(driver._request.call_args.args[1]['parent_file_id'], 'newer')
    def test_replaced_directory_invalidates_cached_descendants_before_entry_kind(self):
        driver = self.driver()
        rows = {
            'root': [dict(name='dir', type='folder', file_id='old-dir')],
            'old-dir': [dict(name='sub', type='folder', file_id='old-sub')],
            'old-sub': [dict(name='stale.txt', type='file', file_id='stale')],
            'new-dir': [dict(name='sub', type='folder', file_id='new-sub')],
            'new-sub': [dict(name='current.txt', type='file', file_id='current')],
        }
        driver._find_named = Mock(side_effect=lambda parent, name: [
            item for item in rows.get(parent, []) if item.get('name') == name])
        driver._list_id = Mock(side_effect=lambda parent: rows[parent])
        state = ScanState()
        with driver.scan_scope(state):
            driver.list('/dir')
            driver.list('/dir/sub')
            self.assertEqual(driver.entry_kind('/dir/sub/stale.txt'), 'file')
            rows['root'] = [dict(name='dir', type='folder', file_id='new-dir')]
            self.assertEqual([entry['name'] for entry in driver.list('/dir')], ['sub'])
            self.assertIsNone(driver.entry_kind('/dir/sub/stale.txt'))
            self.assertEqual(driver.entry_kind('/dir/sub/current.txt'), 'file')

    def test_replaced_directory_rejects_inflight_old_descendant_record(self):
        state = ScanState()
        state.record('/dir/sub', {'file_id': 'old-sub'}, [])
        stale_revision = state.revision
        state.record('/dir', {'file_id': 'old-dir'}, [dict(name='sub', type='folder', file_id='old-sub')])
        state.record('/dir', {'file_id': 'new-dir'}, [dict(name='sub', type='folder', file_id='new-sub')])
        state.record('/dir/sub', {'file_id': 'old-sub'}, [dict(name='stale.txt', type='file')], stale_revision)
        self.assertIsNone(state.get('/dir/sub'))

    def test_replaced_child_folder_invalidates_its_cached_subtree(self):
        state = ScanState()
        state.record('/dir', {'file_id': 'dir-id'}, [dict(name='sub', type='folder', file_id='old-sub')])
        state.record('/dir/sub', {'file_id': 'old-sub'}, [dict(name='stale.txt', type='file')])
        stale_revision = state.revision
        state.record('/dir', {'file_id': 'dir-id'}, [dict(name='sub', type='folder', file_id='new-sub')])
        self.assertIsNone(state.get('/dir/sub'))
        state.record('/dir/sub', {'file_id': 'old-sub'}, [dict(name='stale.txt', type='file')], stale_revision)
        self.assertIsNone(state.get('/dir/sub'))

    def test_parent_listing_change_rejects_not_yet_cached_child_listing(self):
        state = ScanState()
        state.record('/dir', {'file_id': 'dir-id'}, [dict(name='sub', type='folder', file_id='old-sub')])
        stale_revision = state.revision
        accepted = state.record('/dir', {'file_id': 'dir-id'},
                                [dict(name='sub', type='folder', file_id='new-sub')], stale_revision)
        self.assertTrue(accepted)
        self.assertNotEqual(state.revision, stale_revision)
        self.assertFalse(state.record('/dir/sub', {'file_id': 'old-sub'},
                                      [dict(name='stale.txt', type='file')], stale_revision))
        self.assertIsNone(state.get('/dir/sub'))

    def test_first_parent_listing_after_replacement_rejects_inflight_child(self):
        state = ScanState()
        state.record('/', {'file_id': 'root'}, [dict(name='d', type='folder', file_id='old-d')])
        old_revision = state.revision
        accepted = state.record('/d', {'file_id': 'new-d', 'type': 'folder'}, [], old_revision)
        self.assertTrue(accepted)
        self.assertNotEqual(state.revision, old_revision)
        self.assertFalse(state.record('/d/sub', {'file_id': 'old-sub', 'type': 'folder'},
                                      [dict(name='stale.txt', type='file')], old_revision))
        self.assertIsNone(state.get('/d/sub'))


    def test_named_search_follows_pagination_marker(self):
        driver = self.driver()
        driver._request.side_effect = [
            {'items': [dict(name='other', type='file', file_id='other')], 'next_marker': 'page-2'},
            {'items': [dict(name='wanted', type='folder', file_id='wanted')], 'next_marker': ''},
        ]
        matches = driver._find_named('parent', 'wanted')
        self.assertEqual([item['file_id'] for item in matches], ['wanted'])
        self.assertEqual(driver._request.call_count, 2)
        self.assertEqual([call.args[1]['marker'] for call in driver._request.call_args_list], ['', 'page-2'])


    def test_path_changed_during_listing_does_not_publish_rows(self):
        original = dict(name='dir', type='folder', file_id='old')
        for after in ([], [dict(original, file_id='new')]):
            with self.subTest(after=after):
                driver = self.driver()
                driver._find_named = Mock(side_effect=[[original], after])
                driver._list_id = Mock(return_value=[dict(name='stale', type='file', file_id='stale')])
                state = ScanState()
                state.record('/dir/child', {'file_id': 'child'}, [])
                collector = {}
                token = cloud_listing.set(collector)
                try:
                    with driver.scan_scope(state):
                        if not after:
                            with self.assertRaises(FileNotFoundError):
                                driver.list('/dir')
                        else:
                            with self.assertRaisesRegex(OSError, 'changed during scan'):
                                driver.list('/dir')
                finally:
                    cloud_listing.reset(token)
                self.assertIsNone(state.get('/dir'))
                self.assertIsNone(state.get('/dir/child'))
                self.assertEqual(collector, {})

    def test_failed_listing_cannot_leave_the_parent_reporting_an_old_kind(self):
        old = dict(name='d', type='folder', file_id='old')
        file = dict(old, type='file', file_id='file')
        replacement = dict(old, file_id='new')
        unavailable = AliyunAPIError('fixture unavailable', 'FixtureError')
        found, empty = {'items': [old]}, {'items': []}
        for phase, replies, current, error, kind in (
            ('initial lookup error', [unavailable], [file], AliyunAPIError, 'file'),
            ('listing error', [found, unavailable], [], AliyunAPIError, None),
            ('final lookup error', [found, empty, unavailable], [file], AliyunAPIError, 'file'),
            ('removed', [found, empty, empty, empty], [], FileNotFoundError, None),
            ('now a file', [found, empty, {'items': [file]}], [file], OSError, 'file'),
            ('different folder', [found, empty, {'items': [replacement]}], [replacement], OSError, 'dir'),
        ):
            with self.subTest(phase=phase):
                driver = self.driver()
                driver._request.side_effect = [found, *replies, {'items': current}]
                state = ScanState()
                with driver.scan_scope(state):
                    driver.list('/')
                    self.assertEqual(driver.entry_kind('/d'), 'dir')
                    with self.assertRaises(error):
                        driver.list('/d')
                    self.assertEqual(driver.entry_kind('/d'), kind)
                    self.assertEqual(state.lookup('/', 'd')[1], current)

    def test_failed_initial_path_resolution_invalidates_stale_descendant_listing(self):
        for current in ([], [dict(name='d', type='file', file_id='file-d')]):
            with self.subTest(current=current):
                driver = self.driver()
                state = ScanState()
                old_dir = dict(name='d', type='folder', file_id='old-d')
                state.record('/', {'file_id': 'root'}, [old_dir])
                state.record('/d', old_dir, [dict(name='old.txt', type='file', file_id='old-file')])
                driver._find_named = Mock(return_value=current)
                driver._list_id = Mock(return_value=[])
                with driver.scan_scope(state):
                    if current:
                        with self.assertRaises(NotADirectoryError):
                            driver.list('/d')
                    else:
                        with self.assertRaises(FileNotFoundError):
                            driver.list('/d')
                self.assertIsNone(state.get('/d'))
                with driver.scan_scope(state):
                    if current:
                        with self.assertRaises(NotADirectoryError):
                            driver.entry_kind('/d/old.txt')
                    else:
                        with self.assertRaises(FileNotFoundError):
                            driver.entry_kind('/d/old.txt')


    def test_missing_or_non_directory_path_fails_without_listing_stale_ids(self):
        for root_entries in ([], [dict(name='dir', type='file', file_id='file')]):
            with self.subTest(root_entries=root_entries):
                driver = self.driver()
                def search(endpoint, body):
                    return {'items': root_entries} if "name = 'dir'" in body.get('query', '') else {'items': []}
                driver._request.side_effect = search
                driver._find_named = Mock(side_effect=lambda parent, name:
                                           search('/adrive/v1.0/openFile/search', {'query': "parent_file_id = '{}' and name = '{}'".format(parent, name)})['items'])
                driver._list_id = Mock(return_value=[])
                with self.assertRaises((FileNotFoundError, NotADirectoryError)):
                    driver.list('/dir/child')
                self.assertEqual(driver._find_named.call_count, 1)
                self.assertLessEqual(driver._list_id.call_count, 1)

    def test_recursive_ten_level_scan_counts_search_and_list_requests(self):
        driver = self.driver()
        depth = 10
        rows = {'root': [dict(name='d0', type='folder', file_id='id0')]}
        for index in range(depth - 1):
            rows['id{}'.format(index)] = [dict(name='d{}'.format(index + 1), type='folder',
                                               file_id='id{}'.format(index + 1))]
        rows['id{}'.format(depth - 1)] = [dict(name='payload.bin', type='file', file_id='payload', size=1)]
        requests = []

        def request(endpoint, body):
            requests.append(endpoint)
            if endpoint.endswith('/search'):
                query = body['query']
                parent_id, name = query.split("'")[1::2]
                return {'items': [item for item in rows.get(parent_id, []) if item['name'] == name]}
            self.assertTrue(endpoint.endswith('/list'))
            return {'items': rows[body['parent_file_id']]}

        driver._request.side_effect = request

        def walk(path):
            for entry in driver.list(path):
                if entry['is_dir']:
                    walk(path.rstrip('/') + '/' + entry['name'])

        walk('/')
        list_requests = sum(endpoint.endswith('/list') for endpoint in requests)
        search_requests = sum(endpoint.endswith('/search') for endpoint in requests)
        self.assertEqual(list_requests, depth + 1)
        self.assertEqual(search_requests, depth * (depth + 1))
        self.assertEqual(len(requests), 1 + depth + depth * (depth + 1))


    def test_move_result_supplies_listing_kind_and_size(self):
        driver = self.driver()
        for is_dir in (False, True):
            for already_moved in (False, True):
                with self.subTest(is_dir=is_dir, already_moved=already_moved):
                    src = dict(name="item", file_id="f", type="folder" if is_dir else "file", size=2)
                    driver._resolve = Mock(side_effect=[src, dict(type="folder", file_id="dest")])
                    driver._list_id = Mock(return_value=[src] if already_moved else [])
                    driver._request = Mock()
                    result = driver.move_to("/item", driver, "/elsewhere/item")
                    self.assertEqual(result, dict(name="item", is_dir=is_dir, size=None if is_dir else 2))
                    self.assertEqual(driver._request.call_count, 0 if already_moved else 1)
