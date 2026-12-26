// Drives the pages while something plays: the music goes on, and every page still works.
//
//   scripts/browser-tests.sh player
//
// It changes things, so it needs a fresh server. SHOTS=/some/folder also saves screenshots.
const { chromium } = require('playwright-core');
const U = process.env.PREVIEW_URL || 'http://127.0.0.1:8018';
const SHOTS = process.env.SHOTS;
let bad = 0;
const ok = (name, passed, got) => {
  if (!passed) bad++;
  console.log((passed ? 'ok   ' : 'FAIL ') + name + (passed || got === undefined ? '' : ' → ' + JSON.stringify(got)));
};
(async () => {
  const browser = await chromium.launch({ args: ['--no-sandbox', '--autoplay-policy=no-user-gesture-required'] });
  let requests = [], d, m;
  const unanswered = new Map();
  const open = async (options) => {
    const page = await (await browser.newContext(options)).newPage();
    page.setDefaultTimeout(6000);
    page.on('pageerror', (e) => ok('no page error', false, e.message));
    page.on('response', (r) => { if (r.status() >= 500) ok('no server error', false, r.url()); });
    page.on('request', (r) => requests.push(r.method() + ' ' + new URL(r.url()).pathname));
    page.on('request', (r) => unanswered.set(r, Date.now()));
    ['requestfinished', 'requestfailed'].forEach((name) => page.on(name, (r) => unanswered.delete(r)));
    return page;
  };
  // What was going on when something didn't come: a timeout alone says nothing about why.
  const scene = () => ({ url: location.href, ready: window.audioreapReady, stops: window.stops,
    waiting: [...document.querySelectorAll('.htmx-request')].map((el) => el.outerHTML.slice(0, 160)),
    dialogs: [...document.querySelectorAll('dialog[open]')].map((el) => el.id + ': ' + el.innerText.slice(0, 200)),
    said: document.getElementById('feedback-stack').innerText });
  const step = async (name, run) => {
    try { await run(); } catch (e) {
      ok(name + ' (threw)', false, [e.message.split('\n').slice(0, 8).join(' | '), (e.stack.match(/player\.js:\d+/g) || []).slice(0, 3), requests.slice(-10), [...unanswered].map(([r, since]) => `${new URL(r.url()).pathname} unanswered for ${Date.now() - since} ms`), await (name === 'phone' ? m : d).evaluate(scene)]);
    }
  };
  const shot = async (page, name) => { if (SHOTS) { await page.waitForTimeout(400); await page.screenshot({ path: `${SHOTS}/${name}.png` }); } };
  const settle = async (page) => { await page.waitForLoadState('domcontentloaded'); await page.waitForTimeout(80); await page.waitForFunction(() => window.audioreapReady && !document.querySelector('.htmx-request')); };
  const asked = (start) => requests.filter((r) => r.startsWith(start)).length;
  const play = async (page) => {
    await page.goto(U + '/library/browse?q=rumours'); await settle(page);
    await page.click('[aria-label="Play Dreams"]'); await page.waitForFunction(() => document.getElementById('audio-el').currentTime > 0.2);
    // It lasts twenty seconds; round and round it shows whether anything ever stopped it.
    await page.evaluate(() => {
      const audio = document.getElementById('audio-el');
      audio.loop = true;
      window.stops = [];
      ['pause', 'emptied', 'loadstart'].forEach((name) => audio.addEventListener(name, () => window.stops.push(name)));
    });
  };
  const playing = (page) => page.evaluate(() => Boolean(window.stops) && !window.stops.length && !document.getElementById('audio-el').paused);
  const heading = (page) => page.evaluate(() => document.getElementById('app-title').textContent.trim());
  const go = async (page, selector, path) => { await page.click(selector); await page.waitForURL('**' + path); await settle(page); };
  const top = (href) => `.nav-links a[href="${href}"]`;

  d = await open({ viewport: { width: 1280, height: 860 } });
  await step('from page to page', async () => {
    await play(d);
    for (const [href, name, title] of [['/acquire', 'Find', 'Find'], ['/jobs', 'Jobs', 'Jobs'], ['/settings', 'Settings', 'Settings'], ['/library', 'Library', 'Library'], ['/jobs', 'Jobs', 'Jobs'], ['/acquire', 'Find', 'Find']]) {
      await go(d, top(href), href + (href === '/jobs' ? '**' : ''));
      ok(`${name}: the music plays on`, await playing(d), await d.evaluate(() => window.stops));
      ok(`${name}: it is that page`, await heading(d) === name && (await d.title()).includes(title) && await d.getAttribute(top(href), 'aria-current') === 'page' && await d.locator('.nav-links [aria-current]').count() === 1, [await heading(d), await d.title()]);
      ok(`${name}: the bar is there`, await d.locator('#player-bar').isVisible() && await d.innerText('#player-title') === 'Dreams');
    }
    ok('the focus is on the new page', await d.evaluate(() => document.activeElement !== document.body && Boolean(document.activeElement.closest('main, #app-bar'))));
    await shot(d, 'playing-on-find');
  });
  await step('Find works, once', async () => {
    requests = [];
    await d.fill('#q', 'daft'); await d.keyboard.press('Enter'); await d.waitForSelector('#cloud-results .list-row'); await settle(d);
    ok('one search is one request', asked('GET /search/unified') === 1, requests);
    ok('playing still', await playing(d));
    await d.click('#acq-tabs [data-tab=discover]');
    ok('Discover', await d.locator('#acq-panel-discover').isVisible() && !(await d.locator('#acq-panel-search').isVisible()));
    await d.click('#acq-tabs [data-tab=search]');
  });
  await step('Jobs work, once', async () => {
    await go(d, top('/jobs'), '/jobs**'); await d.waitForSelector('#job-detail .review-detail');
    requests = [];
    await d.locator('[data-review-open]').nth(1).click(); await d.waitForURL('**job=**'); await settle(d);
    ok('one track is one request', requests.filter((r) => r.endsWith('/review-card')).length === 1, requests);
    await d.click('.jobs-tabs a:has-text("Failed"), [data-jobs-link]:has-text("Failed")'); await d.waitForURL('**view=failed**'); await settle(d);
    await d.goBack(); await d.waitForURL('**job=**'); await d.waitForSelector('#job-detail .review-detail');
    ok('Back within Jobs stays in Jobs', await playing(d) && await heading(d) === 'Jobs');
  });
  await step('Back and Forward', async () => {
    await go(d, top('/library'), '/library'); await go(d, 'main a[href="/library/albums"]', '/library/albums');
    const album = await d.locator('main a[href^="/library/albums/"]').first().getAttribute('href');
    await go(d, `main a[href="${album}"]`, album);
    await d.goBack(); await d.waitForURL('**/library/albums'); await d.waitForSelector('#library-form'); await settle(d);
    ok('Back is the page before', await d.locator('#library-form').count() === 1 && await playing(d));
    await d.goForward(); await d.waitForURL('**' + album); await d.waitForFunction(() => !document.getElementById('library-form')); await settle(d);
    await d.click('[data-back]'); await d.waitForURL('**/library/albums'); await d.waitForSelector('#library-form'); await settle(d);
    ok('so is the arrow', await playing(d));
    await d.fill('#library-form input[type=search]', 'homog'); await d.waitForURL('**q=homog**'); await settle(d);
    await go(d, top('/settings'), '/settings');
    await d.goBack(); await d.waitForURL('**q=homog**'); await d.waitForSelector('#library-form'); await settle(d);
    ok('a search is still there on the way back', await d.inputValue('#library-form input[type=search]') === 'homog' && await playing(d));
  });
  await step('covers of a page that was left', async () => {
    const fresh = await open({ viewport: { width: 1280, height: 860 } });   // with none of them in its cache
    const covers = () => [...unanswered.keys()].filter((r) => r.frame().page() === fresh && r.url().includes('/cover-art')).length;
    await play(fresh);
    let release; const held = new Promise((done) => { release = done; });
    await fresh.route('**/cover-art*', async (r) => { await held; await r.abort().catch(() => {}); });
    await go(fresh, top('/library'), '/library'); await go(fresh, 'main a[href="/library/albums"]', '/library/albums'); await fresh.waitForTimeout(300);
    const before = covers();
    await fresh.fill('#library-form input[type=search]', 'homog'); await fresh.waitForURL('**q=homog**'); await settle(fresh); await fresh.waitForTimeout(300);
    ok('nor are those of a list that was replaced', before > 5 && covers() < 5, [before, covers()]);
    await go(fresh, top('/settings'), '/settings'); await fresh.waitForTimeout(300);
    ok('they are not waited for', covers() === 0 && await playing(fresh), covers());
    release(); await fresh.context().close();
  });
  await step('a search that is answered too late', async () => {
    await go(d, top('/library'), '/library'); await go(d, 'main a[href="/library/albums"]', '/library/albums');
    let answered = 0;
    await d.route('**/library/albums/list*', async (r) => { await new Promise((done) => setTimeout(done, 900)); await r.continue().catch(() => {}); answered++; });
    const asking = d.waitForRequest('**/library/albums/list*');
    await d.fill('#library-form input[type=search]', 'homog'); await asking;
    await go(d, top('/settings'), '/settings'); await d.waitForTimeout(1300);
    ok('it leaves the next page and its address alone', answered > 0 && new URL(d.url()).pathname === '/settings' && await heading(d) === 'Settings' && await playing(d), [answered, d.url()]);
    await d.unroute('**/library/albums/list*');
  });
  await step('the editor and selecting', async () => {
    await go(d, top('/library'), '/library'); await go(d, 'main a[href^="/library/browse"]', '/library/browse**');
    await d.fill('#library-form input[type=search]', 'jóga'); await d.waitForSelector('[aria-label="Edit Jóga"]'); await settle(d);
    await d.click('[aria-label="Edit Jóga"]'); await d.waitForSelector('#track-editor');
    await d.fill('#track-editor [name=title]', 'Jóga (Live)'); requests = [];
    await d.click('[data-editor-save]'); await d.waitForFunction(() => !document.querySelector('dialog[open]')); await d.waitForSelector('.browse-row:has-text("Jóga (Live)")');
    ok('saved, once', requests.filter((r) => r.endsWith('/save-tags')).length === 1 && await playing(d), requests);
    await d.click('[data-select-start]'); await d.click('[data-select-all]');
    ok('selecting', (await d.innerText('[data-select-count] >> nth=0')).startsWith('1 '));
    await go(d, top('/acquire'), '/acquire**');
    ok('and nothing of it is left behind', await d.evaluate(() => audioreapBack() === false && !document.body.className));
  });
  await step('Settings', async () => {
    await go(d, top('/settings'), '/settings');
    await d.fill('#settings-q', 'bpm'); await d.click('a[href$="#task-tempo"]'); await d.waitForURL('**#task-tempo'); await settle(d);
    ok('a search for BPM leads to its task', await d.locator('#task-tempo').isVisible() && await playing(d));
    await d.click('#task-tempo button'); await d.waitForSelector('#task-tempo [role=progressbar]'); await shot(d, 'tempo');
    await d.waitForFunction(() => /12 found/.test(document.getElementById('task-tempo').innerText), null, { timeout: 12000 });
    ok('it says how it goes and went', true);
  });
  await step('the server sends us on', async () => {
    await go(d, top('/library'), '/library');
    const say = async (headers, path) => {
      await d.route('**/pretend', (r) => r.fulfill({ status: 200, headers, body: '' }));
      await d.evaluate(() => { document.querySelector('main').dataset.old = '1'; htmx.ajax('POST', '/pretend', { target: 'main', swap: 'none' }); });
      await d.waitForFunction(() => !document.querySelector('main').dataset.old); await d.waitForURL('**' + path); await d.unroute('**/pretend'); await settle(d);
    };
    await say({ 'HX-Refresh': 'true' }, '/library'); ok('the same page again', await playing(d));
    await say({ 'HX-Redirect': '/library/artists' }, '/library/artists'); ok('another page', await playing(d) && await d.locator('#library-form').count() === 1);
  });
  await step('two at once', async () => {
    await d.route(U + '/settings', async (r) => { await new Promise((done) => setTimeout(done, 500)); await r.continue().catch(() => {}); });
    await d.click(top('/settings')); await d.click(top('/acquire')); await d.waitForTimeout(900); await settle(d);
    ok('the last one counts', await heading(d) === 'Find' && new URL(d.url()).pathname === '/acquire' && await playing(d), d.url());
    await d.unroute(U + '/settings');
  });
  await step('closed', async () => {
    await d.click('#player-close'); await d.goBack(); await d.waitForFunction(() => !window.stops); await settle(d);
    ok('without music Back loads the page', await d.locator('#library-form').count() === 1, d.url());
    await d.evaluate(() => { window.before = true; }); await go(d, top('/jobs'), '/jobs**');
    ok('and so does a link', await d.evaluate(() => !window.before));
  });
  await step('when it can’t be exchanged', async () => {
    await play(d);
    await d.route(U + '/settings', (r) => (r.request().resourceType() === 'fetch' ? r.abort() : r.continue()));
    await d.click(top('/settings')); await d.waitForFunction(() => !window.stops && document.readyState === 'complete');
    ok('the link is followed', await heading(d) === 'Settings'); await d.unroute(U + '/settings');
  });

  m = await open({ viewport: { width: 360, height: 780 }, hasTouch: true, isMobile: true });
  await step('phone', async () => {
    await play(m);
    await go(m, '#tab-bar a[href="/jobs"]', '/jobs**'); await m.locator('[data-review-open]').first().click(); await m.waitForSelector('#job-detail .review-detail'); await settle(m);
    ok('a review on a phone', await m.evaluate(() => document.body.classList.contains('review-open')) && await playing(m));
    await m.goBack(); await m.waitForFunction(() => !document.body.classList.contains('review-open'));
    ok('Back closes it', await heading(m) === 'Jobs' && await playing(m));
    await go(m, '#tab-bar a[href="/library"]', '/library'); await shot(m, 'playing-phone');
    ok('and the tabs work', await playing(m) && await m.locator('#tab-bar .active').innerText() === 'Library' && await m.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth));
    await m.goBack(); await m.waitForURL('**/jobs**'); await m.waitForSelector('#job-list'); await settle(m);
    ok('Back to Jobs shows the list', !(await m.evaluate(() => document.body.classList.contains('review-open'))) && await playing(m));
  });
  await browser.close();
  console.log(bad ? `\n${bad} failed` : '\nall passed');
  process.exit(bad ? 1 : 0);
})();
