// Drives the Library and its Health page in a browser against the isolated preview server.
//
//   scripts/browser-tests.sh library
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
    ok('Health has a number, in the bar and not among the tabs', Number(await d.locator('.library-health #nav-attention-badge').innerText()) > 0 && await d.locator('.library-nav a').count() === 5);
    ok('and says how it is on the overview', (await d.innerText('.library-upkeep')).includes('4 critical issues'), await d.innerText('.library-upkeep'));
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
    await d.waitForSelector('#track-sheet[open] #track-editor');
    await d.keyboard.press('Escape');
    ok('Escape goes back to the pencil', await d.evaluate(() => document.activeElement.getAttribute('aria-label')) === 'Edit Dreams' && !(await d.locator('dialog[open]').count()));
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
    await d.locator('[aria-label="Edit Dreams"]').click(); await d.waitForSelector('#track-editor');
    await d.fill('#track-editor [name=title]', 'Dreams (Remastered)'); await d.keyboard.press('Enter');
    await d.waitForSelector('.track-row:has-text("Dreams (Remastered)")');
    ok('a track is edited in its album, which follows', await d.locator('.track-row').count() === 4 && !(await d.locator('dialog[open]').count()));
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
  const found = () => d.locator('[data-check-head]').innerText();
  await step('health', async () => {
    await d.goto(U + '/library/health'); await settle(d); await shot(d, 'health-desktop');
    const said = await d.innerText('#health-summary');
    ok('says how much is critical', /^Library needs attention\s+4 critical issues$/.test(said), said);
    ok('what is better comes after, the most first', await d.evaluate(() => { const n = [...document.querySelectorAll('.health-lists section:last-child .pref__value')].map((el) => parseInt(el.innerText)); return n.length > 2 && n.every((c, i) => !i || c <= n[i - 1]); }));
    ok('no explanations on the overview', !(await d.innerText('main')).includes('Players show'));
    await d.click('#check-missing-files'); await d.waitForURL('**/library/health/missing-files'); await d.waitForSelector('.fix-row'); await settle(d);
    await shot(d, 'health-missing');
    ok('a check is a page that explains itself', (await d.innerText('.page-intro')).includes('files are gone') && /2 tracks/.test(await found()), await found());
    await d.locator('.fix-row button:has-text("Remove")').first().click(); await agree(d);
    await d.waitForFunction(() => document.querySelector('[data-check-head]').innerText.includes('1 track'));
    ok('the focus is on the next one', await d.evaluate(() => Boolean(document.activeElement.closest('.fix-row'))));
    await d.locator('.fix-row button:has-text("Remove")').first().click(); await agree(d);
    await d.waitForSelector('text=Every track has its file'); await d.waitForSelector('[data-check-head] .text-ok');
    ok('and then on the heading', await d.evaluate(() => document.activeElement.matches('[data-check-head]')), await d.evaluate(() => document.activeElement.outerHTML.slice(0, 80)));
    await d.locator('#app-bar > a').first().click(); await d.waitForURL('**/library/health'); await settle(d);
    ok('every number followed', (await d.innerText('#health-summary')).includes('3 critical issues'), await d.innerText('#health-summary'));
    ok('what passed is folded away', (await d.innerText('#passed-checks summary')).trim() === 'Passed checks (1)' && !(await d.locator('#check-missing-files').isVisible()));
  });
  await step('duplicates and splits', async () => {
    await d.goto(U + '/library/health/splits'); await d.waitForSelector('.fix-group'); await shot(d, 'health-splits');
    await d.click('role=button[name="Merge"]'); await agree(d);
    await d.waitForSelector('text=Every album is in one place');
    ok('merged, and the page is still the check', path(d) === '/library/health/splits');
    await d.goto(U + '/library/health/dupes'); await d.waitForSelector('.fix-group'); await shot(d, 'health-dupes');
    await d.locator('.fix-row--sub >> text=Remove').first().click(); await agree(d);
    await d.waitForSelector('text=Nothing is stored twice');
    ok('there is no button for the last copy', !(await d.locator('.fix-row button').count()));
  });
  await step('fine as it is', async () => {
    await d.goto(U + '/library/health/low-bitrate'); await d.click("text=It's fine");
    await d.waitForSelector('[data-check-head] .text-ok');
    ok('marked as fine is not counted', true);
  });
  await step('maintenance', async () => {
    await d.goto(U + '/library'); await d.click('[aria-label=More]'); await d.click('.menu__items >> text=Maintenance'); await d.waitForURL('**/library/maintenance'); await shot(d, 'maintenance');
    ok('says what is in Trash', /Trash\s+\d+ files? · \d+ MB/.test(await d.innerText('main')), await d.innerText('main'));
    await d.waitForSelector('#loudness-coverage:has-text("tracks measured")', { timeout: 15000 });
    ok('says how much is measured', /^\d+ of \d+ tracks measured/.test(await d.innerText('#loudness-coverage')), await d.innerText('#loudness-coverage'));
    ok('nothing to search here', !(await d.locator('#jump-btn').count()));
    await d.click('#task-rescan button'); await d.waitForSelector('#task-rescan time');
    ok('a scan says when, in this clock', /^Last scan: Today, \d\d:\d\d/.test((await d.innerText('#task-rescan .pref__sub'))), await d.innerText('#task-rescan .pref__sub'));
    ok('nothing says "Not run yet"', !(await d.innerText('main')).includes('Not run'));
    await d.click('a:has-text("Loudness")'); await d.waitForURL('**/loudness'); await shot(d, 'loudness');
    const row = d.locator('#task-replaygain');
    await row.locator('button').click();
    await d.waitForSelector('#task-replaygain [role=progressbar]', { timeout: 8000 }); await shot(d, 'loudness-running');
    ok('shows how far it is', /\d+ of 40/.test(await row.innerText()), await row.innerText());
    await d.waitForFunction(() => document.getElementById('task-replaygain').innerText.includes('12 found'), null, { timeout: 12000 });
    ok('and how it went', (await row.innerText()).includes('Just now · 12 found, 28 not available') && await row.locator('button').isVisible(), await row.innerText());
    await d.goBack(); await d.waitForURL('**/library/maintenance');
    await d.click('a:has-text("Trash")'); await d.waitForSelector('.fix-row'); await shot(d, 'trash');
    const files = await d.locator('.fix-row').count();
    await d.locator('.fix-row button:has-text("Delete permanently")').last().click(); await d.waitForSelector('#confirm-dialog[open]'); await d.fill('#confirm-dialog-require', 'DELETE'); await agree(d);
    await d.waitForFunction((n) => document.querySelectorAll('.fix-row').length === n - 1, files);
    ok('one deleted, the size follows', (await d.innerText('.page-intro')).startsWith(files === 1 ? 'Trash is empty' : String(files - 1)), await d.innerText('.page-intro'));
  });

  part = 'phone';
  for (const scheme of ['light', 'dark']) {
    const m = await open({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true, colorScheme: scheme });
    await step('phone ' + scheme, async () => {
      for (const [name, url] of Object.entries({ overview: '/library', tracks: '/library/browse?genre=Folk&q=neil', albums: '/library/albums', artists: '/library/artists', genres: '/library/genres', health: '/library/health', check: '/library/health/artist-credits', maintenance: '/library/maintenance', loudness: '/library/maintenance/loudness', trash: '/library/trash', album: '/library/albums/al2', artist: '/library/artists/a2' })) {
        await m.goto(U + url); await settle(m); await shot(m, `phone-${scheme}-${name}`);
        ok(`${name} fits (${scheme})`, await sideways(m) <= 0, await sideways(m));
      }
      await m.goto(U + '/library/genres'); await settle(m);
      const tab = await m.locator('.library-nav [aria-current]').boundingBox();
      ok('every tab fits', tab.x >= 0 && tab.x + tab.width <= 391 && await m.locator('#tab-bar').isVisible(), tab);
      await m.click('.library-health'); await m.waitForURL('**/library/health'); await settle(m);
      ok('a page you go back from has no tab bar', !(await m.locator('#tab-bar').isVisible()));
      const small = await m.evaluate(() => [...document.querySelectorAll('#content :is(button, a.btn, select, summary), main :is(button, a.btn, select, summary)')]
        .filter((el) => el.getClientRects().length && el.getBoundingClientRect().height < 40 && !el.matches('.link-btn')).map((el) => el.outerHTML.slice(0, 90)));
      ok('everything can be hit with a thumb', !small.length, small);
      await m.click('#check-artist-credits'); await m.waitForSelector('.fix-row'); await shot(m, `phone-${scheme}-check-open`);
      ok('a check with its list fits', await sideways(m) <= 0, await sideways(m));
    });
  }
  await browser.close();
  console.log(bad ? `\n${bad} failed` : '\nall passed');
  process.exit(bad ? 1 : 0);
})();
