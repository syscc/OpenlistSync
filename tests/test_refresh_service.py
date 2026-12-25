"""Refresh routing, destination provenance and notification regression tests.

The service layer is exercised with mocks so no OpenList instance, notification
channel or real data/ runtime state is touched.
"""
import os
import unittest
from unittest import mock

from common.LNG import G
from service.openlist.openlistClient import OpenListClient
from service.webhook import refreshService

JOB_BASE = {'id': 1, 'openlistId': 1, 'srcPath': '/sync/tools', 'dstPath': '/B2/tools:/R2/tools:/oss/tools',
            'remark': '对象存储tools'}
ENV = {
    'TVsource': '/media/电视剧',
    'MOVsource': '/media/电影',
    'SYNC_MOV_TARGETS': '/115/videos/电影,/ODC/mov{max}/电影',
    'SYNC_REFRESH_MOV': '/115/videos/电影,/ODC/mov{max}/电影,/videos/电影',
}


class RefreshAfterTaskTests(unittest.TestCase):
    def setUp(self):
        self.client = mock.Mock()
        self.client.filePathList.return_value = []
        self.env = mock.patch.dict(os.environ, ENV, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        for patcher in (mock.patch.object(refreshService.openlistService, 'getClientById', return_value=self.client),
                        mock.patch.object(refreshService.notifyService, 'getNotifyList',
                                          return_value=[{'id': 1}, {'id': 2, 'onlyFailed': True}]),
                        mock.patch.object(refreshService.notifyService, 'sendNotify'),
                        mock.patch.object(refreshService, '_recent_refresh', {})):
            patcher.start()
            self.addCleanup(patcher.stop)
        refreshService._recent_refresh.clear()
        self.sent = {}

    def run_refresh(self, job, status=2, fail_paths=()):
        calls = []

        def fake_refresh(client, path):
            calls.append(path)
            if path in fail_paths:
                return False, '404 storage entry not found'
            return True, None

        with mock.patch.object(refreshService, '_refresh_path', side_effect=fake_refresh):
            refreshService.refresh_after_task(job, status)
        for call in refreshService.notifyService.sendNotify.call_args_list:
            self.sent = {'title': call.args[1], 'content': call.args[2]}
        return calls

    def test_job_outside_sync_targets_refreshes_only_its_destinations(self):
        calls = self.run_refresh(dict(JOB_BASE))
        self.assertEqual(['/B2/tools/', '/R2/tools/', '/oss/tools/'], calls)
        self.assertEqual(G('refresh_success_title'), self.sent['title'])

    def test_short_source_path_does_not_produce_second_level_segment(self):
        calls = self.run_refresh(dict(JOB_BASE))
        self.assertFalse([p for p in calls if '/s/' in p], calls)

    def test_job_inside_sync_targets_uses_sync_refresh_paths(self):
        job = dict(JOB_BASE, srcPath='/media/电影/2024/某电影', dstPath='/115/videos/电影/2024/某电影', remark='某电影')
        calls = self.run_refresh(job)
        self.assertIn('/115/videos/电影/2024/某电影/', calls)
        self.assertIn('/videos/电影/2024/某电影/', calls)

    def test_sync_refresh_paths_kept_when_sync_targets_not_configured(self):
        with mock.patch.dict(os.environ, {'SYNC_MOV_TARGETS': ''}):
            calls = self.run_refresh(dict(JOB_BASE))
        self.assertIn('/115/videos/电影/对象存储tools/', calls)
        self.assertIn('/oss/tools/', calls)

    def test_storage_entry_404_is_filtered_when_another_path_succeeds(self):
        job = dict(JOB_BASE, srcPath='/media/电影/某电影', dstPath='/115/videos/电影/某电影', remark='某电影')
        calls = self.run_refresh(job, fail_paths=('/videos/电影/某电影/',))
        self.assertIn('/videos/电影/某电影/', calls)
        self.assertEqual(G('refresh_success_title'), self.sent['title'])

    def http_refresh(self, job, env, *, directories=None, errors=None):
        """Exercise both filePathList and fileListApi through the real OpenList response parser."""
        url = 'http://openlist.invalid'
        directories, errors = directories or {}, errors or {}

        def respond(method, endpoint, *, json, **kwargs):
            if (method, endpoint) == ('get', url + '/api/me'):
                data = {'username': 'test'}
            else:
                path = json['path'].rstrip('/') or '/'
                if path in errors:
                    code, message = errors[path]
                    return mock.Mock(status_code=200, json=lambda: {'code': code, 'message': message})
                children = [{'name': name, 'is_dir': True} for name in directories.get(path, ())]
                data = {'content': children, 'total': len(children)}
            return mock.Mock(status_code=200, json=lambda: {'code': 200, 'data': data})

        refreshService._recent_refresh.clear()
        refreshService.notifyService.sendNotify.reset_mock()
        with mock.patch.dict(os.environ, env), \
                mock.patch('service.openlist.openlistClient.requests.Session.request', side_effect=respond) as http:
            refreshService.openlistService.getClientById.return_value = OpenListClient(url, None)
            refreshService.refresh_after_task(job, 2)
        self.assertEqual(('get', url + '/api/me'), http.call_args_list[0].args)
        for call in http.call_args_list[1:]:
            self.assertEqual(('post', url + '/api/fs/list'), call.args)
        return [call.kwargs['json']['path'].rstrip('/') or '/' for call in http.call_args_list[1:]]

    def assert_notified(self, *, ok=(), failed=()):
        if failed:
            title = G('refresh_failure_title')
            content = G('refresh_failure_content').format('\n'.join(f'{p}/ ❌ {msg}' for p, msg in failed))
            channels = [{'id': 1}, {'id': 2, 'onlyFailed': True}]
        else:
            title = G('refresh_success_title')
            content = G('refresh_success_content').format('\n'.join(p + '/' for p in ok))
            channels = [{'id': 1}]
        self.assertEqual([mock.call(channel, title, content, False) for channel in channels],
                         refreshService.notifyService.sendNotify.call_args_list)

    def test_missing_real_destination_notifies_both_channels_despite_success(self):
        self.http_refresh(JOB_BASE, {}, errors={'/R2/tools': (404, 'object not found')})
        self.assert_notified(failed=[('/R2/tools', '404 storage entry not found')])

    def test_only_optional_missing_is_covered_for_both_error_spellings(self):
        job = dict(JOB_BASE, dstPath='/store/Film', remark='Film')
        env = {'SYNC_MOV_TARGETS': '/store', 'SYNC_REFRESH_MOV': '/view,/index'}
        for error in [(404, 'missing'), (500, 'driver：Object Not Found')]:
            with self.subTest(error=error):
                self.http_refresh(job, env, errors={'/view/Film': error})
                self.assert_notified(ok=['/index/Film', '/store/Film'])

    def test_other_optional_error_is_not_filtered_even_if_another_candidate_succeeds(self):
        job = dict(JOB_BASE, dstPath='/store/Film', remark='Film')
        env = {'SYNC_MOV_TARGETS': '/store', 'SYNC_REFRESH_MOV': '/view,/index'}
        other_error = 'storage entry not found in index: permission denied'
        self.http_refresh(job, env, errors={'/view/Film': (404, 'missing'), '/index/Film': (500, other_error)})
        self.assert_notified(failed=[('/index/Film', G('openlist_fail_code_reason').format(500, other_error))])

    def test_all_failed_reports_each_optional_and_actual_path(self):
        job = dict(JOB_BASE, dstPath='/store/Film', remark='Film')
        env = {'SYNC_MOV_TARGETS': '/store', 'SYNC_REFRESH_MOV': '/view,/index'}
        paths = ['/view/Film', '/index/Film', '/store/Film']
        self.http_refresh(job, env, errors=dict.fromkeys(paths, (404, 'missing')))
        self.assert_notified(failed=[(p, '404 storage entry not found') for p in paths])

    def test_normalized_destination_wins_over_environment_candidate_seen_first(self):
        job = dict(JOB_BASE, dstPath='/store/Film/:/store//Film:/other/Film', remark='Film')
        calls = self.http_refresh(job, {'SYNC_MOV_TARGETS': '/store', 'SYNC_REFRESH_MOV': '/store'},
                                  errors={'/store/Film': (404, 'not found')})
        self.assertEqual(['/store/Film', '/other/Film'], calls)
        self.assert_notified(failed=[('/store/Film', '404 storage entry not found')])

    def test_dst_only_refreshes_its_own_candidates_but_recognizes_a_real_path(self):
        job = dict(JOB_BASE, dstPath='/target/Film:/other/Film', remark='Film')
        env = {'DST_MOV_TARGETS': '/target', 'DST_REFRESH_MOV': '/view,/target'}
        calls = self.http_refresh(job, env, errors={'/target/Film': (404, 'not found')})
        self.assertEqual(['/view/Film', '/target/Film'], calls)
        self.assert_notified(failed=[('/target/Film', '404 storage entry not found')])

    def test_default_dst_refresh_remains_on_media_source_not_job_destinations(self):
        job = dict(JOB_BASE, srcPath='/media/电影/2024/Film', dstPath='/target/Film:/other/Film', remark='Film')
        self.assertEqual(['/media/电影/2024/Film'], self.http_refresh(job, {'DST_MOV_TARGETS': '/target'}))

    def test_season_inherits_real_destination_and_merges_with_an_explicit_season(self):
        env = {'SYNC_TV_TARGETS': '/R2', 'SYNC_REFRESH_TV': '/view,/index'}
        job = dict(JOB_BASE, srcPath='/media/电视剧/Show',
                   dstPath='/R2/Show:/index/Show/Season 1:/B2/Show', remark='Show')
        parents = {'/view/Show': ['Season 1'], '/index/Show': ['Season 1'], '/R2/Show': ['Season 1', 'Season 2']}
        optional, merged, required = [p + '/Season 1' for p in parents]
        calls = self.http_refresh(job, env, directories=parents,
                                  errors=dict.fromkeys([optional, merged, required], (404, 'not found')))
        self.assertEqual(1, calls.count(merged))
        self.assertIn('/R2/Show/Season 2', calls)
        self.assert_notified(failed=[(merged, '404 storage entry not found'), (required, '404 storage entry not found')])

    def test_dst_and_sync_match_whole_roots_and_descendants_not_siblings(self):
        env = {'DST_MOV_TARGETS': '/115/videos/', 'DST_REFRESH_MOV': '/dst-view',
               'SYNC_MOV_TARGETS': '/115', 'SYNC_REFRESH_MOV': '/sync-view'}
        for dst in ('/115/videos', '/115/videos/', '/115/videos/Film', '/115/videos-old', '/115', '/115/', '/115-old'):
            with self.subTest(dst=dst):
                job = dict(JOB_BASE, dstPath=dst, remark='Film')
                if dst in ('/115/videos', '/115/videos/', '/115/videos/Film'):
                    expected = ['/dst-view/Film']
                elif dst == '/115-old':
                    expected = [dst]
                else:
                    expected = ['/sync-view/Film', dst.rstrip('/')]
                self.assertEqual(expected, self.http_refresh(job, env))

    def test_unrelated_disk_templates_make_no_openlist_requests_to_that_disk(self):
        env = dict.fromkeys(('DST_MOV_TARGETS', 'SYNC_MOV_TARGETS'), '/115/disk{max}/movies')
        self.assertEqual(['/B2/tools', '/R2/tools', '/oss/tools'], self.http_refresh(JOB_BASE, env))

    def test_confirmed_dst_does_not_probe_other_possible_sync_destination(self):
        env = {'DST_MOV_TARGETS': '/local/movies', 'DST_REFRESH_MOV': '/dst-view',
               'SYNC_MOV_TARGETS': '/115/disk{max}/movies', 'SYNC_REFRESH_MOV': '/sync-view'}
        job = dict(JOB_BASE, dstPath='/local/movies/Film:/115/disk7/movies/Film', remark='Film')
        self.assertEqual(['/dst-view/Film'], self.http_refresh(job, env))

    def test_dynamic_root_probes_only_possible_matches_and_uses_the_actual_maximum(self):
        env = {'SYNC_MOV_TARGETS': '/115/disk{max}/movies', 'SYNC_REFRESH_MOV': '/view'}
        for dst, extra in [('/115/disk10/movies/Film', ['/115', '/view/Film']),
                           ('/115/disk2/movies/Film', ['/115']), ('/115/disk10/movies-old/Film', [])]:
            with self.subTest(dst=dst):
                job = dict(JOB_BASE, dstPath=dst, remark='Film')
                self.assertEqual(extra + [dst], self.http_refresh(job, env, directories={'/115': ['disk2', 'disk10']}))

    def test_source_beside_media_root_cannot_inject_second_level_into_matched_refresh(self):
        env = {'MOVsource': '/media', 'SYNC_MOV_TARGETS': '/R2', 'SYNC_REFRESH_MOV': '/view'}
        job = dict(JOB_BASE, srcPath='/media-old/2024/Film', dstPath='/R2/Film', remark='Film')
        self.assertEqual(['/view/Film', '/R2/Film'], self.http_refresh(job, env))


if __name__ == '__main__':
    unittest.main()
