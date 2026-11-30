import assert from 'node:assert/strict';
import { Buffer } from 'node:buffer';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { draftConfig, engineLabel, isBuiltin, isProtected, mountConfigUnchanged, mountPayload, safeSegment, supportedTypes } from '../src/utils/storageMount.js';
import { successfulFileTotals, taskDetailQuery } from '../src/utils/taskDetailQuery.js';

const read = name => readFileSync(new URL(`../src/${name}`, import.meta.url), 'utf8');

test('only returned, understood drivers can be added; a system row never becomes an editable OpenList', () => {
  assert.deepEqual(supportedTypes(['ftp', 'mock-driver', 'crypt']), ['ftp', 'crypt']);
  assert.deepEqual(supportedTypes(null), []);
  for (const row of [{ engineType: 'builtin' }, { systemKey: 'builtin' }, { protected: 1 }]) assert.ok(isProtected(row));
  const external = { engineType: 'external', protected: 0, url: 'http://example.invalid', remark: 'archive' };
  assert.equal(isBuiltin(external), false); assert.equal(isProtected(external), false);
  assert.equal(engineLabel(external, key => key), 'http://example.invalid · archive');
  assert.equal(isBuiltin({ engineType: 'builtin', protected: 1 }), false);
  assert.equal(engineLabel({ engineType: 'builtin', systemKey: 'builtin', protected: 1, url: '' }, key => key), 'engine.builtin');
});

test('editing even a malformed unmasked listing never initializes credential controls from the server', () => {
  for (const [type, keys] of Object.entries({ smb: ['password'], ftp: ['password'], sftp: ['password', 'private_key', 'private_key_passphrase'],
    crypt: ['encryption_key'], aliyun: ['client_secret', 'refresh_token', 'refresh_proof', 'access_token'] })) {
    const fields = Object.fromEntries(keys.map(key => [key, 'example']));
    const draft = draftConfig(type, { ...fields, garbage: 'ignore' });
    for (const key of keys) assert.equal(draft[key], '', `${type}.${key}`);
    assert.equal('garbage' in draft, false);
  }
  assert.equal(draftConfig('aliyun', { client_id: 'demo' }).auth_mode, 'direct');
  assert.equal(draftConfig('aliyun', { rapid_upload: false }).rapid_upload, false);
});

test('saved crypt updates only concurrency; ordinary updates carry version and driver-specific config', () => {
  const crypt = { id: 8, engineId: 1, name: 'safe', driverType: 'crypt', copyConcurrency: 3, config: { ...draftConfig('crypt'), target_mount_id: 4, encryption_key: 'synthetic' } };
  assert.deepEqual(mountPayload(crypt), { id: 8, cacheDays: 30, copyConcurrency: 3 });
  const created = mountPayload({ ...crypt, id: undefined });
  assert.equal(created.config.encryption_key, 'synthetic'); assert.ok(!('id' in created));
  const config = { ...draftConfig('smb'), share: 'photos', encryption_key: 'wrong-driver' };
  const edited = mountPayload({ ...crypt, name: '  media  ', driverType: 'smb', configVersion: 4, config });
  assert.equal(edited.configVersion, 4); assert.equal(edited.name, 'media'); assert.ok(!('encryption_key' in edited.config));
  assert.equal(edited.config.password, ''); assert.equal(edited.config.share, 'photos');
  const smb = { id: 10, driverType: 'smb', config: draftConfig('smb', { host: 'nas', share: 'media' }) };
  assert.equal(mountConfigUnchanged('smb', smb, { config: { ...smb.config } }), true);
  assert.deepEqual(mountPayload({ ...smb, configUnchanged: true, copyConcurrency: 2 }), { id: 10, cacheDays: 30, copyConcurrency: 2 });
  assert.equal(mountConfigUnchanged('smb', smb, { config: { ...smb.config, share: 'other' } }), false);
});

test('folder names from listings and prompts cannot introduce path components', () => {
  for (const value of ['.', '..', 'a/b', 'a\\b', '\u0000dir', ' ', null]) assert.equal(safeSegment(value), false);
  assert.equal(safeSegment('2025 年'), true);
});

test('storage adapter keeps query actions and mutation bodies on the configured authenticated /svr client', async () => {
  const adapter = read('api/storage.js').replace('import request from "@/utils/request";', 'const request = options => options;');
  const api = await import(`data:text/javascript;base64,${Buffer.from(adapter).toString('base64')}`);
  const base = { url: '/storage', headers: { isMask: false } };
  const expected = (method, field, value) => ({ ...base, method, [field]: value });
  assert.deepEqual(api.storageTypes(), expected('get', 'params', { types: 1 }));
  assert.deepEqual(api.storageList(9), expected('get', 'params', { engineId: 9 }));
  assert.deepEqual(api.storageLocalBrowse('/example'), expected('get', 'params', { action: 'localBrowse', path: '/example' }));
  assert.deepEqual(api.storageSmbDiscover(), expected('get', 'params', { action: 'smbDiscover' }));
  for (const action of ['smbShares', 'sftpTest', 'sftpBrowse', 'remoteBrowse', 'remoteMkdir', 'aliyunBrowse', 'aliyunMkdir', 'aliyunAuthStart', 'aliyunAuthPoll', 'fileList', 'fileMove', 'fileRename', 'fileTask', 'fileCancel']) {
    assert.deepEqual(api.storageAction(action, { engineId: 9 }), expected('post', 'data', { action, engineId: 9 }));
  }
  assert.deepEqual(api.storageCreate({ name: 'example' }), expected('post', 'data', { name: 'example' }));
  assert.deepEqual(api.storageUpdate({ id: 8, copyConcurrency: 2 }), expected('put', 'data', { id: 8, copyConcurrency: 2 }));
  assert.deepEqual(api.storageRemove(8), expected('delete', 'data', { id: 8 }));
});

test('instant upload is an optional GET filter and a subset of successful files', () => {
  const params = { taskId: 3, pageNum: 1, status: null, type: 0, rapidUpload: 0 };
  assert.deepEqual(taskDetailQuery(params), { taskId: 3, pageNum: 1, type: 0 });
  assert.deepEqual(taskDetailQuery({ ...params, rapidUpload: 1 }), { taskId: 3, pageNum: 1, type: 0, rapidUpload: 1 });
  const groups = { copy: { count: 2, size: 200 }, move: { count: 1, size: 4 }, failed: { count: 4, size: 40 }, rapidUpload: { count: 1, size: 150 } };
  assert.deepEqual(successfulFileTotals(groups), { count: 3, size: 204 });
  assert.deepEqual(successfulFileTotals(undefined), { count: 0, size: 0 });
});
