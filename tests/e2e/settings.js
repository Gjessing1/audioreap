// Drives Settings in a browser against the isolated preview server.
//
//   scripts/browser-tests.sh settings
//
// It changes settings, so start the server fresh. SHOTS=/some/folder also saves screenshots.
const { chromium } = require('playwright-core');
const U = process.env.PREVIEW_URL || 'http://127.0.0.1:8018';
const SHOTS = process.env.SHOTS;
let bad = 0;
const ok = (name, passed, got) => {
  if (!passed) bad++;
  console.log((passed ? 'ok   ' : 'FAIL ') + name + (passed || got === undefined ? '' : ' → ' + JSON.stringify(got)));
};

// What the Android shell puts in the page, as far as Settings asks it.
const shell = (phone) => {
  const calls = window.calls = [];
  let on = false, updating = null;
  window.Capacitor = { Plugins: { AudioreapNative: {
    getInfo: async () => ({ versionCode: phone.versionCode, versionName: phone.versionName }),
    getSystemTheme: async () => ({ dark: false }),
    pushStatus: async () => ({ enabled: on, granted: phone.granted }),
    enablePush: async () => { on = phone.granted; return { enabled: on, granted: phone.granted }; },
    disablePush: async () => { on = false; return { token: 't' }; },
    updatePermission: async () => ({ canInstall: phone.canInstall }),
    openInstallSettings: async () => { calls.push('openInstallSettings'); },
    updateStatus: async () => ({ total: 100, copied: 40 }),
    installUpdate: () => { calls.push('installUpdate'); return new Promise(() => {}); },
  } } };
};

(async () => {
  const browser = await chromium.launch({ args: ['--no-sandbox'] });
  const open = async (options, phone) => {
    const context = await browser.newContext(options);
    if (phone) await context.addInitScript(shell, phone);
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    page.on('pageerror', (e) => ok('no page error', false, e.message));
    page.on('response', (r) => { if (r.status() >= 500 && !page.failing) ok('no server error', false, r.url()); });
    return page;
  };
  const step = async (name, run) => { try { await run(); } catch (e) { ok(name + ' (threw)', false, e.message.split('\n').slice(0, 8).join(' | ')); } };
  const shot = async (page, name) => { if (SHOTS) { await page.waitForTimeout(350); await page.screenshot({ path: `${SHOTS}/settings-${name}.png` }); } };
  const settle = async (page) => { await page.waitForLoadState('domcontentloaded'); await page.waitForTimeout(80); await page.waitForFunction(() => window.htmx && !document.querySelector('.htmx-request')); };
  const path = (page) => page.url().replace(U, '');
  const value = (page, key) => page.locator(`#pref-${key} .pref__value`).innerText();
  const toasts = (page) => page.locator('.status-toast').count();
  const phone = { viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true };

  const m = await open(phone);
  await step('categories on a phone', async () => {
    await m.goto(U + '/library'); await m.click('#tab-bar >> text=Settings'); await settle(m); await shot(m, 'phone');
    ok('only the categories', path(m) === '/settings' && await m.locator('.pref--category').count() === 7 && !(await m.locator('.settings__pane').isVisible()));
    await m.click('.pref--category:has-text("Library")'); await m.waitForURL('**/settings/library'); await settle(m); await shot(m, 'phone-library');
    ok('a page of its own', (await m.innerText('#app-title')) === 'Library settings' && !(await m.locator('.settings__nav').isVisible()));
    ok('says first that it is for everybody', (await m.innerText('#settings-body')).startsWith('These settings apply to the whole server'));
    ok('no save bar', !(await m.locator('text=Save changes').count()));
    await m.locator('#app-bar > a').first().click(); await m.waitForURL('**/settings'); await m.waitForSelector('.pref--category:visible'); await settle(m);
    ok('back to the categories', await m.locator('.pref--category').first().isVisible());
  });
  await step('a switch saves itself', async () => {
    await m.goto(U + '/settings/library'); await settle(m);
    const box = m.locator('#set-auto_fix_tags_enabled'), was = await box.isChecked();
    await m.click('#pref-auto_fix_tags_enabled .pref__title'); await settle(m);
    ok('the whole row can be pressed, and nothing is said about it', await box.isChecked() === !was && await toasts(m) === 0);
    await m.reload(); await settle(m);
    ok('and it is kept', await box.isChecked() === !was);
    m.failing = true;
    await m.route('**/settings/values/**', (r) => r.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"Not saved: the server can’t write its settings."}' }));
    await m.click('#pref-auto_fix_tags_enabled .pref__title');
    await m.waitForSelector('.status-toast--error:has-text("Not saved")'); await shot(m, 'phone-failed');
    ok('a failure is said, and the switch goes back', await box.isChecked() === !was);
    await m.unroute('**/settings/values/**'); m.failing = false;
    await m.click('.status-toast__retry'); await settle(m);
    ok('trying again saves it', await box.isChecked() === was && await toasts(m) === 0);
  });
  await step('a number', async () => {
    ok('says Off, not 0', await value(m, 'rescan_interval_minutes') === 'Off', await value(m, 'rescan_interval_minutes'));
    await m.click('#set-rescan_interval_minutes'); await m.waitForSelector('dialog.pick[open]'); await shot(m, 'phone-number');
    await m.click('dialog[open] label:has-text("Daily")'); await m.click('dialog[open] >> text=Cancel');
    ok('Cancel changes nothing', await value(m, 'rescan_interval_minutes') === 'Off');
    await m.click('#set-rescan_interval_minutes');
    ok('and is not remembered', await m.locator('dialog[open] input[value="0"]').isChecked());
    await m.click('dialog[open] label:has-text("Daily")'); await m.click('dialog[open] >> text=Save'); await m.waitForSelector('#pref-rescan_interval_minutes .pref__value:has-text("Daily")');
    ok('in words, quietly', !(await m.locator('dialog[open]').count()) && await toasts(m) === 0);
    await m.waitForFunction(() => document.activeElement.id === 'set-rescan_interval_minutes');
    ok('the focus is on the row', true);
    await m.click('#set-rescan_interval_minutes'); await m.click('dialog[open] label:has-text("Custom")');
    ok('a number of your own has the focus', await m.evaluate(() => document.activeElement.name) === 'custom');
    await m.keyboard.type('5000'); await m.click('dialog[open] >> text=Save');
    ok('too much is refused', await m.locator('dialog[open]').count() === 1);
    await m.fill('dialog[open] [name=custom]', '90'); await shot(m, 'phone-custom'); await m.keyboard.press('Enter'); await m.waitForSelector('#pref-rescan_interval_minutes .pref__value:has-text("Every 90 minutes")');
    ok('any other is saved', true);
    ok('Back closes a dialog first', await (async () => { await m.click('#set-min_bitrate_kbps'); return await m.evaluate(() => window.audioreapBack()) && !(await m.locator('dialog[open]').count()) && path(m) === '/settings/library'; })());
  });
  await step('a restart is said', async () => {
    await m.goto(U + '/settings/downloads'); await settle(m);
    await m.click('#set-worker_concurrency'); await shot(m, 'phone-concurrent'); await m.click('dialog[open] label:has-text("4")'); await m.click('dialog[open] >> text=Save');
    await m.waitForSelector('#pref-worker_concurrency .pref__sub:has-text("Restart")'); await shot(m, 'phone-restart');
    ok('until the worker uses it', await value(m, 'worker_concurrency') === '4');
    await m.click('[aria-label=More]'); await m.click('text=Reset to defaults'); await m.click('#confirm-dialog-accept'); await m.waitForSelector('#pref-worker_concurrency .pref__value:has-text("2")');
    ok('the page can be reset', !(await m.locator('text=Restart the server').count()));
  });
  await step('search', async () => {
    await m.click('[aria-label="Search settings"]'); await m.waitForURL('**/settings');
    ok('ready to type', await m.evaluate(() => document.activeElement.id) === 'settings-q');
    await m.keyboard.type('karaoke'); await m.waitForURL('**/settings?q=karaoke'); await settle(m); await shot(m, 'phone-search');
    ok('other words find it', (await m.locator('.settings-found .pref__title').allInnerTexts()).join() === 'Fetch lyrics');
    await m.click('.settings-found a'); await m.waitForURL('**/settings/library#set-lyrics_enabled');
    await m.waitForFunction(() => document.activeElement.id === 'set-lyrics_enabled'); await shot(m, 'phone-arrived');
    ok('and lead to the setting itself', await m.locator('#pref-lyrics_enabled').evaluate((el) => el.classList.contains('is-found')));
    await m.goBack(); await m.waitForURL('**/settings?q=karaoke');
    ok('Back returns to the results', await m.locator('.settings-found a').count() === 1 && await m.inputValue('#settings-q') === 'karaoke');
    await m.fill('#settings-q', 'zzzz'); await m.waitForSelector('text=No settings match');
    await m.click('[data-settings-clear]'); await m.waitForSelector('.pref--category');
    ok('cleared, the categories are back', path(m) === '/settings');
  });
  await step('every page fits a phone', async () => {
    for (const page of ['', '/appearance', '/notifications', '/downloads', '/library', '/server', '/advanced', '/advanced/youtube', '/advanced/configuration', '/about']) {
      await m.goto(U + '/settings' + page); await settle(m); await shot(m, 'phone' + (page || '/root').replace(/\//g, '-'));
      const wide = await m.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      const small = await m.evaluate(() => [...document.querySelectorAll('main :is(button, a.btn, a.pref, label.pref, summary)')].filter((el) => el.getClientRects().length && el.getBoundingClientRect().height < 40).map((el) => el.outerHTML.slice(0, 90)));
      ok(`${page || 'categories'}`, wide <= 0 && !small.length, [wide, small]);
    }
  });

  const d = await open({ viewport: { width: 1280, height: 860 } });
  await step('side by side', async () => {
    await d.goto(U + '/settings'); await settle(d); await shot(d, 'desktop');
    ok('the first category is open', await d.locator('.settings__nav').isVisible() && await d.innerText('#settings-title') === 'Appearance');
    await d.click('#set-theme'); await d.click('dialog[open] label:has-text("Dark")'); await d.click('dialog[open] >> text=Save');
    ok('the theme changes', await d.getAttribute('html', 'data-theme') === 'dark' && await d.innerText('[data-theme-value]') === 'Dark');
    await d.reload(); ok('and is remembered', await d.innerText('[data-theme-value]') === 'Dark');
    await d.click('.pref--category:has-text("Library")'); await d.waitForURL('**/settings/library'); await settle(d); await shot(d, 'desktop-library');
    ok('one page beside the categories', await d.locator('.settings__nav [aria-current]').innerText().then((t) => t.startsWith('Library')) && !(await d.locator('#app-bar > a').isVisible()));
    await d.goto(U + '/admin/config'); ok('the old address still works', path(d) === '/settings');
    await d.goto(U + '/health'); ok('and that of the status page', path(d) === '/settings/server');
  });
  await step('server', async () => {
    await d.waitForSelector('#state-navidrome:has-text("Connected")'); await shot(d, 'desktop-server');
    ok('everything has a state', /Running/.test(await d.innerText('#state-downloads')) && /GB free/.test(await d.innerText('#state-storage')));
    await d.click('#task-ytdlp button'); await d.waitForSelector('#task-ytdlp [role=progressbar]', { timeout: 8000 });
    ok('the engine updates in its row', true);
  });
  await step('sign-in and configuration', async () => {
    await d.goto(U + '/settings/advanced'); await d.click('.settings__pane a:has-text("YouTube sign-in")'); await d.waitForURL('**/youtube');
    await d.fill('textarea', 'nothing useful'); await d.click('.pref-form button[type=submit]'); await d.waitForSelector('.status-toast--error:has-text("not a cookies.txt")');
    ok('a wrong file is refused, and what was pasted stays', await d.inputValue('textarea') === 'nothing useful');
    await d.fill('textarea', '.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tvery-secret'); await d.click('.pref-form button[type=submit]'); await d.waitForSelector('text=Signed in');
    ok('saved, and never shown', !(await d.content()).includes('very-secret')); await shot(d, 'desktop-signed-in');
    await d.click('text=Remove'); await d.click('#confirm-dialog-accept'); await d.waitForSelector('text=Not signed in');
    ok('and removed', true);
    await d.goto(U + '/settings/advanced/configuration'); await settle(d); await shot(d, 'desktop-configuration');
    ok('lists what differs, in words', /Every 90 minutes · default is Off/.test(await d.innerText('#settings-changed')), await d.innerText('#settings-changed'));
    const changed = await d.locator('#settings-changed .pref').count();
    await d.click('[aria-label="Reset Automatic library scan"]'); await d.waitForSelector('[aria-label="Reset Automatic library scan"]', { state: 'detached' });
    ok('one can be reset by itself', await d.locator('#settings-changed .pref').count() === changed - 1);
    await d.goto(U + '/settings/library'); await d.click('.settings__nav a:has-text("Appearance")'); await d.waitForURL('**/appearance');
    await d.evaluate(() => fetch('/settings/values/min_bitrate_kbps', { method: 'POST', body: new URLSearchParams({ value: '256' }) }));
    await d.goBack(); await d.waitForSelector('#pref-min_bitrate_kbps .pref__value:has-text("256 kbps")');
    ok('Back shows the value of now', true);
  });
  await step('browser: app and notifications', async () => {
    await d.goto(U + '/settings/about'); await d.waitForSelector('#about-app:not([hidden])'); await shot(d, 'desktop-about');
    ok('a browser is offered the app', await d.innerText('[data-app=action]') === 'Download' && !(await d.locator('[data-app=available-row]').isVisible()));
    await d.goto(U + '/settings/notifications'); await d.waitForSelector('#notifications-app:not([hidden])');
    ok('and says where notifications are', await d.isDisabled('#set-notifications') && (await d.innerText('#sub-notifications')).includes('Android app'));
  });

  await step('in the app', async () => {
    const a = await open(phone, { versionCode: 12, versionName: '0.9.0', granted: true, canInstall: true });
    await a.goto(U + '/settings/about'); await a.waitForSelector('[data-app=action]:has-text("Update")'); await shot(a, 'app-update');
    ok('both versions, one button', await a.innerText('[data-app=installed]') === '0.9.0' && await a.innerText('[data-app=available]') === '9.9.0' && await a.locator('#about-app button:visible').count() === 1);
    await a.click('[data-app=action]'); await a.waitForSelector('[data-app=status]:has-text("40%")'); await shot(a, 'app-downloading');
    ok('it downloads in place', await a.locator('[data-app=progress]').isVisible() && !(await a.locator('[data-app=action]').isVisible()));
    await a.goto(U + '/settings/notifications'); await a.waitForSelector('#set-notifications:not([disabled])');
    await a.route('**/api/push/**', (r) => r.fulfill({ contentType: 'application/json', body: '{"token":"t"}' }));
    await a.click('#pref-notifications'); await a.waitForSelector('#set-notifications:checked:not([disabled])', { state: 'attached' }); await shot(a, 'app-notifications');
    await a.reload(); ok('turned on by its row', true);
  });
  await step('in the app, up to date and blocked', async () => {
    const a = await open(phone, { versionCode: 99, versionName: '9.9.0', granted: false, canInstall: true });
    await a.goto(U + '/settings/about'); await a.waitForSelector('[data-app=status]:has-text("Up to date")'); await shot(a, 'app-current');
    ok('then the button only asks', await a.innerText('[data-app=action]') === 'Check for updates' && await a.locator('[data-app=action].btn-tonal').count() === 1 && !(await a.locator('[data-app=available-row]').isVisible()));
    await a.goto(U + '/settings/notifications'); await a.waitForSelector('#set-notifications:not([disabled])', { state: 'attached' });
    await a.route('**/api/push/**', (r) => r.fulfill({ contentType: 'application/json', body: '{"token":"t"}' }));
    await a.click('#pref-notifications'); await a.waitForSelector('#sub-notifications:has-text("Blocked by Android")');
    ok('a refusal is explained, and the switch is off', !(await a.isChecked('#set-notifications'))); await shot(a, 'app-blocked');
  });
  await browser.close();
  console.log(bad ? `\n${bad} failed` : '\nall passed');
  process.exit(bad ? 1 : 0);
})();
