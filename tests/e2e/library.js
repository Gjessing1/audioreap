// Drives the Library and its Health page in a browser against the isolated preview server.
//
//   .venv/bin/python -m uvicorn tests.e2e.acquisition_preview:app --port 8018
//   docker run --rm --network host -v "$PWD/tests/e2e:/work" -w /tmp mcr.microsoft.com/playwright:v1.61.1-noble \
//     sh -c "npm i --no-audit --no-fund playwright-core@1.61.1 >/dev/null && NODE_PATH=/tmp/node_modules node /work/library.js"
//
// It fixes things, so start the server fresh. SHOTS=/some/folder also saves screenshots.
// PART=lists, pages, health or phone runs only that; each needs a server of its own when run together.
const { chromium } = require('playwright-core');
const U = process.env.PREVIEW_URL || 'http://127.0.0.1:8018';
const SHOTS = process.env.SHOTS;
const PART = process.env.PART;
let bad = 0;
const ok = (name, passed, got) => {
  if (!passed) bad++;
  console.log((passed ? 'ok   ' : 'FAIL ') + name + (passed || got === undefined ? '' : ' → ' + JSON.stringify(got)));
};
(async () => {
  const browser = await chromium.launch({ args: ['--no-sandbox'] });
  let part = 'lists';
  const open = async (options) => {
    const page = await (await browser.newContext(options)).newPage();
    page.setDefaultTimeout(5000);
    page.on('pageerror', (e) => ok('no page error', false, e.message));
    page.on('response', (r) => { if (r.status() >= 500) ok('no server error', false, r.url()); });
    return page;
  };
  const step = async (name, run) => { if (PART && PART !== part) return; try { await run(); } catch (e) { ok(name + ' (threw)', false, e.message.split('\n').slice(0, 8).join(' | ')); } };
  const shot = async (page, name) => { if (SHOTS) { await page.waitForTimeout(400); await page.screenshot({ path: `${SHOTS}/${name}.png` }); } };
  // Until the page has asked for everything it wants. Not the pictures: there are a hundred.
  const settle = async (page) => { await page.waitForLoadState('domcontentloaded'); await page.waitForTimeout(80); await page.waitForFunction(() => window.htmx && !document.querySelector('.htmx-request')); };
  const count = (page) => page.locator('.list-head__count').innerText();
  const sideways = (page) => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  const path = (page) => page.url().replace(U, '');
  const agree = async (page) => { await page.waitForSelector('#confirm-dialog[open]'); await page.locator('#confirm-dialog .confirm-dialog__actions button').last().click(); };

  const d = await open({ viewport: { width: 1280, height: 860 } });
  await step('overview', async () => {
    await d.goto(U + '/library'); await settle(d);
    ok('the navigation says where you are', await d.locator('.library-nav [aria-current]').innerText() === 'Overview');
    ok('the numbers are links', await d.locator('.stats--links a').count() === 4);
    ok('something recent', await d.locator('.album-tile').count() > 3);
    ok('Health has a number', Number(await d.locator('#nav-attention-badge').innerText()) > 0);
    await shot(d, 'overview-desktop');
  });
  await step('tracks', async () => {
    await d.click('.library-nav >> text=Tracks'); await settle(d);
    ok('counted', /^Showing 75 of \d+ tracks$/.test(await count(d)), await count(d));
    await d.locator('[data-more] button').focus(); await d.keyboard.press('Enter');
    await d.waitForFunction(() => !document.querySelector('.list-head__count').innerText.startsWith('Showing 75'));
    ok('more is added below and counted', await d.locator('.browse-row').count() > 75, await count(d));
    ok('the focus goes to the first new one', await d.evaluate(() => [...document.querySelectorAll('.browse-row')].indexOf(document.activeElement.closest('.browse-row'))) === 75);
    await d.fill('#library-q', 'neil gold'); await d.waitForURL('**/library/browse?q=neil+gold'); await settle(d);
    ok('one found', await count(d) === '1 track', await count(d));
    await d.selectOption('[name=genre]', 'Folk'); await d.waitForURL('**genre=Folk'); await settle(d);
    ok('both are shown as filters', (await d.locator('.chip--remove').allInnerTexts()).join('|') === '“neil gold”|Genre: Folk', await d.locator('.chip--remove').allInnerTexts());
    await shot(d, 'tracks-filtered');
    await d.click('.library-nav >> text=Albums'); await settle(d);
    await d.click('.library-nav >> text=Tracks'); await settle(d);
    ok('the tab remembers them', path(d) === '/library/browse?q=neil+gold&genre=Folk' && await d.inputValue('#library-q') === 'neil gold', path(d));
    await d.click('text=Clear all'); await settle(d);
    ok('Clear all clears all', path(d) === '/library/browse' && !(await d.locator('.chip--remove').count()), path(d));
    await d.fill('#library-q', 'zzzz'); await d.waitForSelector('.empty-state');
    ok('nothing found says so', (await d.innerText('.empty-state')).includes('No tracks match'));
    await d.goto(U + '/library/browse'); await shot(d, 'tracks-desktop');
  });
  await step('playing', async () => {
    await d.goto(U + '/library/browse?q=stop'); await settle(d);
    await d.click('[aria-label="Play Don\'t Stop"]'); await d.waitForSelector('#player-bar:not(.hidden)');
    ok('a title with an apostrophe plays', await d.innerText('#player-title') === "Don't Stop");
    ok('the player has names for its buttons', await d.evaluate(() => [...document.querySelectorAll('#player-bar :is(button, input)')].every((el) => el.getAttribute('aria-label'))));
  });
  await step('editing a track', async () => {
    await d.goto(U + '/library/browse?q=dreams'); await settle(d);
    await d.locator('[aria-label="Edit Dreams"]').focus(); await d.keyboard.press('Enter');
    await d.waitForSelector('#library-results button:has-text("Cancel")'); await shot(d, 'track-edit');
    await d.locator('#library-results button:has-text("Cancel")').first().click(); await d.waitForSelector('.browse-row');
    ok('Cancel puts the row back', await d.locator('.browse-row').count() === 1);
  });
  await step('selecting', async () => {
    await d.goto(U + '/library/browse?q=sigur'); await settle(d);
    await d.click('[data-select-start]');
    await d.locator('.browse-title').first().click();
    ok('a click on a row ticks it', await d.innerText('[data-select-bar] [data-select-count]') === '1 selected' && !(await d.locator('#library-results form').count()));
    await d.click('[data-select-all]'); await shot(d, 'tracks-selecting');
    await d.click('[data-select-edit]'); await d.fill('#bulk-sheet [name=genre]', 'Post-rock'); await d.click('#bulk-sheet button[type=submit]');
    await d.waitForSelector('.browse-row:has-text("Post-rock")');
    ok('both changed, and selecting is over', await d.locator('.browse-row:has-text("Post-rock")').count() === 2 && await d.locator('[data-select-bar]').isHidden() && !(await d.locator('dialog[open]').count()));
    await d.click('[data-select-start]'); await d.keyboard.press('Escape');
    ok('Escape stops selecting', await d.locator('[data-select-bar]').isHidden());
  });
  part = 'pages';
  await step('albums', async () => {
    await d.goto(U + '/library/albums'); await settle(d); await shot(d, 'albums-desktop');
    ok('a grid', await d.locator('.releases[data-layout=grid]').count() === 1);
    await d.locator('[name=view][value=list]').check({ force: true }); await d.waitForSelector('.releases[data-layout=list]');
    await d.reload(); await settle(d);
    ok('the layout is kept', await d.locator('.releases[data-layout=list]').count() === 1); await shot(d, 'albums-list');
    await d.locator('[name=view][value=grid]').check({ force: true }); await d.waitForSelector('.releases[data-layout=grid]');
    await d.fill('#library-q', 'rumours'); await d.waitForURL('**q=rumours'); await settle(d);
    await d.locator('.release a').first().focus(); await d.keyboard.press('Enter'); await d.waitForURL('**/library/albums/al4');
    ok('an album is a page', (await d.innerText('.album-head__title')) === 'Rumours' && await d.locator('.track-row').count() === 4);
    await shot(d, 'album-desktop');
    await d.locator('#app-bar > a').first().click(); await d.waitForURL('**/library/albums?q=rumours');
    ok('and back to the search', await d.inputValue('#library-q') === 'rumours');
  });
  await step('editing an album', async () => {
    await d.goto(U + '/library/albums/al4'); await settle(d);
    await d.click('summary:has-text("Edit album")'); await d.fill('.album [name=year]', '1978'); await shot(d, 'album-edit');
    await d.locator('.album .edit-form button[type=submit]').first().click();
    await d.waitForFunction(() => document.querySelector('.album-head').innerText.includes('1978'));
    ok('a new year is saved and shown', true);
    await d.locator('[aria-label="Edit Dreams"]').click(); await d.waitForSelector('.album form:has(input[name=title]) >> text=Cancel');
    await d.locator('.album button:has-text("Cancel")').first().click(); await d.waitForFunction(() => document.querySelectorAll('.track-row').length === 4);
    ok('a track is edited in its album and back', true);
    await d.click('[aria-label="Change cover"]'); await shot(d, 'album-cover');
    ok('the cover has its own sheet', await d.locator('dialog[open]').count() === 1);
    await d.keyboard.press('Escape');
    await d.click('summary:has-text("Merge another")'); await d.fill('[aria-label="Find an album to merge into this one"]', 'homogenic'); await d.waitForSelector('text=Merge into this');
    ok('albums to merge are found', await d.locator('.fix-row').count() === 1);
  });
  await step('artist', async () => {
    await d.goto(U + '/library/artists'); await settle(d); await shot(d, 'artists-desktop');
    await d.goto(U + '/library/artists/a0'); await settle(d); await shot(d, 'artist-desktop');
    ok('its album links to the album', await d.locator('.owned-album__open').first().getAttribute('href') === '/library/albums/al0');
    await d.click('text=Edit artist'); await shot(d, 'artist-edit'); ok('editing is a sheet', await d.locator('#artist-sheet[open]').count() === 1);
  });
  await step('genres', async () => {
    await d.goto(U + '/library/genres'); await settle(d); await shot(d, 'genres-desktop');
    await d.fill('#genre-search', 'qq'); ok('no match is said', await d.locator('#genre-no-match').isVisible());
    await d.fill('#genre-search', 'jaz'); ok('one is left', await d.locator('.genre-chip:visible').count() === 1);
    await d.locator('.genre-chip:visible').click(); await d.waitForURL('**genre=Jazz'); ok('a genre opens its tracks', (await d.innerText('.chip--remove')) === 'Genre: Jazz');
  });
  part = 'health';
  await step('health', async () => {
    await d.goto(U + '/library/health'); await settle(d); await shot(d, 'health-desktop');
    ok('says what to do first', (await d.innerText('#health-summary')).includes('Start with missing files (2)'), await d.innerText('#health-summary'));
    await d.click('#health-summary .btn'); await d.waitForSelector('#check-missing-files .fix-row');
    const before = Number(await d.innerText('#nav-attention-badge'));
    await shot(d, 'health-missing');
    await d.locator('#check-missing-files >> text=Remove from list').first().click(); await agree(d);
    await d.waitForFunction((n) => Number(document.getElementById('nav-attention-badge').innerText) === n - 1, before);
    ok('one removed, every number follows', (await d.innerText('#state-missing-files')) === '1 track' && (await d.innerText('#health-summary')).includes('missing files (1)'));
    ok('the focus is on the next one', await d.evaluate(() => Boolean(document.activeElement.closest('#check-missing-files .fix-row'))));
    await d.locator('#check-missing-files >> text=Remove from list').first().click(); await agree(d);
    await d.waitForFunction(() => document.getElementById('state-missing-files').innerText.includes('All clear'));
    ok('then something else comes first', !(await d.innerText('#health-summary')).includes('missing files'), await d.innerText('#health-summary'));
    ok('and the focus stays on the check', await d.evaluate(() => Boolean(document.activeElement.closest('#check-missing-files summary'))), await d.evaluate(() => document.activeElement.outerHTML.slice(0, 80)));
  });
  await step('duplicates and splits', async () => {
    await d.click('#check-splits summary'); await d.waitForSelector('#check-splits .fix-group'); await shot(d, 'health-splits');
    await d.click('#check-splits >> role=button[name="Merge"]'); await agree(d);
    await d.waitForFunction(() => document.getElementById('state-splits').innerText.includes('All clear'));
    ok('merged, and the page is still Health', path(d) === '/library/health' && (await d.innerText('#check-splits .check__body')).includes('Every album is in one place'));
    await d.click('#check-dupes summary'); await d.waitForSelector('#check-dupes .fix-group'); await shot(d, 'health-dupes');
    await d.locator('#check-dupes .fix-row--sub >> text=Move to Trash').first().click(); await agree(d);
    await d.waitForSelector('#check-dupes >> text=Nothing is stored twice');
    ok('there is no button for the last copy', !(await d.locator('#check-dupes >> text=Move to Trash').count()));
  });
  await step('fine as it is', async () => {
    await d.click('#check-low-bitrate summary'); await d.click("#check-low-bitrate >> text=It's fine");
    await d.waitForFunction(() => document.getElementById('state-low-bitrate').innerText.includes('All clear'));
    ok('marked as fine is not counted', true);
  });
  await step('maintenance', async () => {
    const row = d.locator('#task-replaygain');
    await row.locator('button').click();
    await d.waitForSelector('#task-replaygain [role=progressbar]', { timeout: 8000 }); await shot(d, 'health-running');
    ok('shows how far it is', /Running: \d+ of 40/.test(await row.innerText()), await row.innerText());
    await d.waitForFunction(() => document.getElementById('task-replaygain').innerText.includes('12 found'), null, { timeout: 12000 });
    ok('and how it went', (await row.innerText()).includes('Last run just now: 12 found, 28 not available') && await row.locator('button').isVisible());
    await d.click('#check-trash summary'); await d.waitForSelector('#check-trash .fix-row'); await shot(d, 'health-trash');
    await d.goto(U + '/library/health#check-no-mbid'); await d.waitForSelector('#check-no-mbid[open] .fix-row');
    ok('the address opens a check', true); await shot(d, 'health-no-mbid');
  });

  part = 'phone';
  for (const scheme of ['light', 'dark']) {
    const m = await open({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, colorScheme: scheme });
    await step('phone ' + scheme, async () => {
      for (const [name, url] of Object.entries({ overview: '/library', tracks: '/library/browse?genre=Folk&q=neil', albums: '/library/albums', artists: '/library/artists', genres: '/library/genres', health: '/library/health', album: '/library/albums/al2', artist: '/library/artists/a2' })) {
        await m.goto(U + url); await settle(m); await shot(m, `phone-${scheme}-${name}`);
        ok(`${name} fits (${scheme})`, await sideways(m) <= 0, await sideways(m));
      }
      ok('the active tab is in view', await m.evaluate(async () => { location.href = '/library/health'; return true; }));
      await m.waitForSelector('.library-nav [aria-current] #nav-attention-badge'); await settle(m);
      const tab = await m.locator('.library-nav [aria-current]').boundingBox();
      ok('Health can be read in the navigation', tab.x >= 0 && tab.x + tab.width <= 391, tab);
      const small = await m.evaluate(() => [...document.querySelectorAll('#content :is(button, a.btn, select, summary), main :is(button, a.btn, select, summary)')]
        .filter((el) => el.getClientRects().length && el.getBoundingClientRect().height < 40 && !el.matches('.link-btn')).map((el) => el.outerHTML.slice(0, 90)));
      ok('everything can be hit with a thumb', !small.length, small);
      await m.click('#check-artist-credits summary'); await m.waitForSelector('#check-artist-credits .fix-row'); await shot(m, `phone-${scheme}-health-open`);
      ok('an open check fits', await sideways(m) <= 0, await sideways(m));
    });
  }
  await browser.close();
  console.log(bad ? `\n${bad} failed` : '\nall passed');
  process.exit(bad ? 1 : 0);
})();
