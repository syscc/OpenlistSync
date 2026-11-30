import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { draftConfig, mountConfigUnchanged, mountPayload } from '../src/utils/storageMount.js';
import { alternateBrowseRoot, remoteBrowsePage, remoteBrowseRequest, remoteCreatedDirectory, remoteFullPath, remoteMkdirRequest, remoteSelectionPath, runFolderCreate } from '../src/utils/directoryPicker.js';
import { parseSize } from '../src/utils/utils.js';

const read = name => readFileSync(new URL(`../src/${name}`, import.meta.url), 'utf8');

test('mount policy defaults and legacy mount rows survive independent policy updates', () => {
  const created = mountPayload({ engineId: 2, name: 'media', driverType: 'smb', config: draftConfig('smb') });
  assert.equal(created.cacheDays, 30);
  assert.deepEqual(mountPayload({ id: 8, cacheDays: -1, copyConcurrency: 3, driverType: 'crypt' }),
    { id: 8, cacheDays: -1, copyConcurrency: 3 });
  const legacy = { id: 10, driverType: 'smb', config: { host: 'nas' } };
  const unchanged = { ...legacy, cacheDays: 7, copyConcurrency: 4, config: draftConfig('smb', legacy.config) };
  assert.equal(mountConfigUnchanged('smb', legacy, unchanged), true);
  assert.deepEqual(mountPayload({ ...unchanged, configUnchanged: true }), { id: 10, cacheDays: 7, copyConcurrency: 4 });
});

test('Aliyun rapid-upload threshold migrates old MB values and keeps explicit units', () => {
  assert.deepEqual(draftConfig('aliyun', { rapid_upload_min_mb: 42 }).rapid_upload_threshold, { value: 42, unit: 'MB' });
  const config = draftConfig('aliyun', { rapid_upload: false, rapid_upload_threshold: { value: 512, unit: 'KB' } });
  assert.equal(config.rapid_upload, false);
  assert.deepEqual(config.rapid_upload_threshold, { value: 512, unit: 'KB' });
  const payload = mountPayload({ engineId: 1, name: 'cloud', driverType: 'aliyun', config });
  assert.deepEqual(payload.config.rapid_upload_threshold, { value: 512, unit: 'KB' });
});

test('remote directory creation is wired only for supported remote/cloud pickers; runtime stats remain opt-in', () => {
  const mount = read('views/pages/engine/MountEditor.vue');
  assert.match(mount, /storageAction\("remoteBrowse"/);
  assert.match(mount, /storageAction\("remoteMkdir"/);
  assert.match(mount, /storageAction\("aliyunMkdir"/);
  assert.match(mount, /storageAction\("backingBrowse"/);
  assert.match(mount, /storageAction\("backingMkdir"/);
  assert.match(mount, /cryptBacking\.configVersion/);
  assert.doesNotMatch(mount, /openlistMkdir/);
  assert.match(mount, /:create=/);
  assert.match(mount, /:switch-root=/);
  const settings = read('views/pages/setting/RuntimeSettings.vue');
  assert.match(settings, /anonymous_stats: false/);
  assert.match(settings, /settings\.anonymous_stats/);
});

test('remote browsing starts at physical root, uses response directories, and preserves nested browse base', () => {
  const request = remoteBrowseRequest('smb', { engineId: 1, mountId: 4 }, { host: 'fixture', root_path: '/share' }, { path: '/nested', browseBase: '/' });
  assert.equal(request.path, '/nested');
  assert.equal(request.config.root_path, '/');
  const page = remoteBrowsePage({ directories: [{ name: 'child' }] }, { path: '/nested', browseBase: '/' });
  assert.deepEqual(page.current, { path: '/nested', browseBase: '/', displayPath: '/nested' });
  assert.deepEqual(page.directories[0], { name: 'child', path: '/nested/child', browseBase: '/' });
  assert.equal(remoteFullPath('/', '/nested/child'), '/nested/child');
  assert.equal(remoteSelectionPath({ browseBase: '/nested', path: '/child' }), '/nested/child');
  assert.deepEqual(remoteMkdirRequest('smb', { engineId: 1 }, { host: 'fixture' }, { path: '/nested', browseBase: '/' }, 'created'), {
    engineId: 1, driverType: 'smb', config: { host: 'fixture', root_path: '/' }, path: '/nested', name: 'created',
  });
  const afterSwitch = remoteBrowsePage({ directories: [{ name: 'child' }] }, { path: '/', browseBase: '/nested' });
  assert.equal(remoteSelectionPath(afterSwitch.directories[0]), '/nested/child');
  const switched = alternateBrowseRoot({path: '/', browseBase: '/'}, '/nested');
  assert.deepEqual(remoteBrowseRequest('smb', {}, {}, switched), { driverType: 'smb', config: { root_path: '/nested' }, path: '/' });
  assert.deepEqual(alternateBrowseRoot(switched, '/nested'), {path: '/', browseBase: '/'});
});

test('folder creation selects the returned child and ignores a response after page expiry', async () => {
  const parent = { path: '/nested', browseBase: '/' };
  const created = remoteCreatedDirectory({ directory: { name: 'new', path: '/nested/new' } }, parent, 'new');
  assert.equal(created.path, '/nested/new');
  let selected;
  let current = true;
  await runFolderCreate({ create: async () => created, parent, name: 'new', isCurrent: () => current, select: value => { selected = value; } });
  assert.equal(selected, created);
  selected = null;
  let resolveCreate;
  const pendingCreate = runFolderCreate({ create: () => new Promise(resolve => { resolveCreate = resolve; }), parent, name: 'new',
    isCurrent: () => current, select: value => { selected = value; } });
  current = false;
  resolveCreate(created);
  await pendingCreate;
  assert.equal(selected, null);
});

test('task file-size history already renders adaptive units', () => {
  assert.equal(parseSize(1024), '1 KB');
  assert.equal(parseSize(1024 ** 2), '1 MB');
  assert.match(read('views/pages/home/components/taskHistoryStats.vue'), /parseSize\(/);
});
