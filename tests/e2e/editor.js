// Drives the track editor, the player and a playlist import in a browser.
//
//   scripts/browser-tests.sh editor
//
// It saves things, so it needs a fresh server. PART=editor or rest runs only that. SHOTS=/some/folder also saves screenshots.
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
  const open = async (options) => {
    const page = await (await browser.newContext(options)).newPage();
    page.setDefaultTimeout(5000);
    page.on('pageerror', (e) => ok('no page error', false, e.message));
    page.on('response', (r) => { if (r.status() >= 500) ok('no server error', false, r.url()); });
    page.on('request', (r) => { if (!r.url().startsWith(U) && !r.url().startsWith('data:')) ok('nothing from elsewhere', false, r.url()); });
    return page;
  };
  let part = 'editor';
  const step = async (name, run) => { if (process.env.PART && process.env.PART !== part) return; try { await run(); } catch (e) { ok(name + ' (threw)', false, e.message.split('\n').slice(0, 8).join(' | ')); } };
  const shot = async (page, name) => { if (SHOTS) { await page.waitForTimeout(400); await page.screenshot({ path: `${SHOTS}/${name}.png` }); } };
  const settle = async (page) => { await page.waitForLoadState('domcontentloaded'); await page.waitForTimeout(80); await page.waitForFunction(() => window.htmx && !document.querySelector('.htmx-request')); };
  const sideways = (page) => page.evaluate(() => Math.max(document.documentElement.scrollWidth - document.documentElement.clientWidth, ...[...document.querySelectorAll('dialog[open]')].map((el) => el.scrollWidth - el.clientWidth)));
  const edit = async (page, q, title) => {
    await page.goto(`${U}/library/browse?q=${q}`); await settle(page);
    await page.click(`[aria-label="Edit ${title}"]`); await page.waitForSelector('#track-editor');
  };
  const unfold = (page, text) => page.locator(`#track-sheet summary:has-text("${text}")`).first().click();
  const closed = (page) => page.waitForFunction(() => !document.querySelector('dialog[open]'));

  const d = await open({ viewport: { width: 1280, height: 860 } });
  await step('fonts', async () => {
    await d.goto(U + '/library'); await settle(d);
    ok('the page has its own fonts', await d.evaluate(async () => { await document.fonts.ready; return document.fonts.check('16px "DM Sans"') && [...document.fonts].some((f) => f.family.includes('DM Sans') && f.status === 'loaded'); }));
  });
  await step('unsaved', async () => {
    await edit(d, 'jóga', 'Jóga'); await shot(d, 'editor-desktop');
    await d.fill('#track-editor [name=genre]', 'Trip hop'); await d.keyboard.press('Escape');
    await d.waitForSelector('#confirm-dialog[open]');
    await d.click('#confirm-dialog button[value=cancel]');
    ok('Escape asks before it throws an edit away', await d.inputValue('#track-editor [name=genre]') === 'Trip hop' && await d.locator('#track-sheet[open]').count() === 1);
    await d.click('#track-sheet [data-sheet-close]'); await d.click('#confirm-dialog-accept'); await closed(d);
    ok('and leaves when told to', await d.evaluate(() => document.activeElement.getAttribute('aria-label')) === 'Edit Jóga', await d.evaluate(() => document.activeElement.outerHTML.slice(0, 80)));
    await edit(d, 'jóga', 'Jóga');
    const stayed = await d.evaluate(() => { audioreapBack(); return Boolean(document.querySelector('dialog[open]')); });
    ok('Android’s Back closes one without edits', !stayed);
  });
  await step('saving', async () => {
    await edit(d, 'jóga', 'Jóga');
    await d.fill('#track-editor [name=album]', 'Another album'); await d.click('text=See what would change'); await d.waitForSelector('#editor-preview .change-list');
    ok('the preview says what happens to the album', (await d.innerText('#editor-preview')).includes('Only this track changes album. 3 other tracks stay on Homogenic'), await d.innerText('#editor-preview'));
    await shot(d, 'editor-preview');
    await d.fill('#track-editor [name=album]', ''); await d.click('text=See what would change'); await d.waitForSelector('#editor-preview:has-text("Nothing would change")');
    ok('an empty field changes nothing', true);
    await d.fill('#track-editor [name=album]', 'Homogenic'); await d.fill('#track-editor [name=title]', 'Jóga (Edited)');
    await d.click('[data-editor-save]'); await closed(d); await d.waitForSelector('.browse-row:has-text("Jóga (Edited)")');
    ok('the row follows', await d.locator('.browse-row').count() === 1);
    await d.waitForFunction(() => document.activeElement.matches('.browse-row .icon-btn'));
    ok('and the focus is on its pencil', true);
  });
  await step('a save that fails', async () => {
    await edit(d, 'sinnerman', 'Sinnerman');
    await d.route('**/save-tags', (r) => r.fulfill({ status: 200, headers: { 'HX-Retarget': '#editor-error', 'HX-Reswap': 'innerHTML', 'X-Feedback-Level': 'error' }, body: '<p class="notice notice--danger">Nothing was saved</p>' }));
    await d.fill('#track-editor [name=title]', 'Kept'); await d.keyboard.press('Enter'); await d.waitForSelector('#editor-error .notice');
    ok('it says so beside the edit', await d.inputValue('#track-editor [name=title]') === 'Kept' && await d.locator('#track-sheet[open]').count() === 1);
    await d.unroute('**/save-tags');
  });
  await step('MusicBrainz', async () => {
    await edit(d, 'dreams', 'Dreams'); await unfold(d, 'MusicBrainz');
    await d.click('#editor-match button:has-text("Search")'); await d.waitForSelector('.match-row'); await shot(d, 'editor-match');
    await d.locator('.match-row button').nth(2).click();
    ok('a title with an apostrophe is filled in', await d.inputValue('#track-editor [name=title]') === "Don't Dream It's Over");
    ok('what it doesn’t know stays', await d.inputValue('#track-editor [name=album]') === 'Rumours');
  });
  await step('cover', async () => {
    await edit(d, 'dreams', 'Dreams'); await d.click('#editor-cover');
    ok('the cover opens its part', await d.locator('#editor-art[open]').count() === 1);
    await d.setInputFiles('#editor-art input[type=file]', { name: 'c.png', mimeType: 'image/png', buffer: await d.screenshot() });
    await d.waitForSelector('#editor-art-status:has-text("Cover saved")');
    ok('an own picture is shown at once', (await d.getAttribute('#editor-cover img', 'src')).includes('?t=')); await shot(d, 'editor-cover');
  });
  await step('another source', async () => {
    await edit(d, 'strange', 'Strange Fruit');
    await d.click('text=Bitrate is fine'); await d.waitForSelector('text=Check the bitrate again');
    ok('its bitrate is fine, and the editor stays', await d.locator('#track-editor').count() === 1);
    ok('messages are in front of the sheet', await d.evaluate(() => { const at = document.querySelector('.status-toast--success').getBoundingClientRect(); return Boolean(document.elementFromPoint(at.x + 60, at.y + 10).closest('.status-toast')); }));
    await unfold(d, 'Replace the audio'); await d.click('#editor-replace button:has-text("Search")'); await d.waitForSelector('.source-option'); await shot(d, 'editor-replace');
    await d.locator('.source-option button:has-text("Use this")').first().click(); await d.waitForSelector('#editor-replace [role=status] a');
    ok('queued, with the way to Jobs', (await d.innerText('#editor-replace [role=status]')).includes('Follow it in Jobs'));
  });
  await step('lyrics', async () => {
    await edit(d, 'dreams', 'Dreams'); await unfold(d, 'Lyrics'); await d.waitForSelector('#lyrics-form');
    ok('the fold says what there is', await d.innerText('#editor-lyrics-state') === 'Synced');
    await d.click('text=Adjust the timing');
    ok('Apply waits for a change', await d.locator('#lyrics-form [value=offset]').isDisabled());
    await d.click('.lyrics-sync .play-btn'); await d.waitForFunction(() => document.querySelector('[data-line=now]').innerText.includes('Now here'), null, { timeout: 8000 });
    ok('the lines follow the player', (await d.innerText('[data-line=after]')).includes('your freedom') && !(await d.locator('#player-bar').isVisible()));
    await d.click('[data-nudge="0.5"]'); await d.click('[data-nudge="0.1"]'); await shot(d, 'editor-lyrics');
    ok('nudges add up', await d.innerText('[data-nudge-total]') === '+0.6 s');
    await d.click('#lyrics-form [value=offset]'); await d.waitForSelector('#lyrics-form:has-text("0.60s later")');
    ok('applied', (await d.inputValue('#lyrics-form textarea')).startsWith('[00:01.60]') && await d.locator('.lyrics-sync[open]').count() === 1, await d.inputValue('#lyrics-form textarea'));
    await d.click('#track-sheet [data-sheet-close]'); await closed(d); await d.waitForSelector('#player-bar:not(.hidden)');
    ok('the bar takes over when the sheet is closed', await d.innerText('#player-title') === 'Dreams');
  });
  await step('Trash', async () => {
    await edit(d, 'unravel', 'Unravel'); await d.click('[data-editor-delete]'); await d.click('#confirm-dialog-accept'); await closed(d);
    await d.waitForFunction(() => !document.querySelector('.browse-row'));
    ok('to Trash, and the row is gone', true);
  });
  await step('from an artist', async () => {
    await d.goto(U + '/library/artists/a2'); await settle(d);
    await d.locator('[aria-label="Edit Hunter"]').click(); await d.waitForSelector('#track-editor');
    await d.fill('#track-editor [name=title]', 'Hunter II'); await d.keyboard.press('Enter'); await closed(d);
    await d.waitForSelector('.track-row:has-text("Hunter II")');
    ok('the row stays what it is on that page', !(await d.locator('.browse-row').count()));
  });
  part = 'rest';
  await step('player', async () => {
    await d.goto(U + '/library/browse?q=rumours'); await settle(d);
    await d.click('[aria-label="Play Dreams"]'); await d.waitForFunction(() => /^0:0\d \/ 0:20 · Fleetwood Mac$/.test(document.getElementById('player-sub').innerText));
    ok('time, length and artist', true); await shot(d, 'player-desktop');
    await d.click('#player-mute');
    await d.waitForSelector('#player-mute[aria-pressed=true]');
    ok('muted', await d.evaluate(() => document.getElementById('audio-el').muted)); await d.click('#player-mute');
    await d.focus('#player-progress'); await d.keyboard.press('End');
    await d.waitForFunction(() => document.getElementById('player-title').innerText !== 'Dreams');
    ok('at the end it goes on to the next', true);
    await d.click('#player-close');
    ok('closed is closed', !(await d.locator('#player-bar').isVisible()) && await d.evaluate(() => !document.getElementById('audio-el').getAttribute('src')) && !(await d.locator('.play-btn.playing').count()));
    await d.goto(U + '/library/browse?q=bachelorette'); await settle(d);
    await d.click('[aria-label="Play Bachelorette"]'); await d.waitForSelector('#player-bar[data-state=error]');
    ok('what can’t be played says so', (await d.innerText('#player-sub')).includes('Can’t play this')); await shot(d, 'player-error');
    await d.goto(U + '/acquire?q=daft'); await d.waitForSelector('#cloud-results .list-row');
    await d.locator('#cloud-results .play-btn').first().click();
    ok('a slow start says it is loading', await d.innerText('#player-sub') === 'Loading…' && await d.locator('.play-btn.loading').count() === 1); await shot(d, 'player-loading');
    await d.waitForFunction(() => document.getElementById('player-sub').innerText.includes('Daft Punk'));
  });
  await step('playlist', async () => {
    await d.goto(U + '/playlists'); await d.fill('#playlist-url', 'https://www.youtube.com/playlist?list=demo'); await d.keyboard.press('Enter'); await d.waitForSelector('[data-playlist]');
    await d.locator('.playlist__tracks label').first().click();
    ok('counted', await d.innerText('[data-playlist-count]') === '11 selected', await d.innerText('[data-playlist-count]')); await shot(d, 'playlist-desktop');
    await d.click('[data-playlist-all]'); await d.click('[data-playlist-all]');
    ok('none is nothing to import', await d.innerText('[data-playlist-count]') === '0 selected' && await d.locator('[data-playlist] button[type=submit]').isDisabled());
  });
  await step('failed download', async () => {
    await d.goto(U + '/jobs?view=failed'); await settle(d);
    await d.locator('#job-demo-failed button:has-text("Different source")').click(); await d.waitForSelector('.source-card .source-option'); await shot(d, 'failed-source');
    await d.click('.source-card button:has-text("Cancel")'); await d.waitForSelector('#job-demo-failed.job-row');
    ok('another source, or back', true);
  });
  for (const scheme of ['light', 'dark']) {
    const m = await open({ viewport: { width: 360, height: 780 }, hasTouch: true, isMobile: true, colorScheme: scheme });
    await step('phone ' + scheme, async () => {
      await edit(m, 'dreams', 'Dreams'); await shot(m, `phone-${scheme}-editor`);
      ok(`the editor fits (${scheme})`, await sideways(m) <= 0, await sideways(m));
      await unfold(m, 'Lyrics'); await m.waitForSelector('#lyrics-form'); await m.click('text=Adjust the timing'); await m.locator('.lyrics-nudge').scrollIntoViewIfNeeded(); await shot(m, `phone-${scheme}-lyrics`);
      await unfold(m, 'Replace the audio'); await m.click('#editor-replace button:has-text("Search")'); await m.waitForSelector('.source-option'); await m.locator('.source-option').first().scrollIntoViewIfNeeded(); await shot(m, `phone-${scheme}-replace`);
      ok(`opened up it still fits (${scheme})`, await sideways(m) <= 0, await sideways(m));
      const small = await m.evaluate(() => [...document.querySelectorAll('#track-sheet :is(button, a.btn, select, summary)')]
        .filter((el) => el.getClientRects().length && el.getBoundingClientRect().height < 40).map((el) => el.outerHTML.slice(0, 90)));
      ok(`everything can be hit with a thumb (${scheme})`, !small.length, small);
      await m.goto(U + '/library/browse?q=rumours'); await settle(m); await m.click('[aria-label="Play Dreams"]'); await m.waitForSelector('#player-bar:not(.hidden)'); await m.waitForTimeout(900); await shot(m, `phone-${scheme}-player`);
      ok(`the player fits (${scheme})`, await sideways(m) <= 0 && await m.evaluate(() => document.getElementById('player-title').clientWidth) > 100);
      await m.goto(U + '/playlists'); await m.fill('#playlist-url', 'https://www.youtube.com/playlist?list=demo'); await m.keyboard.press('Enter'); await m.waitForSelector('[data-playlist]'); await shot(m, `phone-${scheme}-playlist`);
      ok(`the playlist fits (${scheme})`, await sideways(m) <= 0, await sideways(m));
    });
  }
  await browser.close();
  console.log(bad ? `\n${bad} failed` : '\nall passed');
  process.exit(bad ? 1 : 0);
})();
