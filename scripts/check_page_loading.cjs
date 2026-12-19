// #697. Use the external seed-demo UI and environment variables from check_358_demo_browser.cjs.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const base = process.env.HEALTHCHECK_BROWSER_BASE_URL;
const evidence = process.env.HEALTHCHECK_BROWSER_EVIDENCE_DIR;
assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
assert.ok(evidence, 'External HEALTHCHECK_BROWSER_EVIDENCE_DIR required');

async function check(browser, destination, colorScheme, fallback = false) {
  const page = await browser.newPage({ colorScheme, viewport: { width: 1024, height: 768 },
    reducedMotion: colorScheme === 'dark' ? 'reduce' : 'no-preference' });
  if (fallback) await page.addInitScript(() => Object.defineProperty(window, 'navigation', { value: undefined }));
  const calls = [], changes = [], errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => {
    if (message.text().startsWith('status:')) changes.push(message.text());
  });
  await page.goto(base + '/brief');
  await page.evaluate(() => {
    const status = document.querySelector('.page-loading');
    new MutationObserver(() => {
      console.log('status:' + status.textContent + ':' + getComputedStyle(status, '::before').animationName);
    }).observe(status, { childList: true });
  });

  // These links never require the Owner to leave the current document.
  await page.evaluate(() => {
    document.querySelector('.skip-link').click();
    document.querySelector('[data-theme-choice="system"]').click();
    const cancelled = document.createElement('a');
    cancelled.href = '/weight';
    cancelled.onclick = event => event.preventDefault();
    document.body.append(cancelled);
    cancelled.click();
    cancelled.remove();
    window.scrollTo(0, 0);
  });
  await page.waitForTimeout(350);
  assert.deepEqual(changes, []);

  // Keep the document request pending while the old page can still be seen.
  const session = await page.context().newCDPSession(page);
  let release;
  const held = new Promise(resolve => { release = resolve; });
  page.on('request', request => calls.push(request.url()));
  await page.route(base + '/' + destination, async route => {
    await held;
    await route.continue();
  }, { times: 1 });
  const link = page.locator(`.owner-nav a[href="/${destination}"]`);
  const shown = page.waitForEvent('console', {
    predicate: message => message.text().startsWith('status:Загрузка страницы…'), timeout: 4000,
  });
  if (destination === 'sleep') {
    await link.focus();
    await page.keyboard.press('Enter');
  } else {
    await link.click({ noWaitAfter: true });
  }
  await shown;
  assert.deepEqual(changes, ['status:Загрузка страницы…:' + (colorScheme === 'dark' ? 'none' : 'page-spin')]);
  assert.deepEqual(calls, [base + '/' + destination]);
  const { data } = await session.send('Page.captureScreenshot');
  fs.writeFileSync(path.join(evidence, `loading-${destination}-${colorScheme}.png`), Buffer.from(data, 'base64'));
  if (fallback) {
    await page.keyboard.press('Escape');
    await page.waitForTimeout(200);
    assert.equal(changes.at(-1), 'status::none');
    release();
  } else {
    release();
    await page.waitForURL(base + '/' + destination);
    await page.goBack();
    assert.equal(await page.locator('.page-loading').textContent(), '');
  }
  assert.deepEqual(errors, []);
  await page.close();
}

(async () => {
  const browser = await chromium.launch({ executablePath: process.env.HEALTHCHECK_BROWSER_EXECUTABLE || undefined });
  try {
    fs.mkdirSync(evidence, { recursive: true });
    await check(browser, 'sleep', 'light');
    await check(browser, 'weight', 'dark');
    await check(browser, 'sleep', 'dark', true);
    console.log('Page loading checks passed');
  } finally {
    await browser.close();
  }
})();
