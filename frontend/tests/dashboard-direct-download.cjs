// Run against local Vite with PROBE_URL, PLAYWRIGHT_MODULE and optional CHROMIUM_PATH.
// No request to the application API or a downloader leaves the browser.
const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE);

async function check(browser, lang, width, workLinked) {
  const t = require('../src/i18n/locales/' + lang + '.json');
  const page = await browser.newPage({ viewport: { width, height: 900 } });
  page.setDefaultTimeout(8000);
  await page.addInitScript(value => localStorage.setItem('rssripple-lang', value), lang);
  const errors = [];
  const submissions = [];
  page.on('pageerror', error => errors.push(error.message));
  const created_at = new Date().toISOString();
  const rows = ['episode_ambiguous', 'metadata_unlinked', 'batch_coverage_unknown', 'required_fields_missing']
    .map((kind, index) => ({
      resource: {
        id: 'r' + index, title_raw: 'Release ' + index + ' [1080p]', channel_id: 'channel',
        created_at, is_batch: index === 2, file_assignments: [], work_links: [],
        has_download_task: false, download_status: null,
      },
      kinds: [kind], missing_fields: [], channel_name: 'RSS',
    }));
  const freshCount = rows.length;
  for (const status of ['completed', 'cancelled', 'organized', 'paused', null]) {
    rows.push({
      ...rows[1],
      resource: { ...rows[1].resource, id: 'r' + rows.length, has_download_task: true, download_status: status },
    });
  }
  const plan = {
    id: 'plan', resource_id: 'r1', status: 'failed', library_id: null, created_at,
    ops_summary: { total: 0 }, ops: [], audit_entries: [], payload: { resource: rows[1].resource },
  };
  let outcome = 'downloading';
  await page.route('**/api/v1/**', async route => {
    const request = route.request();
    const path = new URL(request.url()).pathname.slice('/api/v1'.length);
    let data;
    if (request.method() === 'POST' && path === '/tasks') {
      const body = request.postDataJSON();
      submissions.push(body);
      if (body.resource_id === 'r3') {
        return route.fulfill({ status: 422, json: { success: false, error: { message: 'Task rejected' } } });
      }
      data = { status: outcome, file_resource_id: body.resource_id };
      const row = rows.find(row => row.resource.id === body.resource_id);
      row.resource.has_download_task = true;
      row.resource.download_status = outcome;
    } else if (request.method() !== 'GET') {
      errors.push(request.method() + ' ' + path);
    } else if (path === '/dashboard/overview') {
      // A failed refresh after creation must not reopen a second submission.
      if (submissions.length === 1) return route.fulfill({ json: { success: false } });
      data = {
        active_agents: 0, active_channels: 1, top_agents: [],
        pending_decisions: [], pending_decisions_total: 0,
        pending_confirmations: rows, pending_confirmations_total: rows.length,
        pending_plans: [plan], pending_plans_total: 1,
      };
    } else if (path === '/dashboard/downloads') {
      data = { active_download_count: 0, active_download_groups: [] };
    } else if (path === '/downloaders') {
      data = [{ id: 'dl', name: 'Test downloader', status: 'connected', type: 'mock', keep_seeding: true }];
    } else if (path === '/organize/plans/plan') data = plan;
    else if (path === '/resources/r1') {
      // The original resource may have been linked since the notification froze.
      data = workLinked ? { ...rows[1].resource, movie_id: 'film', movie: { title_en: 'Release' } }
        : rows[1].resource;
    }
    else if (path === '/resources/r1/files') data = { files: [], source: 'torrent' };
    else if (path === '/channels/channel') data = { metadata_source: 'wikipedia' };
    else data = [];
    await route.fulfill({ status: request.method() === 'POST' ? 201 : 200, json: { success: true, data } });
  });

  try {
    await page.goto(process.env.PROBE_URL);
    const actions = page.locator('.pending-resource-inspect');
    const download = index => actions.nth(index).getByRole('button', { name: t.dashboard.directDownload, exact: true });
    const checkActions = async (index, available) => {
      const row = actions.nth(index);
      assert.equal(await download(index).count(), available ? 1 : 0);
      assert.equal(await row.getByRole('button').count(), available ? 4 : 3);
      assert.ok(await row.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
      assert.ok(await row.locator('button').evaluateAll(buttons => buttons.every(button => {
        const style = getComputedStyle(button);
        return button.querySelector('svg') && (style.borderWidth === '0px' || style.borderColor === 'rgba(0, 0, 0, 0)');
      })));
    };
    await actions.last().waitFor();
    assert.equal(await actions.count(), rows.length);
    for (let i = 0; i < rows.length; i++) await checkActions(i, i < freshCount);
    const modal = page.getByRole('dialog');
    const submit = modal.locator('.ant-modal-footer .ant-btn-primary');
    await download(2).click();
    await modal.getByText(rows[2].resource.title_raw, { exact: true }).waitFor();
    assert.equal(await submit.isDisabled(), true);
    await modal.locator('.ant-modal-footer button').first().click();
    await modal.waitFor({ state: 'hidden' });
    assert.deepEqual(submissions, []);
    await checkActions(2, true);

    async function selectDownloader(index) {
      await download(index).click();
      await modal.getByText(rows[index].resource.title_raw, { exact: true }).waitFor();
      await modal.getByText(t.dashboard.directDownloadHint).waitFor();
      await modal.getByRole('combobox').click();
      await page.getByText('Test downloader', { exact: true }).click();
    }
    async function submitRow(index) {
      await selectDownloader(index);
      const seed = modal.getByRole('switch');
      assert.equal(await seed.getAttribute('aria-checked'), 'true');
      if (index === 1) await seed.click();
      await submit.click();
      await modal.waitFor({ state: 'hidden' });
      await page.locator('.pending-resource-tags').nth(index).getByText(t.status[outcome], { exact: true }).waitFor();
      await checkActions(index, false);
    }
    await submitRow(1);
    outcome = 'error';
    await submitRow(0);
    await page.getByText(t.tasks.submitFailed).waitFor();
    await selectDownloader(3);
    await submit.click();
    await page.getByText('Task rejected').waitFor();
    await modal.locator('.ant-modal-footer button').first().click();
    await modal.waitFor({ state: 'hidden' });
    await checkActions(3, true);
    assert.deepEqual(submissions, [
      { resource_id: 'r1', downloader_id: 'dl', keep_seeding: false },
      { resource_id: 'r0', downloader_id: 'dl', keep_seeding: true },
      { resource_id: 'r3', downloader_id: 'dl', keep_seeding: true },
    ]);
    await page.reload();
    await actions.last().waitFor();
    for (let i = 0; i < rows.length; i++) await checkActions(i, i >= 2 && i < freshCount);
    await page.getByRole('tab', { name: t.dashboard.pendingPlans, exact: false }).click();
    await page.getByRole('button', { name: t.organize.detail, exact: true }).click();
    await page.getByRole('button', { name: t.organize.editFileAssociations }).click();
    const current = page.locator('.ant-steps-item-process');
    const firstStep = workLinked ? t.resource.wizardStepFiles : t.resource.wizardStepAssociation;
    await current.getByText(firstStep, { exact: true }).waitFor();
    assert.deepEqual(errors, []);
    console.log(lang, width, 'download visibility, action styling, cancel, rejection, task status and deferred association passed');
  } catch (error) {
    console.error(errors, (await page.locator('body').innerText()).slice(-1000));
    throw error;
  } finally {
    await page.close();
  }
}

(async () => {
  const browser = await chromium.launch({ headless: true, executablePath: process.env.CHROMIUM_PATH });
  try {
    await check(browser, 'zh-CN', 1440, false);
    await check(browser, 'zh-CN', 390, true);
    await check(browser, 'en-US', 390, false);
    await check(browser, 'en-US', 1440, true);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
