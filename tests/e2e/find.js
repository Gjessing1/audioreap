// Drives the Find page's search bar in a browser against the isolated preview server.
//
//   .venv/bin/python -m uvicorn tests.e2e.acquisition_preview:app --port 8018
//   docker run --rm --network host -v "$PWD/tests/e2e:/work" -w /tmp mcr.microsoft.com/playwright:v1.61.1-noble \
//     sh -c "npm i --no-audit --no-fund playwright-core@1.61.1 >/dev/null && NODE_PATH=/tmp/node_modules node /work/find.js"
//
// SHOTS=/some/folder also saves screenshots.
const { chromium } = require('playwright-core');
const U = process.env.PREVIEW_URL || 'http://127.0.0.1:8018';
const SHOTS = process.env.SHOTS;
let bad = 0;
const ok = (name, passed, got) => {
  if (!passed) bad++;
  console.log((passed ? 'ok   ' : 'FAIL ') + name + (passed || got === undefined ? '' : ' → ' + JSON.stringify(got)));
};
(async () => {
  const browser = await chromium.launch({ args: ['--no-sandbox'] });
  const open = async (options, init) => {
    const context = await browser.newContext(options);
    if (init) await context.addInitScript(init);
    const page = await context.newPage();
    page.setDefaultTimeout(5000);
    page.on('pageerror', (e) => ok('no page error', false, e.message));
    page.searches = [];
    page.on('request', (r) => { const u = new URL(r.url()); if (u.pathname === '/search/unified') page.searches.push(u.searchParams.get('q')); });
    return page;
  };
  const step = async (name, run) => { try { await run(); } catch (e) { ok(name + ' (threw)', false, e.message.split('\n').slice(0, 8).join(' | ')); } };
  const shot = async (page, name) => { if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png` }); };
  const recents = (page) => page.locator('#recent-list li a').allInnerTexts();
  const field = (page) => page.locator('#search-form .search-field');

  const d = await open({ viewport: { width: 1280, height: 800 }, permissions: ['clipboard-read', 'clipboard-write'] });
  await step('empty', async () => {
    await d.goto(U + '/acquire');
    ok('the page is called Find', await d.textContent('h1') === 'Find' && (await d.title()).startsWith('Find'));
    ok('ready to type', await d.evaluate(() => document.activeElement.id) === 'q');
    ok('says there are no recent searches', await d.locator('#recent-empty').isVisible() && !(await d.locator('[data-recent-clear]').isVisible()));
    const bar = await field(d).boundingBox(), main = await d.locator('#acq-tabs').boundingBox();
    ok('the bar is as wide as the page', Math.abs(bar.width - main.width) < 2, [bar.width, main.width]);
    ok('Paste is shown, Clear is not', await field(d).locator('[data-field-paste]').isVisible() && !(await field(d).locator('[data-field-clear]').isVisible()));
    await d.keyboard.press('Enter'); await d.waitForTimeout(200);
    ok('Enter on nothing searches nothing', d.searches.length === 0 && d.url().endsWith('/acquire'), [d.searches, d.url()]);
    await shot(d, 'desktop-empty');
  });
  await step('typing', async () => {
    await d.keyboard.type('daft pu', { delay: 30 });
    await d.waitForSelector('#search-artists .acquire-artist');
    ok('a pause searches once', d.searches.join('|') === 'daft pu', d.searches);
    ok('typing alone is not remembered', (await d.evaluate(() => localStorage.getItem('ar-recent-searches'))) === null);
    await d.keyboard.type('nk'); await d.keyboard.press('Enter'); await d.waitForTimeout(900); await d.waitForURL('**q=daft+punk').catch(() => {});
    ok('Enter searches at once and only once', d.searches.join('|') === 'daft pu|daft punk', d.searches);
    ok('address follows', d.url().endsWith('/acquire?q=daft+punk'), d.url());
    ok('recent searches give way to results', !(await d.locator('#recent-searches').isVisible()));
    ok('one way to enter a link', await d.locator('#acq-panel-search form input:not([type=hidden]):not([type=checkbox])').count() === 1);
    await shot(d, 'desktop-results');
  });
  await step('clear', async () => {
    await field(d).locator('[data-field-clear]').click();
    ok('Clear empties bar, results and address', await d.inputValue('#q') === '' && !(await d.locator('#acquire-results > *').count()) && d.url().endsWith('/acquire'), d.url());
    ok('and shows the search', (await recents(d)).join('|') === 'daft punk', await recents(d));
    ok('focus stays in the bar', await d.evaluate(() => document.activeElement.id) === 'q');
    await d.waitForTimeout(700); ok('nothing more is asked for', d.searches.length === 2, d.searches);
  });
  await step('slow answer', async () => {
    await d.route('**/search/unified*', async (r) => { await new Promise((f) => setTimeout(f, 500)); await r.continue().catch(() => {}); });
    await d.keyboard.type('late'); await d.keyboard.press('Enter'); await d.waitForTimeout(150);
    await field(d).locator('[data-field-clear]').click(); await d.waitForTimeout(800);
    ok('an answer to a cleared search is dropped', !(await d.locator('#acquire-results > *').count()));
    await d.unroute('**/search/unified*');
  });
  await step('recents', async () => {
    await d.keyboard.type('DAFT PUNK'); await d.keyboard.press('Enter'); await d.waitForTimeout(300);
    await d.goto(U + '/acquire');
    ok('newest first, no doubles', (await recents(d)).join('|') === 'DAFT PUNK|late', await recents(d));
    await d.click('[aria-label="Remove late"]');
    ok('one can be removed', (await recents(d)).join('|') === 'DAFT PUNK', await recents(d));
    await d.evaluate(() => { localStorage.setItem('ar-recent-searches', JSON.stringify(['<img src=x onerror=alert(1)>', 'AC/DC & Friends?', ...'abcdef'])); });
    for (const q of ['g', 'h']) { await d.fill('#q', q); await d.press('#q', 'Enter'); }
    await d.goto(U + '/acquire');
    ok('eight are kept, as text', (await recents(d)).length === 8 && (await recents(d))[2].startsWith('<img') && !(await d.locator('#recent-list img').count()), await recents(d));
    await shot(d, 'desktop-recent');
    await d.click('text=AC/DC & Friends?'); await d.waitForSelector('#search-artists .acquire-artist');
    ok('a recent search runs again', await d.inputValue('#q') === 'AC/DC & Friends?');
    await d.goBack(); await d.waitForTimeout(300);
    ok('Back returns to the list, reordered', (await recents(d))[0] === 'AC/DC & Friends?', await recents(d));
    await d.click('[data-recent-clear]'); ok('Clear all', await d.locator('#recent-empty').isVisible());
    await d.evaluate(() => localStorage.setItem('ar-recent-searches', '{broken')); await d.reload();
    ok('broken storage reads as none', await d.locator('#recent-empty').isVisible());
  });
  await step('artist and back', async () => {
    await d.fill('#q', 'Daft Punk'); await d.press('#q', 'Enter');
    await d.locator('#search-artists .acquire-artist').first().click(); await d.waitForSelector('.releases');
    ok('an artist has a page of their own', /\/discography\/artist-0/.test(d.url()) && await d.textContent('#app-title') === 'Daft Punk', d.url());
    await d.goBack(); await d.waitForSelector('#search-artists .acquire-artist');
    ok('Back from an artist keeps the query', await d.inputValue('#q') === 'Daft Punk', await d.inputValue('#q'));
    d.searches.length = 0;
    await d.fill('#q', 'Air'); await d.press('#q', 'Enter'); await d.waitForTimeout(900);
    ok('the bar still searches, once', d.searches.join('|') === 'Air', d.searches);
  });
  await step('filters', async () => {
    await d.goto(U + '/acquire?q=Daft+Punk');
    for (const id of ['search-artists', 'search-albums', 'local-results', 'cloud-results']) await d.waitForSelector(`#${id} .list-row`);
    const shown = async () => (await d.locator('#acquire-results .list-row:visible').count());
    const all = await shown();
    await d.click('[data-show="albums"]'); const albums = await shown();
    ok('one kind of result at a time', albums > 0 && albums < all && !(await d.locator('#search-artists').isVisible()), [albums, all]);
    await d.click('[data-show="tracks"]'); await d.check('[name=track-source][value=library]');
    ok('tracks from one source', await d.locator('#local-results').isVisible() && !(await d.locator('#cloud-results').isVisible()));
    await d.check('[name=track-source][value=""]'); await d.click('[data-show=""]');
    ok('no search button beside a search bar', !(await d.locator('#jump-btn').isVisible()));
  });
  await step('releases', async () => {
    await d.goto(U + '/discography/artist-0'); await d.waitForSelector('.releases');
    const titles = () => d.locator('.release:visible .release__title').allInnerTexts();
    ok('studio albums first, newest first', (await titles()).join('|') === 'Random Access Memories|Human After All|Discovery|Homework', await titles());
    await d.locator('[data-editions]').first().click();
    ok('other editions on request', (await titles())[1].includes('10th Anniversary'), await titles());
    await d.selectOption('[data-disco-sort]', 'title'); ok('sorted by title', (await titles())[0] === 'Discovery', await titles());
    await d.click('[data-disco-layout]'); ok('as a list', await d.getAttribute('.releases', 'data-layout') === 'list');
    await d.fill('[data-disco-filter]', 'lucky'); ok('the filter looks everywhere', (await titles()).join() === 'Get Lucky', await titles());
    await d.fill('[data-disco-filter]', '');
    await d.locator('.release__open:visible').first().click(); await d.waitForSelector('#album-sheet[open] .track-list');
    ok('an album opens its tracks', await d.locator('#album-sheet .track-row').count() > 0);
    await d.keyboard.press('Escape'); await d.waitForTimeout(100);
    ok('nothing to tick until selecting', !(await d.locator('.release__check:visible').count()));
    await d.click('[data-disco-select]'); await d.locator('.release__open:visible').first().click();
    ok('a tap selects, and opens nothing', await d.textContent('[data-bulk-get]') === 'Get 1 release' && !(await d.locator('#album-sheet[open]').count()), await d.textContent('[data-bulk-get]'));
    await d.evaluate(() => htmx.ajax('GET', '/discography/artist-0/releases', { target: '[data-releases]', swap: 'innerHTML' })); await d.waitForTimeout(300);
    ok('the rest arriving keeps what is ticked', await d.textContent('[data-bulk-get]') === 'Get 1 release', await d.textContent('[data-bulk-get]'));
    await d.evaluate(() => window.audioreapStopSelecting());
    ok("Android's Back leaves selecting", !(await d.locator('[data-disco-bulk]').isVisible()));
    await d.click('[data-disco-layout]');
    await d.goto(U + '/discography'); await d.waitForSelector('.artist-tile');
    ok('Discover says why', /Because you have Daft Punk/.test(await d.textContent('#acq-panel-discover')));
  });
  await step('library and back', async () => {
    await d.goto(U + '/library'); await d.locator('.library-nav >> text=Albums').click();
    await d.waitForURL('**/library/albums'); const back = d.waitForEvent('load'); await d.goBack().catch(() => {}); await back;
    ok('Back in the library returns to it', d.url().endsWith('/library'), d.url());
    ok('Back in the library leaves dialogs working', await d.evaluate(() => { requestConfirmation({ title: 'Still here' }); return document.getElementById('confirm-dialog').open; }));
  });
  await step('paste', async () => {
    await d.goto(U + '/acquire');
    const copy = (text) => d.evaluate((t) => navigator.clipboard.writeText(t), text);
    await copy('  https://youtu.be/dQw4w9WgXcQ\n'); await field(d).locator('[data-field-paste]').click();
    await d.waitForSelector('text=Track from youtu.be'); ok('the Paste button searches for the link', await d.inputValue('#q') === 'https://youtu.be/dQw4w9WgXcQ');
    await shot(d, 'desktop-link');
    await d.goto(U + '/acquire'); d.searches.length = 0;
    await copy('https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123'); await d.focus('#q'); await d.keyboard.press('Control+V');
    await d.waitForSelector('text=Only this track'); await d.waitForTimeout(700);
    ok('a pasted link is looked at once', d.searches.length === 1, d.searches);
    ok('a song in a playlist offers both', await d.locator('text=Preview playlist').isVisible() && await d.inputValue('.acquire-url-result [name=url]') === 'https://www.youtube.com/watch?v=dQw4w9WgXcQ');
    await d.goto(U + '/acquire'); await copy(' '); await field(d).locator('[data-field-paste]').click();
    await d.waitForSelector('text=There is no text on the clipboard'); ok('an empty clipboard is said', true);
  });
  await step('playlists', async () => {
    await d.goto(U + '/playlists');
    const bar = d.locator('#playlist-form .search-field');
    ok('the playlist bar offers Paste, then Preview', await bar.locator('[data-field-paste]').isVisible() && !(await bar.locator('.search-field__submit').isVisible()));
    await d.fill('#playlist-url', 'https://open.spotify.com/playlist/x');
    ok('Preview once there is a link', await bar.locator('.search-field__submit').isVisible() && !(await bar.locator('[data-field-paste]').isVisible()));
    const asked = d.waitForRequest('**/playlists/resolve'); await d.route('**/playlists/resolve', (r) => r.fulfill({ body: '' }));
    await d.press('#playlist-url', 'Enter'); ok('Enter previews', /open\.spotify/.test((await asked).postData()));
    await shot(d, 'desktop-playlists');
  });

  for (const [theme, width] of [['light', 320], ['dark', 390]]) {
    await step('phone', async () => {
      const m = await open({ viewport: { width, height: 780 }, hasTouch: true, isMobile: true, colorScheme: theme });
      await m.goto(U + '/acquire'); ok(`${width}: tab says Find`, (await m.textContent('#tab-bar .active')).trim() === 'Find');
      await m.tap('#q'); await m.fill('#q', 'Daft Punk'); await m.press('#q', 'Enter');
      ok(`${width}: Enter puts the keyboard away`, await m.evaluate(() => document.activeElement.id) !== 'q');
      await m.waitForSelector('#cloud-results .search-track-card'); await shot(m, `phone-${theme}-results`);
      const wide = () => m.evaluate(() => document.documentElement.scrollWidth - innerWidth);
      ok(`${width}: nothing sticks out`, await wide() <= 0, await wide());
      await field(m).locator('[data-field-clear]').tap(); await m.waitForTimeout(200); await shot(m, `phone-${theme}-recent`);
      const small = await m.evaluate(() => Array.from(document.querySelectorAll('.search-field button, .recent-searches a, .recent-searches button'))
        .filter((el) => el.offsetParent && (el.offsetHeight < 40 || el.offsetWidth < 40)).map((el) => el.outerHTML.slice(0, 80)));
      ok(`${width}: controls are big enough to touch`, !small.length, small);
      await m.goto(U + '/playlists'); await m.fill('#playlist-url', 'https://open.spotify.com/playlist/x'); await shot(m, `phone-${theme}-playlists`);
      ok(`${width}: playlists fit`, await wide() <= 0, await wide());
    });
  }
  const shell = (method) => `window.Capacitor = { Plugins: { AudioreapNative: { ${method} } } };`;
  await step('app', async () => {
    const phone = { viewport: { width: 390, height: 780 }, hasTouch: true, isMobile: true };
    const app = await open(phone, shell("readClipboard: async () => ({ text: 'from the shell' })"));
    await app.goto(U + '/acquire'); await field(app).locator('[data-field-paste]').tap(); await app.waitForSelector('#search-artists');
    ok('app: Paste asks the shell', await app.inputValue('#q') === 'from the shell');
    const old = await open(phone, shell('')); await old.goto(U + '/acquire');
    ok('older app: no Paste button', !(await field(old).locator('[data-field-paste]').isVisible()));
    const no = await open(phone, shell("readClipboard: async () => { throw new Error('no'); }"));
    await no.goto(U + '/acquire'); await field(no).locator('[data-field-paste]').tap();
    await no.waitForSelector('text=The clipboard could not be read'); ok('a refusal is explained', true);
  });
  await browser.close();
  console.log(bad ? `${bad} failed` : 'all passed');
  process.exitCode = bad ? 1 : 0;
})();
