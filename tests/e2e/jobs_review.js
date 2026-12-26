// Drives the Jobs page in a browser against the isolated preview server.
//
//   scripts/browser-tests.sh jobs_review
//
// Start the server fresh for every run: this approves and rejects its sample tracks.
const { chromium } = require('playwright-core');
const U = process.env.PREVIEW_URL || 'http://127.0.0.1:8018';
let bad = 0; const ok = (n, c, x) => { if (!c) bad++; console.log((c ? 'ok   ' : 'FAIL ') + n + (c || x === undefined ? '' : ' → ' + JSON.stringify(x))); };
(async () => {
  const b = await chromium.launch({ args: ['--no-sandbox'] });
  const mk = async (o) => { const c = await b.newContext(o); const p = await c.newPage(); p.setDefaultTimeout(5000);
    p.on('pageerror', e => ok('no page error', false, e.message)); p.posts = [];
    p.on('request', r => { if (r.method() !== 'GET') p.posts.push(r.method() + ' ' + new URL(r.url()).pathname + ' ' + (r.postData() || '')); }); return p; };
  const step = async (n, f) => { try { await f(); } catch (e) { ok(n + ' (threw)', false, e.message.split('\n').slice(0,12).join(' | ')); } };
  const shot = async (page, name) => { if (process.env.SHOTS) { await page.waitForTimeout(300); await page.screenshot({ path: `${process.env.SHOTS}/${name}.png` }); } };
  const W = 700;
  const m = await mk({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });
  const cur = () => m.locator('.review-detail').getAttribute('data-job-id');

  await step('open/back', async () => {
    await m.goto(U + '/jobs'); await m.waitForTimeout(400);
    ok('phone opens no review by itself', await m.locator('.review-detail').count() === 0);
    await m.locator('#open-demo-long-3').scrollIntoViewIfNeeded(); const y = await m.evaluate(() => scrollY); ok('the list is scrolled', y > 100, y);
    await m.click('#open-demo-long-3'); await m.waitForSelector('#review-demo-long-3');
    ok('address has the job', m.url().includes('job=demo-long-3'), m.url());
    const a = await m.locator('.review-actions').boundingBox();
    ok('buttons are on screen', a.y + a.height <= 845 && a.y > 700, a);
    await m.goBack(); await m.waitForTimeout(300);
    ok('Back returns to the list', !(await m.evaluate(() => document.body.classList.contains('review-open'))) && m.url().endsWith('/jobs'), m.url());
    ok('list kept its place', Math.abs(await m.evaluate(() => scrollY) - y) < 3);
    ok('no focus-shortcut: "a" and "r" do nothing', await (async () => { const n = m.posts.length; await m.keyboard.press('a'); await m.keyboard.press('r'); await m.waitForTimeout(200); return m.posts.length === n; })());
  });
  await step('sections', async () => {
    const parts = (await m.locator('#album-demo-long .job-part').allInnerTexts()).join('|');
    ok('what needs review is apart from what is ready', /^Needs review \(1\)\|Ready to approve \(\d+\)$/.test(parts), parts);
    ok('and says why on its row', /1 minute 46 seconds shorter than expected/.test(await m.innerText('#job-demo-long-8')), await m.innerText('#job-demo-long-8'));
    ok('no percentages in the list', !/\d%/.test(await m.innerText('#job-list')));
    ok('one line is one low row', (await m.locator('#job-demo-long-3').boundingBox()).height <= 52, await m.locator('#job-demo-long-3').boundingBox());
    ok('the number is on the tab only', !(await m.locator('#tab-review-badge').isVisible()));
  });
  await step('drafts', async () => {
    await m.click('#open-demo-long-3'); await m.click('[data-sheet-open^="edit-sheet"]');
    await m.fill('#rv-title-demo-long-3', 'Edited title'); await m.press('#rv-title-demo-long-3', 'Enter'); await m.waitForTimeout(200);
    ok('Enter closes the editor and saves nothing', !(await m.locator('dialog[open]').count()) && !m.posts.length, m.posts);
    ok('summary follows', await m.textContent('.review-title') === 'Edited title');
    await m.click('[data-review-step="1"]'); await m.waitForSelector('#review-demo-long-4');
    await m.click('[data-review-step="-1"]'); await m.waitForSelector('#review-demo-long-3');
    await m.waitForTimeout(200);
    ok('edit survives next and previous', await m.textContent('.review-title') === 'Edited title');
    await m.click('[data-review-close]'); await m.waitForTimeout(300);
    ok('row says edited', await m.locator('#job-demo-long-3 .job-row__edited').isVisible());
    await m.reload(); await m.waitForTimeout(300);
    ok('edit survives a reload', await m.locator('#job-demo-long-3 .job-row__edited').isVisible());
  });
  await step('listen', async () => {
    await m.click('#open-demo-long-1'); await m.waitForSelector('#review-demo-long-1');
    const at = () => m.evaluate(() => document.getElementById('audio-el').currentTime);
    const range = m.locator('.scrubber input');
    await range.evaluate((el) => { el.value = 500; el.dispatchEvent(new Event('change', { bubbles: true })); });
    await m.waitForFunction(() => document.getElementById('audio-el').duration > 0); await m.waitForTimeout(100);
    ok('moving the handle starts it there', await at() >= 0.45, await at());
    ok('one player, not two', !(await m.locator('#player-bar').isVisible()));
    await m.waitForFunction(() => document.getElementById('audio-el').paused);
    ok('it ends at the start, ready to play again', (await range.inputValue()) === '0' && !(await m.locator('#player-bar').isVisible()), await range.inputValue());
    await m.click('.scrubber .play-btn'); await m.click('[data-review-close]'); await m.waitForTimeout(200);
    ok('leaving the track stops it', await m.evaluate(() => document.getElementById('audio-el').paused) && !(await m.locator('#player-bar').isVisible()));
  });
  await step('swipe between tracks', async () => {
    await m.click('#open-demo-long-1'); await m.waitForSelector('#review-demo-long-1'); await m.waitForTimeout(200);
    const swipe = (dx, dy = 0, from = 200, target = '.review-title') => m.evaluate(([dx, dy, from, target]) => {
      const t = document.querySelector('.review-detail ' + target);
      const T = (f) => new Touch({ identifier: 1, target: t, clientX: from + dx * f, clientY: 300 + dy * f });
      const send = (n, f) => t.dispatchEvent(new TouchEvent(n, { bubbles: true, cancelable: true, touches: n === 'touchend' ? [] : [T(f)], changedTouches: [T(f)] }));
      send('touchstart', 0); send('touchmove', .5); send('touchmove', 1); send('touchend', 1);
    }, [dx, dy, from, target]).then(() => m.waitForTimeout(400));
    const n = m.posts.length;
    await swipe(-140); ok('left goes to the next', await cur() === 'demo-long-2', await cur());
    await swipe(140); ok('right goes back', await cur() === 'demo-long-1', await cur());
    await swipe(-40); ok('a short one stays', await cur() === 'demo-long-1' && !(await m.getAttribute('.review-detail', 'style')));
    await swipe(-120, 200); ok('scrolling is not swiping', await cur() === 'demo-long-1');
    await swipe(140, 0, 10); ok("the edge is Android's Back", await cur() === 'demo-long-1');
    await swipe(-140, 0, 200, '.scrubber input'); ok('the audio handle is its own', await cur() === 'demo-long-1');
    ok('swiping decides nothing', m.posts.length === n);
    await m.click('[data-review-close]'); await m.waitForTimeout(200);
  });
  await step('comparison', async () => {
    await m.click('#open-demo-long-8'); await m.waitForSelector('#review-demo-long-8');
    const table = (await m.textContent('.compare')).replace(/\s+/g, ' ');
    ok('names both recordings', /Requested ?Downloaded/.test(table) && /4:58 ?3:12 \(−1:46\)/.test(table) && /Looks like: live/.test(table), table);
    const status = (await m.textContent('.review-status')).replace(/\s+/g, ' ');
    ok('a wrong length is said once', /Duration mismatch Downloaded version is 1 minute 46 seconds shorter/.test(status) && !/shorter/.test(table) && !/3:12/.test(status), status);
    ok('the player has the same length', (await m.textContent('.scrubber__time')).replace(/\s+/g, ' ').trim() === '0:00 / 3:12', await m.textContent('.scrubber__time'));
    const tick = await m.locator('.review-check').boundingBox();
    ok('adding it to the album is one row, easy to hit', tick.height >= 48 && tick.height <= 64 && (await m.innerText('.review-check')).replace(/\s+/g, ' ') === 'Add to album Discovery', [tick, await m.innerText('.review-check')]);
    ok('overriding a warning says so', (await m.innerText('.review-actions [type=submit]')).trim() === 'Approve anyway');
    await shot(m, 'review-length');
    ok('a fingerprint match is one line', await (async () => { await m.click('[data-review-close]'); await m.click('#open-demo-long-2'); await m.waitForSelector('#review-demo-long-2'); return (await m.locator('.review-status').boundingBox()).height; })() < 30);
    await m.click('[data-review-close]'); await m.waitForTimeout(200);
  });
  await step('save', async () => {
    await m.click('#open-demo-long-3'); await m.waitForSelector('#review-demo-long-3'); await m.waitForTimeout(200);
    await m.click('.review-actions [type=submit]');
    ok('buttons wait for the save', await m.evaluate(() => getComputedStyle(document.querySelector('.review-actions')).pointerEvents) === 'none' || await cur() !== 'demo-long-3');
    await m.waitForSelector('#review-demo-long-4');
    ok('saving sent the edit', /title=Edited(%20|\+)title/.test(m.posts.at(-1)), m.posts.at(-1));
    await m.waitForTimeout(W);
    ok('saved row left the list', await m.locator('#job-demo-long-3').count() === 0);
    ok('still reviewing', (await cur()) === 'demo-long-4', await cur());
  });
  await step('reject', async () => {
    await m.click('.review-actions .btn-reject'); await m.waitForSelector('dialog.confirm-dialog[open]');
    await m.click('dialog.confirm-dialog button:has-text("Reject")'); await m.waitForSelector('#review-demo-long-5');
    const undo = m.locator('.status-toast button:has-text("Undo")'); ok('undo is offered', await undo.count() === 1); await undo.click(); await m.waitForSelector('#job-demo-long-4', { state: 'attached' });
    ok('undo brings it back', true);
    await m.click('[data-review-close]'); await m.waitForTimeout(200);
  });
  await step('select', async () => {
    // The list is loaded again after the undo above, and takes the row it scrolls to with it.
    await m.waitForTimeout(700); await m.waitForFunction(() => !document.querySelector('.htmx-request'));
    await m.evaluate(() => document.getElementById('job-demo-long-6').scrollIntoView({ block: 'center' }));
    const bx = await m.locator('#job-demo-long-6 .job-row__title').boundingBox();
    await m.mouse.move(bx.x + 10, bx.y + 5); await m.mouse.down(); await m.waitForTimeout(600); await m.mouse.up(); await m.waitForTimeout(150);
    ok('long press selects, opens nothing', await m.textContent('#batch-count-label') === '1 selected' && !(await m.locator('.review-detail').count()));
    await m.click('#job-demo-long-7 .job-row__title');
    ok('a tap adds', await m.textContent('#batch-count-label') === '2 selected');
    await m.waitForTimeout(100); await m.evaluate(() => htmx.trigger(document.body, 'jobsChanged')); await m.waitForTimeout(900);
    ok('selection survives a refresh', await m.textContent('#batch-count-label') === '2 selected');
    ok('native Back leaves selecting', await m.evaluate(() => window.audioreapStopSelecting()) === true && !(await m.locator('#batch-toolbar').isVisible()));
  });
  await step('swipe', async () => {
    const swipe = (id, dx) => m.evaluate(async ([id, dx]) => { const el = document.getElementById('job-' + id); const r = el.getBoundingClientRect(); const t = el.querySelector('.job-row__title');
      const T = x => new Touch({ identifier: 1, target: t, clientX: x, clientY: r.y + 20 }); const f = (n, x) => t.dispatchEvent(new TouchEvent(n, { bubbles: true, cancelable: true, touches: n === 'touchend' ? [] : [T(x)], changedTouches: [T(x)] }));
      f('touchstart', 150); f('touchmove', 150 + dx / 2); f('touchmove', 150 + dx); f('touchend', 150 + dx); }, [id, dx]);
    await swipe('demo-long-6', 40); await m.waitForTimeout(300); ok('a short swipe does nothing', !m.posts.some(p => p.includes('demo-long-6')));
    // Its own answer: the message about the track before it may still be there.
    const answered = m.waitForResponse((r) => r.url().endsWith('/jobs/demo-long-6/approve'), { timeout: 15000 });
    await swipe('demo-long-6', 170); await answered; await m.waitForFunction(() => !/Approving/.test(document.getElementById('feedback-stack').innerText)); await m.waitForTimeout(300);
    ok('and says so', /Approved/.test(await m.innerText('#feedback-stack')), await m.innerText('#feedback-stack'));
    ok('swipe approves with no fields', m.posts.some(p => p.trim() === 'POST /jobs/demo-long-6/approve'), m.posts.slice(-3));
    const page = await (await m.request.get(U + '/jobs?view=completed')).text(); ok('the swiped track kept its title', page.includes('Superheroes') && !page.includes('Unknown'));
    await swipe('demo-long-7', -170); await m.waitForTimeout(300); ok('swipe left asks first', await m.locator('dialog.confirm-dialog[open]').count() === 1);
    await m.keyboard.press('Escape');
  });
  await step('album approve', async () => {
    await m.click('#open-demo-long-9'); await m.click('[data-sheet-open^="edit-sheet"]'); await m.fill('#rv-genre-demo-long-9', 'House'); await m.click('[data-editor] [data-sheet-close]'); await m.click('[data-review-close]');
    await m.waitForTimeout(200); await m.click('#album-demo-long .job-group__bar button[type=submit]'); await m.waitForSelector('dialog.confirm-dialog[open]');
    const asked = (await m.innerText('dialog.confirm-dialog')).replace(/\s+/g, ' ').trim();
    ok('the question is short', /^Approve (\d+) tracks\? \1 tracks will be added to your library\. 1 flagged track will remain in Review\. Cancel Approve$/.test(asked), asked);
    await shot(m, 'approve-dialog');
    await m.click('dialog.confirm-dialog .confirm-dialog__actions .btn >> nth=-1');
    ok('the rows say at once that it is going on', await m.locator('.is-approving').count() > 0 || await m.locator('.jobs-batch-result').count() > 0); await m.waitForSelector('.jobs-batch-result', { timeout: 15000 });
    const post = decodeURIComponent(m.posts.at(-1)); ok('album approval carries the edit', post.includes('"demo-long-9":{"genre":"House"}'), post.slice(0, 300));
    ok('flagged track stays', await m.locator('#album-demo-long [data-review-row]').count() === 1, await m.locator('#album-demo-long [data-review-row]').count());
  });
  const d = await mk({ viewport: { width: 1366, height: 860 } });
  await step('desktop', async () => {
    await d.goto(U + '/jobs'); await d.waitForSelector('.review-detail');
    ok('desktop opens the first track, address untouched', d.url().endsWith('/jobs'));
    await d.click('#jobs-tab-active'); await d.waitForSelector('[data-jobs-view="active"]');
    ok('the tab is in the address, the pane is gone', d.url().endsWith('view=active') && !(await d.locator('.review-detail').count()));
    ok('an album shows how far it is', await d.locator('#album-demo-running [role=progressbar]').getAttribute('aria-valuemax') === '3');
    ok('what waits for its track list is active, what failed is not', await d.locator('#album-demo-fetching').count() === 1 && await d.locator('#album-demo-lost, #album-demo-long').count() === 0);
    // Failed, because nothing in it makes the list refresh for another reason.
    await d.click('#jobs-tab-failed'); await d.waitForSelector('[data-jobs-view="failed"]'); await d.waitForTimeout(700);
    const polled = (await d.waitForRequest('**/jobs/list?**', { timeout: 65000 })).url(); await d.waitForTimeout(500);
    ok('the poll asks for the tab that is showing, and stays there', polled.endsWith('view=failed') && await d.locator('[data-jobs-view="failed"]').count() === 1, polled);
    await d.goBack(); await d.waitForSelector('[data-jobs-view="active"]');
    await d.goBack(); await d.waitForSelector('[data-jobs-view="review"]'); await d.waitForSelector('.review-detail');
    await d.click('[data-origin-menu] summary'); await d.click('#jobs-origin-jellysonic'); await d.waitForSelector('#job-list .chip--remove');
    ok('origin filter', await d.locator('#album-demo-long').count() === 1 && await d.locator('#job-demo-flagged').count() === 0);
    ok('the filter can be taken off in the list', await d.locator('#job-list .chip--remove').count() === 1);
    await d.click('[data-origin-menu] summary'); await d.click('#jobs-origin-all'); await d.waitForTimeout(400);
    await d.click('#open-demo-flagged'); await d.waitForSelector('#review-demo-flagged');
    await d.click('#review-demo-flagged >> text=Replace source'); await d.waitForSelector('#review-demo-flagged .source-option');
    ok('sources load on demand', await d.locator('.source-option').count() >= 1);
    await d.locator('#review-demo-flagged .source-option button:has-text("Use this")').first().click(); await d.click('#confirm-dialog-accept');
    await d.waitForFunction(() => !document.getElementById('review-demo-flagged')); await d.waitForTimeout(900);
    ok('a new source sends it back to downloading and opens the next', await d.locator('#job-demo-flagged').count() === 0 && await d.locator('.review-detail').count() === 1);
    await d.click('#open-demo-probable'); await d.waitForSelector('#review-demo-probable');
    await d.click('.review-actions [type=submit]'); await d.click('[data-review-step="1"]'); await d.waitForTimeout(1500);
    const at = await d.locator('.review-detail').getAttribute('data-job-id');
    ok('moving on during a save stays where you went', at !== 'demo-probable' && await d.locator('#job-demo-probable').count() === 0, at);
    ok('the message about it came too', !(await d.locator('.status-toast--working').count()));
    await d.route('**/jobs/demo-enrichment/approve', async r => { await new Promise(s => setTimeout(s, 600)); await r.fulfill({ status: 500, body: 'no' }); });
    await d.click('#open-demo-enrichment'); await d.waitForSelector('#review-demo-enrichment'); await d.click('text=Apply changes'); await d.click('[data-review-step="1"]'); await d.waitForTimeout(1200);
    ok('a save that fails after moving on is reported', await d.locator('.status-toast--error').count() === 1 && await d.locator('#job-demo-enrichment').count() === 1);
    await d.click('#open-demo-verified'); await d.waitForSelector('#review-demo-verified');
    await d.click('.review-tech summary'); await d.waitForTimeout(700);
    ok('the path is a technical detail', /\.wav|\//.test(await d.textContent('#dest-path-demo-verified')), await d.textContent('#dest-path-demo-verified'));
    await d.goto(U + '/jobs?job=demo-album-1'); await d.waitForSelector('[data-keep-album]');
    const suggest = d.waitForRequest(r => r.url().includes('suggest-track-number')); await d.click('[data-sheet-open^="edit-sheet"]'); await d.fill('#rv-album-demo-album-1', 'TRON'); await d.press('#rv-album-demo-album-1', 'Tab'); ok('track number is looked up with album and title', /album=TRON/.test((await suggest).url()) && /title=Album/.test((await suggest).url()), (await suggest).url()); await d.click('[data-editor] [data-sheet-close]'); await d.click('[data-review-discard]');
    await d.uncheck('[data-keep-album]'); ok('leaving the album clears it', /Single/.test(await d.textContent('.review-album')), await d.textContent('.review-album'));
    await d.click('[data-review-discard]'); ok('undo edits', !/Single/.test(await d.textContent('.review-album')) && await d.isChecked('[data-keep-album]'));
    await d.goto(U + '/jobs?job=demo-missing'); await d.waitForSelector('.review-actions >> text=Download again'); ok('missing file offers a new download', !(await d.locator('.review-actions [type=submit]').count()));
    await d.goto(U + '/jobs?job=nope'); await d.waitForTimeout(400); ok('unknown job is just the list', await d.locator('#job-list [data-review-row]').count() > 0);
  });
  console.log(bad ? bad + ' FAILED' : 'all passed'); await b.close(); process.exit(bad ? 1 : 0);
})();
