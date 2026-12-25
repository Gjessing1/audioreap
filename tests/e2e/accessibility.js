// Scans every page, and what opens on them, for accessibility errors with axe-core.
//
//   scripts/browser-tests.sh accessibility
//
// Everything axe can decide on its own for WCAG 2.2 AA has to pass, in both themes and on
// a phone as well as a desktop. It opens things but changes nothing.
const { chromium } = require('playwright-core');
const axe = require('axe-core').source;
const U = process.env.PREVIEW_URL || 'http://127.0.0.1:8018';
const TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'];
let bad = 0;

const settle = async (page) => {
  await page.waitForLoadState('domcontentloaded');
  await page.waitForTimeout(80);
  await page.waitForFunction(() => window.htmx && !document.querySelector('.htmx-request'));
};
const editor = async (page) => {
  await page.locator('[aria-label^="Edit "]').first().click();
  await page.waitForSelector('#track-sheet[open] #track-editor');
};
const unfold = async (page, text, ready) => {
  await page.locator(`#track-sheet summary:has-text("${text}")`).click();
  if (ready) await page.waitForSelector(ready);
};

// name → [address, what to do there first]
const VIEWS = {
  find: ['/acquire'],
  results: ['/acquire?q=daft', async (p) => { await p.waitForSelector('#cloud-results .list-row'); }],
  discover: ['/discography'],
  playlists: ['/playlists', async (p) => { await p.fill('#playlist-url', 'https://www.youtube.com/playlist?list=demo'); await p.keyboard.press('Enter'); await p.waitForSelector('#playlist-preview form'); }],
  discography: ['/discography/artist-0'],
  release: ['/discography/artist-0', async (p) => { await p.locator('.release__open:visible').first().click(); await p.waitForSelector('#album-sheet .track-row'); }],
  jobs: ['/jobs?view=review'],
  'jobs filter': ['/jobs?view=review', async (p) => { await p.click('[data-origin-menu] summary'); await p.waitForSelector('#jobs-origin-jellysonic'); }],
  approve: ['/jobs?view=review', async (p) => { await p.click('#album-demo-long .job-group__bar button[type=submit]'); await p.waitForSelector('#confirm-dialog[open]'); }],
  review: ['/jobs?view=review', async (p) => { await p.click('#open-demo-flagged'); await p.waitForSelector('#review-demo-flagged'); }],
  sources: ['/jobs?view=review', async (p) => { await p.click('#open-demo-flagged'); await p.click('[data-source-toggle]'); await p.waitForSelector('.source-option'); }],
  details: ['/jobs?view=review', async (p) => { await p.click('#open-demo-verified'); await p.click('#review-demo-verified [data-sheet-open^="edit-sheet"]'); await p.waitForSelector('dialog[open]'); }],
  failed: ['/jobs?view=failed'],
  active: ['/jobs?view=active'],
  done: ['/jobs?view=completed'],
  library: ['/library'],
  tracks: ['/library/browse?q=neil'],
  player: ['/library/browse?q=dreams', async (p) => { await p.locator('.play-btn').first().click(); await p.waitForSelector('#player-bar:not(.hidden)'); }],
  albums: ['/library/albums?q=neil'],
  album: ['/library/albums/al4'],
  artists: ['/library/artists?q=neil'],
  artist: ['/library/artists/a4'],
  genres: ['/library/genres'],
  health: ['/library/health'],
  check: ['/library/health/no-mbid', async (p) => { await p.waitForSelector('.fix-row'); }],
  maintenance: ['/library/maintenance'],
  loudness: ['/library/maintenance/loudness'],
  trash: ['/library/trash'],
  settings: ['/settings'],
  'settings search': ['/settings?q=lyrics'],
  'settings library': ['/settings/library'],
  'settings dialog': ['/settings/library', async (p) => { await p.click('#set-rescan_interval_minutes'); await p.click('dialog[open] label:has-text("Custom")'); }],
  'settings other': ['/settings/notifications'],
  'settings server': ['/settings/server', async (p) => { await p.waitForSelector('#state-navidrome:has-text("Connected")'); }],
  'settings sign-in': ['/settings/advanced/youtube'],
  configuration: ['/settings/advanced/configuration', async (p) => { await p.click('summary:has-text("Folders")'); }],
  about: ['/settings/about', async (p) => { await p.waitForSelector('#about-app:not([hidden])'); }],
  editor: ['/library/browse?q=dreams', editor],
  lyrics: ['/library/browse?q=dreams', async (p) => { await editor(p); await unfold(p, 'Lyrics', '#lyrics-form'); }],
  replace: ['/library/browse?q=dreams', async (p) => { await editor(p); await unfold(p, 'Replace source'); await p.click('#editor-replace button:has-text("Search")'); await p.waitForSelector('#track-sheet .source-option'); }],
  match: ['/library/browse?q=dreams', async (p) => { await editor(p); await unfold(p, 'MusicBrainz'); await p.click('#editor-match button:has-text("Search")'); await p.waitForSelector('#track-sheet .match-row'); }],
};

(async () => {
  const browser = await chromium.launch({ args: ['--no-sandbox'] });
  const only = process.env.ONLY && process.env.ONLY.split(',');
  const work = Object.entries(VIEWS).filter(([name]) => !only || only.includes(name));
  const scan = async (setting, name, [url, prepare]) => {
    // Without motion: half faded in is a contrast error that nobody sees.
    const context = await browser.newContext({ reducedMotion: 'reduce', ...setting.options });
    const page = await context.newPage();
    page.setDefaultTimeout(8000);
    const label = `${name} (${setting.name})`;
    try {
      await page.goto(U + url);
      await settle(page);
      if (prepare) { await prepare(page); await settle(page); }
      await page.waitForTimeout(250);
      await page.evaluate(axe);
      const found = await page.evaluate((tags) => window.axe.run(document, { runOnly: tags, resultTypes: ['violations'] }), TAGS);
      if (found.violations.length) bad++;
      console.log((found.violations.length ? 'FAIL ' : 'ok   ') + label);
      for (const v of found.violations) {
        console.log(`       ${v.id} (${v.impact}): ${v.help}, ${v.nodes.length}×`);
        for (const node of v.nodes.slice(0, 3)) console.log(`         ${node.html.replace(/\s+/g, ' ').slice(0, 170)}${v.id === 'color-contrast' ? ' → ' + node.any.map((c) => c.data && c.data.contrastRatio).join() : ''}`);
      }
      if (setting.options.isMobile) {   // 320 px is also what a page at 400% zoom has
        await page.setViewportSize({ width: 320, height: 640 });
        await page.waitForTimeout(100);
        const wide = await page.evaluate(() => Math.max(...[document.documentElement, ...document.querySelectorAll('dialog[open]')].map((el) => el.scrollWidth - el.clientWidth)));
        if (wide > 0) { bad++; console.log(`FAIL ${label}: ${wide} px too wide for 320`); }
      }
    } catch (e) {
      bad++;
      console.log(`FAIL ${label} (threw) → ${e.message.split('\n').slice(0, 5).join(' | ')}`);
    }
    await context.close();
  };
  const desktop = { width: 1280, height: 860 }, phone = { width: 390, height: 844 };
  const settings = [
    { name: 'desktop, light', options: { viewport: desktop, colorScheme: 'light' } },
    { name: 'phone, dark', options: { viewport: phone, colorScheme: 'dark', hasTouch: true, isMobile: true } },
  ];
  const queue = settings.flatMap((setting) => work.map(([name, view]) => [setting, name, view]));
  await Promise.all(Array.from({ length: 4 }, async () => { while (queue.length) await scan(...queue.shift()); }));
  await browser.close();
  console.log(bad ? `\n${bad} failed` : '\nall passed');
  process.exit(bad ? 1 : 0);
})();
