// Desktop Chromium checks the rendered WebView UI; no Android service, password reset or OS clipboard.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../../', import.meta.url));
const { chromium } = createRequire(path.join(root, 'web/package.json'))(process.env.PLAYWRIGHT_MODULE || 'playwright');
const temp = await mkdtemp(path.join(os.tmpdir(), 'ols-shell-ui-'));
const origin = 'http://127.0.0.1:18218', business = 'http://127.0.0.1:18219/';
const sample = 'ui-fixture-only';
let browser;
try {
  // Importing service.main starts Android path setup. Read just its literal, then use the real renderer.
  const html = execFileSync(process.env.OPENLISTSYNC_TEST_PYTHON || path.join(root, '.venv/bin/python'), ['-IB', '-c', `
import ast, sys
from pathlib import Path
root = Path(sys.argv[1]); sys.path.insert(0, str(root))
from service.system.androidShell import render_log_page_html
tree = ast.parse((root/'service/main.py').read_text(encoding='utf-8'))
literal = next(n.value for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], 'id', '') == '_LOG_PAGE_HTML')
print(render_log_page_html(ast.literal_eval(literal), 'en-US', 'fixture', business_port=18219))`, root],
  {cwd:temp, encoding:'utf8', env:{PATH:process.env.PATH, HOME:temp, TMPDIR:temp}});
  browser = await chromium.launch({headless:true, channel:process.env.PLAYWRIGHT_CHANNEL || 'chrome'});
  const page = await browser.newPage({viewport:{width:390,height:844}, serviceWorkers:'block'});
  const errors = [];
  let resets = 0;
  page.on('pageerror', e => errors.push(e.name));
  await page.addInitScript(() => Object.defineProperty(navigator, 'clipboard', {
    value:{writeText:async value => { window.fixtureClipboard = value; }},
  }));
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.href === origin + '/') return route.fulfill({contentType:'text/html; charset=utf-8',body:html});
    if (url.origin === origin && url.pathname === '/__log__') return route.fulfill({json:{entries:[],last_seq:0}});
    if (url.origin === origin && url.pathname === '/__reset_password__' && route.request().method()==='POST') {
      resets++;
      return route.fulfill({json:{ok:true,userName:'Fixture user',password:sample}});
    }
    if (url.href === business) return route.fulfill({contentType:'text/html',body:'fixture'});
    errors.push('unexpected request'); return route.abort();
  });
  await page.goto(origin);
  const reset = page.getByRole('button',{name:'Reset Password',exact:true});
  page.once('dialog', dialog => dialog.dismiss()); await reset.click(); assert.equal(resets,0);
  page.once('dialog', dialog => dialog.accept()); await reset.click();
  const value = page.getByLabel('New password (Fixture user)');
  await value.waitFor(); assert.equal(await value.inputValue(),sample);
  assert.equal(await page.evaluate(()=>window.fixtureClipboard),undefined);
  await page.getByRole('button',{name:'Copy',exact:true}).click();
  await page.getByText('Copied',{exact:true}).waitFor();
  assert.equal(await page.evaluate(()=>window.fixtureClipboard),sample);
  await page.evaluate(()=>{ delete window.fixtureClipboard; });
  await value.click(); assert.equal(await page.evaluate(()=>window.fixtureClipboard),sample);
  await page.getByRole('button',{name:'Close',exact:true}).click(); assert.equal(await value.inputValue(),'');
  await page.getByRole('tab',{name:'Web',exact:true}).click();
  assert.equal(await page.locator('iframe').getAttribute('src'),business);
  assert.equal(resets,1); assert.deepEqual(errors,[]);
  console.log('Android shell template passed in Chromium: confirm, explicit copy, clear, localized controls and business URL.');
} finally {
  await browser?.close(); await rm(temp,{recursive:true,force:true});
}
