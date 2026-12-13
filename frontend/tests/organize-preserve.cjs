// Run with PLAYWRIGHT_MODULE and PROBE_URL (Vite preview) or PROBE_DIST (local build).
// Every API call is intercepted. The test never invokes a real file operation.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE);

async function check(browser, lang, width, seeding) {
  const t = require('../src/i18n/locales/' + lang + '.json');
  const page = await browser.newPage({ viewport: { width, height: 940 } });
  const base = process.env.PROBE_URL || 'http://127.0.0.1:5190';
  page.setDefaultTimeout(9000);
  await page.addInitScript(value => localStorage.setItem('rssripple-lang', value), lang);
  const errors = [];
  const requests = [];
  page.on('pageerror', error => errors.push(error.message));
  const name = "NASA's 1 Billion Pixel Roman Space Telescope Images [4K 2160p].mp4";
  const plan = {
    id: 'p', resource_id: 'r', status: 'pending', library_id: null, created_at: new Date().toISOString(),
    pending_reason: 'choose_mode', mode: 'undecided', can_preserve: true, resource_title: name,
    keep_seeding: seeding, ops_summary: { total: 0 }, ops: [], audit_entries: [],
    payload: { resource: { id: 'r', title_raw: name }, files: [{ name, size: 42 }] },
  };
  if (process.env.PROBE_DIST) {
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.origin !== base) return route.abort();
      const file = url.pathname.startsWith('/assets/') ? url.pathname : '/index.html';
      return route.fulfill({ path: path.join(process.env.PROBE_DIST, file) });
    });
  }
  await page.route('**/api/v1/**', async route => {
    const req = route.request();
    const url = new URL(req.url()).pathname.slice('/api/v1'.length);
    let data = [];
    if (req.method() === 'POST') {
      const body = req.postDataJSON();
      requests.push({ url, body });
      if (url === '/organize/plans/p/classify') {
        Object.assign(plan, body, { pending_reason: null, library_name: 'Personal',
          ops_summary: { total: 1 }, ops: [{ id: 'op', seq: 0, op_type: 'move', status: 'pending',
            src: '/downloads/' + name, dst: '/library/Space/' + name, size: 42 }] });
        data = plan;
      } else if (url === '/organize-rules/preview') {
        data = { ops: plan.ops, matched_rule: { name: 'Sky' }, library: { name: 'Personal' } };
      } else if (url === '/organize-rules') data = body;
      else errors.push(url);
    } else if (req.method() !== 'GET') errors.push(req.method() + url);
    else if (url === '/dashboard/overview') data = {
      active_agents: 0, active_channels: 1, top_agents: [], pending_decisions: [], pending_decisions_total: 0,
      pending_confirmations: [], pending_confirmations_total: 0, pending_plans: [plan], pending_plans_total: 1,
    };
    else if (url === '/dashboard/downloads') data = { active_download_count: 0, active_download_groups: [] };
    else if (url === '/organize/plans/p') data = plan;
    else if (url === '/libraries') data = [{ id: 'lib', name: 'Personal', kind: 'mixed', bound: true }];
    await route.fulfill({ json: { success: true, data } });
  });
  try {
    await page.goto(base);
    await page.getByText(t.organize.chooseMode, { exact: true }).first().waitFor();
    await page.getByRole('button', { name: t.organize.detail, exact: true }).click();
    const drawer = page.getByRole('dialog');
    const execute = drawer.locator('.ant-drawer-footer .ant-btn-primary');
    await drawer.getByText(t.organize.editFileAssociations).waitFor();
    assert.ok(await execute.isDisabled());
    await drawer.getByText(t.organize.preserveMode, { exact: true }).click();
    const options = drawer.locator('.organize-plan-options');
    await options.getByRole('combobox').first().click();
    await page.getByText('Personal', { exact: true }).last().click();
    await options.getByPlaceholder(t.organize.subdirHint).fill('Space');
    assert.ok(await options.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    if (process.env.PROBE_SCREENSHOTS) {
      await page.locator('.ant-select-dropdown:visible').waitFor({ state: 'hidden' });
      await options.screenshot({ path: path.join(process.env.PROBE_SCREENSHOTS, 'preserve-' + lang + width + '.png') });
    }
    await options.getByRole('button', { name: t.organize.generatePlan }).click();
    await drawer.locator('.ant-tag').filter({ hasText: t.organize.preserveMode }).waitFor();
    assert.deepEqual(requests, [{ url: '/organize/plans/p/classify', body: {
      mode: 'preserve', category: 'Space', library_id: 'lib', file_op: seeding ? 'hardlink' : 'move',
    }}]);
    assert.ok(await execute.isEnabled());
    await options.getByPlaceholder(t.organize.subdirHint).fill('Changed');
    assert.ok(await execute.isDisabled());
    if (width > 700) {
      await page.goto(base + '/media-library?tab=config');
      const settings = page.getByRole('button', { name: t.mediaLibrary.settings, exact: true });
      await page.locator('.ant-table-row').first().waitFor();
      if (!await settings.count()) await page.locator('.ant-table-row-expand-icon').first().click();
      await settings.first().click();
      await page.getByRole('button', { name: t.libraries.newRule }).click();
      const modal = page.locator('.ant-modal');
      await modal.getByText(t.organize.preserveMode, { exact: true }).click();
      await modal.getByPlaceholder(t.organize.subdirHint).fill('Space');
      await modal.getByPlaceholder(t.libraries.previewIdPlaceholder).fill('n');
      await modal.getByRole('button', { name: t.libraries.previewRun }).click();
      await modal.getByText('Sky', { exact: true }).waitFor();
      await modal.locator('.ant-modal-footer .ant-btn-primary').click();
      await modal.waitFor({ state: 'hidden' });
      assert.equal(requests[1].url, '/organize-rules/preview');
      assert.equal(requests[2].url, '/organize-rules');
      for (const rule of [requests[1].body.rule, requests[2].body]) {
        assert.equal(rule.mode, 'preserve');
        assert.equal(rule.path_template, 'Space');
        assert.equal(rule.library_id, 'lib');
      }
    }
    assert.deepEqual(errors, []);
    console.log('OK', lang, width, seeding ? 'hardlink' : 'move');
  } catch (err) {
    console.error(errors, (await page.locator('body').innerText()).slice(-750));
    throw err;
  } finally {
    await page.close();
  }
}

(async () => {
  const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROMIUM_PATH });
  try {
    for (const language of ['zh-CN', 'en-US']) {
      await check(browser, language, 1440, false);
      await check(browser, language, 390, true);
    }
  } finally {
    await browser.close();
  }
})().catch(err => { console.error(err); process.exitCode = 1; });
