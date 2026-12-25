"""Refresh routing, destination provenance and notification regression tests.

The service layer is exercised with mocks so no OpenList instance, notification
channel or real data/ runtime state is touched.
"""
import os
import unittest
from unittest import mock

from common.LNG import G
from service.openlist.openlistClient import OpenListClient
from service.syncJob import taskService
from service.webhook import refreshService

JOB_BASE = {'id': 1, 'openlistId': 1, 'srcPath': '/sync/tools/', 'dstPath': '/B2/tools/:/R2/tools/:/oss/tools/',
            'remark': '对象存储tools'}
SYNC_TARGETS = {'SYNC_TV_TARGETS': '/115/videos/电视剧,/ODC/tv{max}/电视剧',
                'SYNC_MOV_TARGETS': '/115/videos/电影,/ODC/mov{max}/电影'}
REFRESH_ROOTS = {'SYNC_REFRESH_TV': '/115/videos/电视剧,/videos/电视剧',
                 'SYNC_REFRESH_MOV': '/115/videos/电影,/videos/电影'}


class RefreshAfterTaskTests(unittest.TestCase):
    def setUp(self):
        sources = {'TVsource': '/media/电视剧', 'MOVsource': '/media/电影'}
        for patcher in (mock.patch.dict(os.environ, sources, clear=True),
                        mock.patch.object(refreshService.openlistService, 'getClientById'),
                        mock.patch.object(refreshService.notifyService, 'getNotifyList',
                                          return_value=[{'id': 1}, {'id': 2, 'onlyFailed': True}]),
                        mock.patch.object(refreshService.notifyService, 'sendNotify'),
                        mock.patch.object(refreshService, '_recent_refresh', {})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_tools_without_matching_sync_targets_skips_all_post_task_listings_and_notifications(self):
        for targets in (SYNC_TARGETS, {}, {'SYNC_MOV_TARGETS': ' ,;: '}, {'SYNC_TV_TARGETS': '/B2'}):
            with self.subTest(targets=targets):
                calls = self.http_refresh(JOB_BASE, {**REFRESH_ROOTS, **targets})
                self.assertEqual(([], []), (calls, refreshService.notifyService.sendNotify.call_args_list))

    def test_four_successful_files_still_send_only_the_task_completion_notification(self):
        with mock.patch.dict(os.environ, {**SYNC_TARGETS, **REFRESH_ROOTS}), \
                mock.patch.object(taskService, 'jobMapper') as mapper, \
                mock.patch.object(taskService.jobLinkMapper, 'finishAndEnqueue', return_value=True) as finish, \
                mock.patch.object(taskService, 'syncStats'), \
                mock.patch.object(taskService.threading.Thread, 'start', lambda thread: thread.run()):
            mapper.getJobByTaskId.return_value = JOB_BASE
            taskService.updateJobTaskStatus(1, 2, taskList={2: [{'fileSize': 1}] * 4, 7: [], -1: []})
        finish.assert_called_once_with(1, 2, None, mock.ANY)
        title = G('task_end_msg_title').format(JOB_BASE['remark'] + ': ' + G('task_status')[2])
        content = G('task_end_msg_content').format(JOB_BASE['srcPath'], JOB_BASE['dstPath'].replace(':', '、'), 4, 4, 0)
        refreshService.notifyService.sendNotify.assert_called_once_with({'id': 1}, title, content, False)

    def test_no_usable_refresh_roots_skips_even_a_possible_dynamic_target_lookup(self):
        job = dict(JOB_BASE, dstPath='/115/disk7/电影/Film', remark='Film')
        for roots in (None, '', '  ', ' ,;: '):
            with self.subTest(roots=roots):
                env = {'SYNC_MOV_TARGETS': '/115/disk{max}/电影', 'SYNC_REFRESH_TV': '/wrong-kind'}
                if roots is not None:
                    env['SYNC_REFRESH_MOV'] = roots
                calls = self.http_refresh(job, env, directories={'/115': ['disk7']})
                self.assertEqual(([], []), (calls, refreshService.notifyService.sendNotify.call_args_list))

    def test_short_source_path_does_not_produce_second_level_segment(self):
        env = {'SYNC_MOV_TARGETS': '/B2', 'SYNC_REFRESH_MOV': '/view'}
        self.assertEqual(['/view/对象存储tools'], self.http_refresh(JOB_BASE, env))

    def test_movie_match_refreshes_only_the_configured_movie_paths(self):
        paths = ['/115/videos/电影/2024/某电影', '/videos/电影/2024/某电影']
        job = dict(JOB_BASE, srcPath='/media/电影/2024/某电影/',
                   dstPath=paths[0] + '/:' + JOB_BASE['dstPath'], remark='某电影')
        self.assertEqual(paths, self.http_refresh(job, {**SYNC_TARGETS, **REFRESH_ROOTS}))
        self.assert_notified(ok=paths)

    def test_tv_match_lists_only_the_configured_show_paths_and_refreshes_their_seasons(self):
        shows = ['/115/videos/电视剧/国产/某剧', '/videos/电视剧/国产/某剧']
        seasons = [shows[0] + '/Season 1', shows[0] + '/Season 2', shows[1] + '/Season 3']
        job = dict(JOB_BASE, srcPath='/media/电视剧/国产/某剧/',
                   dstPath=shows[0] + '/:' + JOB_BASE['dstPath'], remark='某剧')
        directories = {shows[0]: ['Season 2', 'Extras', 'Season 1'], shows[1]: ['Season 3']}
        calls = self.http_refresh(job, {**SYNC_TARGETS, **REFRESH_ROOTS}, directories=directories)
        self.assertEqual(shows + seasons, calls)
        self.assert_notified(ok=seasons)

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
        job = dict(JOB_BASE, remark='tools')
        calls = self.http_refresh(job, {'SYNC_MOV_TARGETS': '/R2', 'SYNC_REFRESH_MOV': '/R2,/view'},
                                  errors={'/R2/tools': (404, 'object not found')})
        self.assertEqual(['/R2/tools', '/view/tools'], calls)
        self.assert_notified(failed=[('/R2/tools', '404 storage entry not found')])

    def test_only_optional_missing_is_covered_for_both_error_spellings(self):
        job = dict(JOB_BASE, dstPath='/store/Film', remark='Film')
        env = {'SYNC_MOV_TARGETS': '/store', 'SYNC_REFRESH_MOV': '/view,/index'}
        for error in [(404, 'missing'), (500, 'driver：Object Not Found')]:
            with self.subTest(error=error):
                self.http_refresh(job, env, errors={'/view/Film': error})
                self.assert_notified(ok=['/index/Film'])

    def test_other_optional_error_is_not_filtered_even_if_another_candidate_succeeds(self):
        job = dict(JOB_BASE, dstPath='/store/Film', remark='Film')
        env = {'SYNC_MOV_TARGETS': '/store', 'SYNC_REFRESH_MOV': '/view,/index,/store'}
        other_error = 'storage entry not found in index: permission denied'
        self.http_refresh(job, env, errors={'/view/Film': (404, 'missing'), '/index/Film': (500, other_error)})
        self.assert_notified(failed=[('/index/Film', G('openlist_fail_code_reason').format(500, other_error))])

    def test_all_failed_reports_each_optional_and_actual_path(self):
        job = dict(JOB_BASE, dstPath='/store/Film', remark='Film')
        env = {'SYNC_MOV_TARGETS': '/store', 'SYNC_REFRESH_MOV': '/view,/index,/store'}
        paths = ['/view/Film', '/index/Film', '/store/Film']
        self.http_refresh(job, env, errors=dict.fromkeys(paths, (404, 'missing')))
        self.assert_notified(failed=[(p, '404 storage entry not found') for p in paths])

    def test_normalized_destination_wins_over_environment_candidate_seen_first(self):
        job = dict(JOB_BASE, dstPath='/store/Film/:/store//Film:/other/Film', remark='Film')
        calls = self.http_refresh(job, {'SYNC_MOV_TARGETS': '/store/', 'SYNC_REFRESH_MOV': '/store/,/store//;/view'},
                                  errors={'/store/Film': (404, 'not found')})
        self.assertEqual(['/store/Film', '/view/Film'], calls)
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

    def test_explicit_sync_tv_season_404_requires_its_exact_destination_parent(self):
        root = '/115/videos/电视剧'
        show = root + '/某剧'
        primary, backup = show + '/Season 1', '/videos/电视剧/某剧/Season 1'
        env = {'SYNC_TV_TARGETS': root, 'SYNC_REFRESH_TV': REFRESH_ROOTS['SYNC_REFRESH_TV']}
        for dst, missing, required in [(show + '/', primary, True), (show + '/', backup, False),
                                       ('/115//videos/电视剧/某剧//', primary, True),
                                       (root + '/某/', primary, False), (root + '/', primary, False)]:
            with self.subTest(dst=dst, missing=missing):
                job = dict(JOB_BASE, srcPath='/media/电视剧/某剧/', dstPath=dst, remark='Season 1')
                calls = self.http_refresh(job, env, errors={missing: (404, 'not found')})
                self.assertEqual([primary, backup], calls)
                if required:
                    self.assert_notified(failed=[(missing, '404 storage entry not found')])
                else:
                    self.assert_notified(ok=[primary if missing == backup else backup])

    def test_actual_parent_does_not_make_dst_movies_or_nonseason_children_required(self):
        for mode, kind, source, name in [('DST', 'TV', '/media/电视剧', 'Season 1'),
                                         ('SYNC', 'MOV', '/media/电影', 'Season 1'),
                                         ('SYNC', 'TV', '/media/电视剧', 'Season 1 Extras')]:
            with self.subTest(mode=mode, kind=kind, name=name):
                job = dict(JOB_BASE, srcPath=source + '/Show/', dstPath='/primary/Show/', remark=name)
                env = {f'{mode}_{kind}_TARGETS': '/primary', f'{mode}_REFRESH_{kind}': '/primary,/backup'}
                primary, backup = '/primary/Show/' + name, '/backup/Show/' + name
                calls = self.http_refresh(job, env, errors={primary: (404, 'not found')})
                self.assertEqual({primary, backup}, set(calls))
                self.assert_notified(ok=[backup])

    def test_season_inherits_real_destination_and_merges_with_an_explicit_season(self):
        env = {'SYNC_TV_TARGETS': '/R2', 'SYNC_REFRESH_TV': '/view,/index,/R2'}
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
                    expected = []
                else:
                    expected = ['/sync-view/Film']
                self.assertEqual(expected, self.http_refresh(job, env))

    def test_unrelated_disk_templates_make_no_openlist_requests_to_that_disk(self):
        env = dict.fromkeys(('DST_MOV_TARGETS', 'SYNC_MOV_TARGETS'), '/115/disk{max}/movies')
        env['SYNC_REFRESH_MOV'] = '/ODC/mov{max}/电影'
        self.assertEqual([], self.http_refresh(JOB_BASE, env))
        refreshService.notifyService.sendNotify.assert_not_called()

    def test_confirmed_dst_does_not_probe_other_possible_sync_destination(self):
        env = {'DST_MOV_TARGETS': '/local/movies', 'DST_REFRESH_MOV': '/dst-view',
               'SYNC_MOV_TARGETS': '/115/disk{max}/movies', 'SYNC_REFRESH_MOV': '/sync-view'}
        job = dict(JOB_BASE, dstPath='/local/movies/Film:/115/disk7/movies/Film', remark='Film')
        self.assertEqual(['/dst-view/Film'], self.http_refresh(job, env))

    def test_dynamic_root_probes_only_possible_matches_and_uses_the_actual_maximum(self):
        env = {'SYNC_MOV_TARGETS': '/115/disk{max}/movies', 'SYNC_REFRESH_MOV': '/view'}
        for dst, expected in [('/115/disk10/movies/Film', ['/115', '/view/Film']),
                              ('/115/disk2/movies/Film', ['/115']), ('/115/disk10/movies-old/Film', [])]:
            with self.subTest(dst=dst):
                job = dict(JOB_BASE, dstPath=dst, remark='Film')
                self.assertEqual(expected, self.http_refresh(job, env, directories={'/115': ['disk2', 'disk10']}))
                if '/view/Film' in expected:
                    self.assert_notified(ok=['/view/Film'])
                else:
                    refreshService.notifyService.sendNotify.assert_not_called()

    def test_source_beside_media_root_cannot_inject_second_level_into_matched_refresh(self):
        env = {'MOVsource': '/media', 'SYNC_MOV_TARGETS': '/R2', 'SYNC_REFRESH_MOV': '/view'}
        job = dict(JOB_BASE, srcPath='/media-old/2024/Film', dstPath='/R2/Film', remark='Film')
        self.assertEqual(['/view/Film'], self.http_refresh(job, env))


if __name__ == '__main__':
    unittest.main()
