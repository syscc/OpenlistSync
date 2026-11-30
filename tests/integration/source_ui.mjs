// Source-only E2E. Optional PLAYWRIGHT_MODULE and OPENLISTSYNC_TEST_PYTHON point at local installations.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { once } from 'node:events';
import { mkdtemp, mkdir, readFile, rm, stat } from 'node:fs/promises';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = fileURLToPath(new URL('../../', import.meta.url));
const web = path.join(root, 'web');
const require = createRequire(path.join(web, 'package.json'));
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { createServer } = await import(pathToFileURL(path.join(web, 'node_modules/vite/dist/node/index.js')));
const ui = 'http://127.0.0.1:18193';
const api = 'http://127.0.0.1:18194';
const password = randomBytes(24).toString('hex');
const temp = await mkdtemp(path.join(os.tmpdir(), 'source-ui-'));
let backend, vite, browser, page, step = 'startup';
const errors = [];
async function until(check, message) {
  const end = Date.now() + 15000;
  while (Date.now() < end) { if (await check()) return; await delay(75); }
  throw Error(message);
}
try {
  const runtime = path.join(temp, 'runtime'), mount = path.join(temp, 'local-mount');
  await Promise.all([mkdir(runtime), mkdir(mount)]);
  backend = spawn(process.env.OPENLISTSYNC_TEST_PYTHON || path.join(root, '.venv/bin/python'),
    ['-B', path.join(root, 'tests/integration/ui_fixture.py')], {cwd: runtime, stdio: ['ignore', 'pipe', 'ignore'],
      env: {PATH: process.env.PATH, HOME: runtime, TMPDIR: runtime, PYTHONPATH: root,
        PYTHONDONTWRITEBYTECODE: '1', NO_PROXY: '127.0.0.1,localhost', SOURCE_UI_RUNTIME: runtime, SOURCE_UI_ADMIN_PASSWORD: password}});
  let ready = false, spawnError = false;
  backend.on('error', () => { spawnError = true; });
  backend.stdout.setEncoding('utf8').on('data', chunk => { if (chunk.includes('"ready": true')) ready = true; });
  await until(() => { if (spawnError || backend.exitCode !== null) throw Error('fixture failed to start'); return ready; }, 'fixture readiness');
  vite = await createServer({root: web, configFile: path.join(web, 'vite.config.js'), cacheDir: path.join(temp, 'vite-cache'),
    server: {open:false, host:'127.0.0.1', port:18193, strictPort:true, proxy:{'/svr': {target: api}}}});
  assert.equal(vite.config.server.proxy['/svr'].target, api);
  assert.equal(vite.config.server.open, false);
  assert.equal(vite.config.server.host, '127.0.0.1');
  await vite.listen();
  browser = await chromium.launch({headless:true, channel:process.env.PLAYWRIGHT_CHANNEL || 'chrome'});
  const context = await browser.newContext({viewport:{width:1365,height:900}, colorScheme:'light', locale:'en-US', serviceWorkers:'block'});
  await context.route('**/*', route => {
    const u = new URL(route.request().url());
    if (u.origin === ui || ['data:', 'blob:'].includes(u.protocol)) return route.continue();
    errors.push('non-fixture origin'); return route.abort();
  });
  page = await context.newPage();
  page.setDefaultTimeout(10000);
  page.on('pageerror', e => errors.push(`page: ${String(e.message).replace(/(?:t|tx)-[0-9a-f]{64}/g, '[redacted]').slice(0,100)}`));
  page.on('console', msg => { if (msg.type()==='error') errors.push('console error'); });
  const go = part => page.goto(ui + '/#/' + part, {waitUntil:'domcontentloaded'});
  const btn = (name, parent=page) => parent.getByRole('button', {name, exact:typeof name === 'string'});
  const assertBrandLogo = async selector => {
    const src = await page.locator(selector).evaluate(async image => { await image.decode(); return image.currentSrc; });
    assert.equal(src, ui + '/logo.svg');
    assert.equal(src, await page.locator('link[rel=icon]').evaluate(link => link.href));
  };
  step = 'desktop login'; await go('login');
  await assertBrandLogo('.login-topbar .logo-mark');
  await assertBrandLogo('.card-mark img');
  await page.locator('input[autocomplete=username]').first().fill('admin');
  await page.locator('input[autocomplete=current-password]').fill(password);
  await btn(/login|sign in/i).first().click(); await page.waitForURL(/#\/home/);
  assert.equal(await page.evaluate(() => localStorage.getItem('lang')), 'en');
  assert.equal(await page.locator('html').evaluate(el => el.classList.contains('dark')), false);

  step = 'batch schedule and expansion';
  await btn('Expand all').click(); await until(async () => (await page.locator('.el-table__expanded-cell:visible').count())===2, 'expanded rows');
  await btn('Collapse all').click();
  for (const enabled of [false,true]) {
    await btn(enabled ? 'Enable all' : 'Disable all').click();
    const answer = page.waitForResponse(r=>r.url()===ui+'/svr/job' && r.request().method()==='PUT');
    await page.locator('.el-message-box button.el-button--primary').click();
    const {data} = await (await answer).json(); assert.deepEqual(data, {changed:1,failed:[]});
    const timer = page.locator('.el-table__row').filter({hasText:'Timer fixture'});
    await timer.getByText(enabled ? /^enabled$/i : /^disabled$/i).waitFor();
    await page.locator('.el-table__row').filter({hasText:'Manual fixture'}).getByText(/^enabled$/i).waitFor();
  }
  step = 'mount create, enable, delete'; await go('engine');
  await assertBrandLogo('.brand-button .logo-mark');
  await btn(/manage storage/i).click();
  const manager = page.getByRole('dialog').first();
  await btn(/add/i,manager).click();
  const editor = page.getByRole('dialog').last();
  await editor.getByLabel(/name/i).fill('source-ui-temp'); await editor.getByLabel(/root/i).fill(mount);
  const cacheDays = editor.getByRole('spinbutton', {name:/directory scan cache/i});
  assert.equal(await cacheDays.inputValue(), '30');
  await cacheDays.fill('0'); await cacheDays.press('Tab');
  await btn(/confirm/i,editor).click();
  const row = manager.locator('article').filter({hasText:'/source-ui-temp'});
  for (const expected of ['false','true']) {
    await row.locator('.el-switch__core').click();
    await until(async () => (await row.getByRole('switch').getAttribute('aria-checked'))===expected, 'mount state');
  }
  await btn(/delete/i,row).click(); await btn(/delete/i,page.locator('.el-message-box')).click();
  await row.waitFor({state:'detached'});

  step = 'SMB picker root, configured path and create';
  const folderRequests = [];
  await page.route('**/svr/storage', route => {
    const req = route.request();
    const body = req.method() === 'POST' ? req.postDataJSON() : {};
    if (body.action !== 'remoteBrowse' && body.action !== 'remoteMkdir') return route.fallback();
    folderRequests.push([body.action, body.config.share, body.config.root_path, body.path, body.name]);
    const data = body.action === 'remoteBrowse' ? {directories:[{name:'child',path:'/child'}]} : {directory:{name:body.name,path:body.path+'/'+body.name}};
    return route.fulfill({json:{code:200,data}});
  });
  await btn(/add/i,manager).click();
  const smbEditor = page.getByRole('dialog',{name:'Add storage directory',exact:true});
  await smbEditor.locator('.el-select__wrapper').first().click();
  await page.getByRole('option',{name:'SMB',exact:true}).click();
  await smbEditor.getByLabel('Host',{exact:true}).fill('fixture.invalid');
  await smbEditor.getByLabel('Share name').fill('hidden$');
  await smbEditor.getByLabel('Root directory').fill('/chosen');
  step = 'SMB picker browse'; await btn('Select Directory',smbEditor).click();
  const picker = page.getByRole('dialog',{name:'Select Directory'});
  await btn('Browse from configured path',picker).click();
  await btn('Back to storage root',picker).click();
  await btn('Browse from configured path',picker).click();
  await btn('child',picker).click();
  await picker.getByText('/chosen/child',{exact:true}).waitFor();
  step = 'SMB picker create';
  await btn('Create subdirectory',picker).click();
  const prompt = page.locator('.el-message-box');
  await prompt.locator('input').fill('test-folder'); await prompt.locator('button.el-button--primary').click();
  await picker.waitFor({state:'hidden'});
  assert.equal(await smbEditor.getByLabel('Root directory').inputValue(),'/chosen/child/test-folder');
  assert.deepEqual(folderRequests.map(x=>[x[0],x[1],x[2],x[3]]),[
    ['remoteBrowse','hidden$','/','/'],['remoteBrowse','hidden$','/chosen','/'],['remoteBrowse','hidden$','/','/'],
    ['remoteBrowse','hidden$','/chosen','/'],['remoteBrowse','hidden$','/chosen','/child'],['remoteMkdir','hidden$','/chosen','/child']]);
  await btn('Cancel',smbEditor).click();
  step = 'crypt picker bound to local backing mount';
  await btn(/add/i,manager).click();
  const cryptEditor = page.getByRole('dialog',{name:'Add storage directory',exact:true});
  await cryptEditor.locator('.el-select__wrapper').first().click();
  await page.getByRole('option',{name:'Encrypted directory',exact:true}).click();
  await cryptEditor.locator('.el-select__wrapper').nth(1).click();
  await page.getByRole('option',{name:'target',exact:true}).click();
  const backingResponse = action => page.waitForResponse(r=>r.url()===ui+'/svr/storage' &&
    r.request().method()==='POST' && r.request().postDataJSON()?.action===action);
  const browse = backingResponse('backingBrowse');
  await btn('Select Directory',cryptEditor).click();
  const listed = await browse, binding = listed.request().postDataJSON();
  assert.equal((await listed.json()).code,200);
  for (const key of ['engineId','mountId','configVersion']) assert.ok(Number.isInteger(binding[key]) && binding[key]>0);
  await btn('Create subdirectory',picker).click();
  await prompt.locator('input').fill('crypt-backing');
  const mkdirResponse = backingResponse('backingMkdir');
  await prompt.locator('button.el-button--primary').click();
  const made = await mkdirResponse;
  assert.deepEqual(made.request().postDataJSON(),{...binding,action:'backingMkdir',name:'crypt-backing'});
  assert.deepEqual((await made.json()).data.directory,{name:'crypt-backing',path:'/crypt-backing'});
  await picker.waitFor({state:'hidden'});
  assert.equal(await cryptEditor.getByLabel('Target folder',{exact:true}).inputValue(),'/crypt-backing');
  assert.ok((await stat(path.join(temp,'target','crypt-backing'))).isDirectory());
  await assert.rejects(stat(path.join(temp,'source','crypt-backing')),{code:'ENOENT'});
  await btn('Cancel',cryptEditor).click(); await page.keyboard.press('Escape');
  step = 'API key lifecycle'; await go('setting?tab=runtime');
  const keys = page.locator('.key-row'); await keys.first().waitFor(); assert.equal(await keys.count(),2);
  assert.equal(await page.getByRole('switch',{name:'Anonymous statistics'}).getAttribute('aria-checked'),'false');
  for (const key of await keys.all()) {
    for (const action of [/enable/i,/reset/i,/disable/i]) await btn(action,key).click();
    await btn(/enable/i,key).waitFor();
  }
  step = 'about logo'; await go('setting?tab=about'); await assertBrandLogo('.about-orbit img');
  step = 'media, notifications, proxy';
  for (const [url,selector] of [['mediaScraping','.media-scraping-page'], ['setting?tab=notifications','.notify-toolbar'], ['setting?tab=proxyServer','.proxy-server-page']]) {
    await go(url); await page.locator(selector).first().waitFor();
  }
  step = 'desktop task filter and retry'; await go('home/task/detail?taskId=80');
  await page.getByText('retry.bin',{exact:true}).waitFor();
  const filter = page.locator('label.el-checkbox').filter({hasText:'Instant uploads only'});
  await filter.click(); assert.ok(await filter.locator('input').isChecked());
  await page.getByText('retry.bin',{exact:true}).waitFor({state:'detached'});
  await page.locator('.el-table__row').filter({hasText:'rapid.bin'}).waitFor(); await btn(/retry all failed/i).waitFor();
  await filter.click(); await btn(/retry this file/i).click();
  await until(async () => (await readFile(path.join(temp,'target/retry.bin'),'utf8').catch(()=>''))==='demo', 'retried local bytes');
  await page.locator('.retry-outcome').filter({hasText:/success/i}).waitFor();
  assert.equal(await btn(/retry this file/i).count(), 0);

  step = 'mobile Chinese, dark layout'; await page.setViewportSize({width:390,height:844}); await page.emulateMedia({colorScheme:'dark'});
  await page.evaluate(()=>{ localStorage.setItem('lang','zh-CN'); localStorage.setItem('vueuse-color-scheme','dark'); });
  await go('home'); await page.reload({waitUntil:'domcontentloaded'});
  await page.locator('.mobile-job-page').waitFor();
  await page.getByRole('heading', {name:'Manual fixture #32', exact:true}).waitFor();
  assert.equal(await page.locator('html').evaluate(el=>el.classList.contains('dark')),true);
  assert.ok(await page.locator('body').evaluate(el=>el.scrollWidth<=390),'mobile overflow');
  await go('home/task/detail?taskId=80'); await btn('重试所有失败项').waitFor();
  await page.locator('label.el-checkbox').first().click();
  await page.locator('article').filter({hasText:'rapid.bin'}).waitFor();
  assert.deepEqual(errors, []);
  console.log('Source UI passed: desktop English/light, mobile Chinese/dark, mounts, both keys, scheduled jobs, media/settings, task filter and real local retry.');
} catch (error) {
  // Never print request headers, bodies, DOM snapshots, or subprocess output.
  const note = String(error.message).split('\n').filter((line, i) => i===0 || line.includes('waiting for locator')).slice(0,2).join(' ');
  console.error(`Source UI failed [${step}]: ${note.replaceAll(password,'[redacted]').replace(/(?:t|tx)-[0-9a-f]{64}/g,'[redacted]')}`);
  if (page) console.error('UI state:', new URL(page.url()).hash.split('?')[0], await page.locator('.job-card').count(), 'job cards;', errors.slice(-3));
  process.exitCode = 1;
} finally {
  await browser?.close(); await vite?.close();
  if (backend?.pid && backend.exitCode===null && backend.signalCode===null) {
    const exited = once(backend, 'exit'); backend.kill('SIGTERM');
    await Promise.race([exited, delay(3000,undefined,{ref:false})]);
    if (backend.exitCode===null && backend.signalCode===null) { backend.kill('SIGKILL'); await exited; }
  }
  await rm(temp,{recursive:true,force:true});
}
