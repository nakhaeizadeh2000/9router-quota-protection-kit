// Run only against the isolated test-panel.py fixture.
const { chromium } = require(process.env.QG_PLAYWRIGHT_MODULE || 'playwright-core');

(async () => {
  const origin = process.env.QG_TEST_ORIGIN;
  const [name, value] = process.env.QG_TEST_COOKIE.split(/=(.*)/s);
  const browser = await chromium.launch({ headless: true });
  try {
    const context = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: 1280, height: 900 } });
    await context.addCookies([{ name, value, url: origin, secure: true, httpOnly: true }]);
    const page = await context.newPage();
    await page.goto(`${origin}/dashboard/quota`);
    const panel = page.locator('#nine-router-quota-protection');
    const toggle = panel.getByRole('switch');
    const save = panel.getByRole('button', { name: 'Save' });
    await panel.waitFor({ state: 'visible', timeout: 20000 });
    await page.waitForFunction(() => !document.querySelector('#nine-router-quota-protection .qg-switch')?.disabled);
    if (!await toggle.isChecked()) throw new Error('Stored enabled state was not displayed.');
    await panel.locator('[name=session]').fill('7');
    await panel.locator('[name=weekly]').fill('4');
    await Promise.all([
      page.waitForResponse(response => response.url().endsWith('/_9router-quota-protection/settings') && response.request().method() === 'PUT' && response.ok()),
      save.click(),
    ]);
    await page.reload();
    await panel.waitFor({ state: 'visible' });
    await page.waitForFunction(() => document.querySelector('#nine-router-quota-protection [name=session]')?.value === '7');
    if (await panel.locator('[name=weekly]').inputValue() !== '4') throw new Error('Weekly threshold was not persisted.');
    await page.setViewportSize({ width: 390, height: 844 });
    if (!await panel.isVisible()) throw new Error('Panel was not visible at the mobile width.');
    await toggle.uncheck();
    await Promise.all([
      page.waitForResponse(response => response.url().endsWith('/_9router-quota-protection/settings') && response.request().method() === 'PUT' && response.ok()),
      save.click(),
    ]);
    await page.reload();
    await panel.waitFor({ state: 'visible' });
    await page.waitForFunction(() => !document.querySelector('#nine-router-quota-protection .qg-switch')?.disabled);
    if (await toggle.isChecked()) throw new Error('Off switch did not persist.');
    console.log('Chromium: injected dashboard panel, threshold controls, real save, reload, mobile view and Off persistence passed.');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error.message); process.exitCode = 1; });
