/* Fixed-seed synthetic multidomain demo profile browser checks (#358).
 *
 * First seed and start the demo profile outside the checkout:
 *   $env:HEALTHCHECK_DATA_DIR = Join-Path $env:LOCALAPPDATA "Health-Check\multidomain-synthetic-demo"
 *   uv run python -m healthcheck.cli seed-demo
 *   uv run python -m healthcheck.cli serve --app ui --port 8126
 * then run this script with HEALTHCHECK_BROWSER_BASE_URL=http://127.0.0.1:8126,
 * HEALTHCHECK_BROWSER_EVIDENCE_DIR=<external evidence dir> and (when needed)
 * HEALTHCHECK_BROWSER_EXECUTABLE.  All assertions and screenshots use only the
 * seeded synthetic demo profile; see docs/DEVELOPMENT_PROCESS.md.
 */
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const base = process.env.HEALTHCHECK_BROWSER_BASE_URL;
const evidence = process.env.HEALTHCHECK_BROWSER_EVIDENCE_DIR;
if (!base || !/^http:\/\/127\.0\.0\.1:\d+$/.test(base)) {
  throw new Error('Explicit loopback HEALTHCHECK_BROWSER_BASE_URL required');
}
if (!evidence) throw new Error('HEALTHCHECK_BROWSER_EVIDENCE_DIR required');
const git = args => execFileSync('git', args, { cwd: path.join(__dirname, '..'), encoding: 'utf8' }).trim();

(async () => {
  const browser = await chromium.launch({ headless: true,
    ...(process.env.HEALTHCHECK_BROWSER_EXECUTABLE ?
      { executablePath: process.env.HEALTHCHECK_BROWSER_EXECUTABLE } : {}) });
  const checks = [], errors = [], external = [];
  try {
    fs.mkdirSync(evidence, { recursive: true });
    for (const width of [1024, 1440]) {
      const page = await browser.newPage({ viewport: { width, height: 1000 }, locale: 'ru-RU' });
      await page.route('**/*', route => {
        if (new URL(route.request().url()).origin !== base) {
          external.push(route.request().url()); return route.abort();
        }
        return route.continue();
      });
      page.on('pageerror', e => errors.push(`${width}px: ${e.message}`));
      page.on('console', m => {
        if (m.type() === 'error' && !(m.location().url || '').endsWith('/favicon.ico')) {
          errors.push(`${width}px: ${m.text()}`);
        }
      });
      const settle = async label => {
        const g = await page.evaluate(() => ({
          overflow: document.documentElement.scrollWidth > innerWidth + 1,
          lang: document.documentElement.lang,
        }));
        assert.equal(g.overflow, false, `${label} overflows horizontally at ${width}px`);
        assert.equal(g.lang, 'ru', `${label} is not the owner Russian UI at ${width}px`);
      };
      const shoot = async name => {
        await page.evaluate(() => scrollTo(0, 0));
        await page.screenshot({ path: path.join(evidence, `${name}-${width}.png`), fullPage: true });
      };
      const open = async (label, url) => {
        const response = await page.goto(base + url);
        assert.equal(response.status(), 200, `${label} did not return 200 at ${width}px`);
      };

      // 1. Weight: the existing six-month synthetic batch on the real brief.
      await open('brief', '/brief?start_date=2026-01-01&end_date=2026-07-31');
      const weight = page.locator('[data-overview-chart="weight"]');
      assert.equal(await weight.locator('.overview-observed').count(), 26);
      assert.match(await weight.innerText(), /EWMA, 21 день/);
      await settle('brief');
      await shoot('demo-weight-brief');
      await open('weight', '/weight');
      for (const selector of ['.current dd', '#observation-detail']) {
        assert.match(await page.locator(selector).first().innerText(), /76,25 кг/);
      }
      const pressed = page.locator('.weight-window button[aria-pressed="true"]');
      assert.ok(await pressed.evaluate(el => {
        const style = getComputedStyle(el);
        return style.color === getComputedStyle(document.querySelector('.owner-nav a.active')).color;
      }));
      await settle('weight');
      await shoot('demo-weight');

      // 2. Sleep timeline (default /sleep view): both fixed sources, honest gaps.
      await open('sleep timeline', '/sleep?wake_date=2026-10-10');
      const timeline = page.locator('[data-sleep-timeline]');
      assert.equal(await timeline.count(), 1);
      assert.equal(await page.locator('.sleep-source-switch a').count(), 3);
      assert.equal(await page.locator('.sleep-source-switch [aria-current]').innerText(), 'Ночь и динамика');
      assert.equal(await timeline.locator('[data-sleep-series-toggle]').count(), 2);
      assert.equal(await timeline.locator('[data-sleep-timeline-cell]').count(), 60);
      assert.equal(await timeline.locator('[data-sleep-timeline-cell="value"]').count(), 48);
      assert.equal(await timeline.locator('[data-sleep-timeline-cell="no_records"]').count(), 10);
      assert.equal(await timeline.locator('[data-sleep-timeline-cell="unavailable"]').count(), 1);
      assert.equal(await timeline.locator('[data-sleep-timeline-cell="missing"]').count(), 1);
      assert.ok(await timeline.locator('.sleep-timeline-gap-tick').count() > 0);
      const garminSeries = timeline.locator('[data-sleep-series-group^="garmin:"]');
      const googleSeries = timeline.locator('[data-sleep-series-group^="google:"]');
      assert.equal(await garminSeries.locator('[data-sleep-point-state="value"]').count(), 25);
      assert.equal(await googleSeries.locator('[data-sleep-point-state="value"]').count(), 23);
      // Seeded missing, nap-only and partial nights never acquire a plotted point.
      for (const [series, wakeDate] of [[garminSeries, '2026-10-08'], [googleSeries, '2026-10-07'],
        [googleSeries, '2026-09-20'], [googleSeries, '2026-09-23']]) {
        assert.equal(await series.locator(`[data-wake-date="${wakeDate}"]`).count(), 0);
      }
      await timeline.locator('.sleep-timeline-table > summary').click();
      const timelineTable = await timeline.locator('.sleep-timeline-table').innerText();
      assert.match(timelineTable, /Нет сохранённой записи/);
      assert.match(timelineTable, /Запись дневного сна; основной ночной сон не подтверждён\./);
      assert.match(timelineTable, /За эту дату нет пригодного значения\./);
      assert.doesNotMatch(timelineTable, /0 ч 0 мин/);
      await timeline.locator('.sleep-timeline-table > summary').click();
      await settle('sleep timeline');
      await shoot('demo-sleep-timeline');

      // 3. Garmin sleep: source duration and score survive unconfirmed bounds.
      await open('garmin sleep', '/sleep?wake_date=2026-10-10&view=garmin');
      const garminNight = page.locator('.sleep-night');
      const garminNightText = await garminNight.innerText();
      assert.match(garminNightText, /Длительность сна/);
      assert.match(garminNightText, /\d+ ч \d+ мин/);
      assert.match(garminNightText, /Оценка сна Garmin/);
      assert.match(garminNightText, /77 из 100/);
      assert.equal(await page.locator('[data-night-row]').count(), 24);
      // The source contains stages, but the accepted reader cannot prove session bounds.
      assert.match(garminNightText, /Стадии сна\s+не подтверждены/);
      assert.match(garminNightText, /Гипнограмма недоступна/);
      const technical = garminNight.locator('.night-card-tech');
      await technical.locator('summary').first().click();
      assert.ok((await technical.innerText()).length > 100);
      await settle('garmin sleep');
      await shoot('demo-sleep-garmin-full');

      // 4. Garmin sleep: a missing fixed night stays a missing state.
      await open('garmin sleep missing', '/sleep?wake_date=2026-10-08&view=garmin');
      const missingText = await page.locator('.sleep-night').innerText();
      assert.match(missingText, /нет пригодного значения/i);
      assert.doesNotMatch(missingText, /\d+ ч \d+ мин/);
      assert.equal(await page.locator('[data-night-row]').count(), 23);
      await settle('garmin sleep missing');
      await shoot('demo-sleep-garmin-missing');

      // 5. Google sleep: independent source label with its own duration.
      await open('google sleep', '/sleep?wake_date=2026-10-04&view=google');
      const googleNight = page.locator('.google-sleep-night');
      assert.match(await googleNight.innerText(), /Google/);
      const googleDuration = googleNight.locator('.night-card-duration');
      assert.match(await googleDuration.innerText(), /\d+ ч \d+ мин/);
      await settle('google sleep');
      await shoot('demo-sleep-google');

      // 6. Google sleep: the partial fixed night keeps a non-value state.
      await open('google sleep partial', '/sleep?wake_date=2026-09-23&view=google');
      const partialNight = page.locator('.google-sleep-night');
      assert.equal(await partialNight.locator('.night-card-duration').count(), 0);
      assert.match(await partialNight.innerText(), /Время в постели/);
      await settle('google sleep partial');
      await shoot('demo-sleep-google-partial');

      // 7. Activity: tennis and cycling sessions from the fixed seed.
      await open('activity', '/garmin');
      assert.equal(await page.locator('.activity-journal-table').count(), 1);
      assert.equal(await page.locator('.activity-history tbody tr').count(), 6);
      await page.selectOption('#journal-filter', 'Теннис');
      assert.equal(await page.locator('.activity-history tbody tr:visible').count(), 2);
      await page.selectOption('#journal-filter', '');
      await page.locator('.activity-saved-summary summary').click();
      const typeCounts = await page.locator('.activity-type-counts').innerText();
      assert.match(typeCounts, /Велосипед\s+3/);
      assert.match(typeCounts, /Теннис\s+2/);
      assert.match(typeCounts, /Ходьба\s+1/);
      await settle('activity');
      await shoot('demo-activity');
      const choices = page.locator('[data-activity-compare]');
      await choices.nth(0).check();
      await choices.nth(1).check();
      const otherType = await page.locator("[data-journal-type]").evaluateAll(rows => {
        const first = rows[0].dataset.journalType;
        return rows.find(row => row.dataset.journalType !== first).dataset.journalType;
      });
      await page.selectOption('#journal-filter', otherType);
      assert.match(await page.locator('#journal-count').innerText(), /За фильтром выбрано/);
      await page.selectOption('#journal-filter', '');
      await page.locator('[data-compare-selected]').first().click();
      await page.locator('#activity-result table').waitFor({timeout: 5000});
      assert.match(await page.locator('#activity-result').innerText(), /B минус A/);
      await settle('activity comparison');
      await shoot('demo-comparison');

      // 8. Dated Context notes with synthetic labels.
      await open('context', '/context?from_date=2026-09-11&to_date=2026-10-10');
      assert.equal(await page.locator('.context-note').count(), 6);
      const firstNote = await page.locator('.context-note').first().innerText();
      assert.match(firstNote, /Синтетическое демо:/);
      await page.locator(".context-note").first().locator("summary").first().click();
      assert.match(await page.locator(".context-note").first().textContent(), /synthetic-demo \(confirmed, cli\)/);
      await settle('context');
      await shoot('demo-context');

      // 9. Overview: the same synthetic profile stays visually labelled data.
      await open('overview', '/brief?start_date=2026-09-11&end_date=2026-10-10');
      assert.equal(await page.locator(".overview-band").count(), 3);
      for (const [provider, count] of [["garmin", "25/30"], ["google", "23/30"]]) {
        const chip = page.locator('[data-sleep-average="' + provider + '"] .owner-meta-coverage');
        assert.equal(await chip.innerText(), count);
      }
      const rhr = page.locator("[data-rhr-evidence] > summary").first();
      await rhr.focus();
      await page.keyboard.press("Enter");
      await page.locator("[data-rhr-evidence][open] > div").waitFor();
      await page.keyboard.press("Escape");
      assert.equal(await page.locator("[data-rhr-evidence][open]").count(), 0);
      await settle('overview');
      await shoot('demo-overview');

      checks.push(`${width}px: weight brief, Garmin full/missing nights, Google full/partial nights, tennis/cycling activity, dated context, overview`);
    }
    assert.deepEqual(errors, []);
    assert.deepEqual(external, []);
    const result = {
      status: 'PASS',
      sha: git(['rev-parse', 'HEAD']),
      tree: git(['rev-parse', 'HEAD^{tree}']),
      browser: browser.version(),
      widths: [1024, 1440],
      checks,
      errors,
      external,
    };
    fs.writeFileSync(path.join(evidence, 'demo-browser.json'), JSON.stringify(result, null, 2));
    console.log(JSON.stringify({ sha: result.sha, browser: result.browser, cases: checks.length, errors, external }));
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
