/* ── Going to another page without stopping the music ─────────────────────────
 *
 * Links load a new page, as they do everywhere. Only while something is in the player is
 * the page exchanged instead: the bars and <main> are replaced, and the player, which is
 * outside them, plays on. Whatever goes wrong with that, the link is simply followed.
 *
 * So a page's script can run again and again in one document. What it attaches to things
 * that outlive the page (document, body, window, the audio) has to be attached with
 *     const on = window.audioreapPage();
 *     on(document, 'click', …);
 * which ends when the page is left. What app.js does for every page is in audioreapEachPage.
 */
(function () {
  'use strict';

  let life = new AbortController();
  window.audioreapPage = () => {
    const { signal } = life;
    return (target, type, handler, options) => target.addEventListener(type, handler,
      { ...(options === true ? { capture: true } : options), signal });
  };

  const eachPage = [];
  window.audioreapEachPage = (run) => { eachPage.push(run); run(); };

  // Whether htmx knows the page yet: what a script triggers before that is not heard.
  window.audioreapReady = false;
  document.addEventListener('DOMContentLoaded', () => { window.audioreapReady = true; });

  const busy = () => currentId !== null;   // app.js: something is in the player
  const address = (url) => url.pathname + url.search;
  let shown = address(location);
  // A page may change its own address (a search does); what counts is where it was left.
  window.addEventListener('click', () => { shown = address(location); }, true);

  let exchanged = false;
  /* Whether Back in the app bar has somewhere to go. The referrer is the page this document
     was opened from, which says nothing about the pages exchanged since. */
  window.audioreapCanGoBack = () => {
    if (exchanged) return window.navigation ? window.navigation.canGoBack : true;
    try { return new URL(document.referrer).origin === location.origin && history.length > 1; } catch (e) { return false; }
  };

  const shell = (doc) => Array.from(doc.querySelectorAll('link[rel=stylesheet], body > script[src]'),
    (el) => el.getAttribute('href') || el.getAttribute('src')).join();
  const scrolled = new Map();

  /* A picture that is taken off the page is loaded all the same. There are six connections
     to the server, so what comes next would wait for all the covers nobody will see. */
  const giveUp = (img) => { if (!img.complete) img.removeAttribute('src'); };
  document.addEventListener('htmx:beforeCleanupElement', (event) => {
    if (event.target.tagName === 'IMG') giveUp(event.target);
  });

  async function run(old) {
    const script = document.createElement('script');
    if (!old.src) {
      script.textContent = old.textContent;
      old.replaceWith(script);
      return;
    }
    await new Promise((resolve, reject) => {
      script.onload = resolve;
      script.onerror = () => reject(new Error('script not loaded'));
      script.fetchPriority = 'high';   // the page waits for it, and not for its covers
      script.src = old.getAttribute('src');
      old.replaceWith(script);
    });
  }

  /* What the page has asked for and not been told yet. An answer that comes after it was left
     would still change the address, to that of a page that isn't shown. What saves something
     isn't among them: that goes on, and says how it went. */
  let asked = [];
  document.addEventListener('htmx:beforeSend', (event) => {
    const { elt, xhr, requestConfig } = event.detail;
    asked = asked.filter((other) => other.readyState !== XMLHttpRequest.DONE);
    if (requestConfig.verb === 'get' && elt.closest('main')) asked.push(xhr);
  });

  function leave() {
    asked.forEach((xhr) => xhr.abort());
    asked = [];
    life.abort();
    life = new AbortController();
    window.audioreapReady = false;
    window.audioreapStopSelecting = undefined;
    window.audioreapRefresh = undefined;
    closeJumpPalette();
    const confirming = document.getElementById('confirm-dialog');
    if (confirming.open) confirming.close('cancel');
    // Messages may be shown inside a sheet, and would go away with it.
    document.body.append(document.getElementById('feedback-stack'));
    document.body.className = '';
  }

  function put(next) {
    document.title = next.title;
    const bar = document.getElementById('app-bar');
    const links = bar.querySelector('.nav-links');   // stays: it keeps count of what needs a review
    bar.replaceChildren(...Array.from(next.getElementById('app-bar').children, (el) => (el.matches('.nav-links') ? links : el)));
    document.querySelectorAll('.nav-links a, #tab-bar a').forEach((link) => {
      const same = next.querySelector((link.matches('.tab-item') ? '#tab-bar' : '.nav-links') + ' a[href="' + link.getAttribute('href') + '"]');
      link.className = same.className;
      link.toggleAttribute('aria-current', same.hasAttribute('aria-current'));
      if (same.hasAttribute('aria-current')) link.setAttribute('aria-current', 'page');
    });
    const main = document.querySelector('main');
    main.querySelectorAll('img').forEach(giveUp);
    main.replaceWith(next.querySelector('main'));
    document.getElementById('page-scripts').replaceWith(next.getElementById('page-scripts'));
  }

  let latest = 0;
  let request = null;
  let working = Promise.resolve();

  /* how: 'push' for a link, 'replace' for the same address, 'back' when the browser has
     changed the address already. */
  async function visit(href, how) {
    const mine = ++latest;
    if (request) request.abort();
    request = new AbortController();
    const url = new URL(href, location.href);
    const follow = () => {
      if (how === 'push') location.assign(url); else location.reload();
    };
    let next, landed;
    try {
      const response = await fetch(url, { headers: { Accept: 'text/html' }, cache: 'no-store', signal: request.signal });
      if (mine !== latest) return;
      if (!response.ok || !(response.headers.get('Content-Type') || '').startsWith('text/html')) { follow(); return; }
      landed = new URL(response.url);
      landed.hash = url.hash;
      next = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (mine !== latest) return;
      // Another version since this page was opened, or a page that isn't ours (signing in).
      if (!next.getElementById('page-scripts') || shell(next) !== shell(document)) { follow(); return; }
    } catch (e) {
      if (mine === latest) follow();
      return;
    }
    // One at a time, or a script of the page before would run in this one.
    working = working.then(() => (mine === latest ? exchange(next, landed, how) : null)).catch(() => location.reload());
    await working;
  }

  async function exchange(next, url, how) {
    const top = how === 'replace' ? window.scrollY : how === 'back' ? scrolled.get(address(url)) || 0 : 0;
    scrolled.set(shown, window.scrollY);
    leave();
    exchanged = true;
    if (how === 'push') history.pushState(null, '', url);
    else history.replaceState(null, '', url);
    shown = address(url);
    put(next);
    window.scrollTo(0, top);
    // As for a page that is loaded: what every page gets, its own scripts, and then htmx.
    eachPage.forEach((each) => each());
    for (const script of document.querySelectorAll('main script, #page-scripts script')) await run(script);
    htmx.process(document.getElementById('app-bar'));
    htmx.process(document.querySelector('main'));
    window.audioreapReady = true;
    htmx.trigger(document.body, 'htmx:load', { elt: document.querySelector('main') });
    if (top) window.scrollTo(0, top);
    // Where a screen reader goes on; a page that puts the focus somewhere itself has done so.
    if (document.activeElement === document.body) document.getElementById('app-title').focus({ preventScroll: true });
  }

  // On window, so after everything on the page has had its say about the click.
  window.addEventListener('click', (event) => {
    const link = event.target.closest && event.target.closest('a[href]');
    if (!link || !busy() || event.defaultPrevented || event.button) return;
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if ((link.target && link.target !== '_self') || link.hasAttribute('download')) return;
    const url = new URL(link.href, location.href);
    if (url.origin !== location.origin || /^\/(api|static)\//.test(url.pathname)) return;
    if (url.hash && address(url) === address(location)) return;
    event.preventDefault();
    visit(url, address(url) === address(location) ? 'replace' : 'push');
  });

  /* Back and Forward between pages that were exchanged: the browser only changes the address.
     Before htmx and the page itself, which would take it for one of their own. Moving within
     Jobs is for jobs.js. */
  window.addEventListener('popstate', (event) => {
    if (!exchanged) return;
    const from = shown.split('?')[0];
    if (address(location) === shown || (location.pathname === from && from === '/jobs')) return;
    event.stopImmediatePropagation();
    if (busy()) visit(location.href, 'back'); else location.reload();
  });

  /* The page again, for whatever changed on the server. */
  window.audioreapReload = () => {
    if (busy()) visit(location.href, 'replace'); else location.reload();
  };

  // The server asking for another page, or this one again, after something was saved.
  document.addEventListener('htmx:beforeOnLoad', (event) => {
    const { xhr } = event.detail;
    const to = xhr.getResponseHeader('HX-Redirect');
    if (!busy() || (!to && xhr.getResponseHeader('HX-Refresh') !== 'true')) return;
    event.preventDefault();
    if (to) visit(to, 'push'); else window.audioreapReload();
  });
})();
