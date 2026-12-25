/* ── Library ─────────────────────────────────────────────────────────────────
 *
 * The lists are searched and filtered by their form (htmx) and the address follows.
 * What is here is the rest: a tab that remembers its search, selecting several, and
 * going on to the next thing after something on the Health page is fixed.
 */
(function () {
  'use strict';

  /* ── A view keeps its search and filters while the tab is open ─────────── */
  const VIEWS = ['/library/browse', '/library/albums', '/library/artists'];
  const key = (path) => 'ar-library:' + path;
  function remember() {
    if (!VIEWS.includes(location.pathname)) return;
    try { sessionStorage.setItem(key(location.pathname), location.search); } catch (e) {}
  }
  function restoreLinks() {
    document.querySelectorAll('.library-nav a:not([aria-current]), #app-bar > a').forEach((link) => {
      const path = link.getAttribute('href').split('?')[0];
      if (!VIEWS.includes(path)) return;
      try { link.setAttribute('href', path + (sessionStorage.getItem(key(path)) || '')); } catch (e) {}
    });
  }
  remember();
  restoreLinks();
  document.body.addEventListener('htmx:afterSettle', remember);

  const current = document.querySelector('.library-nav [aria-current]');
  function showCurrent() {
    const nav = current.parentElement;
    nav.scrollLeft = current.offsetLeft - nav.offsetLeft - (nav.clientWidth - current.clientWidth) / 2;
  }
  if (current) {
    showCurrent();
    current.parentElement.addEventListener('htmx:afterSettle', showCurrent);   // the number makes it wider
  }

  /* ── "Show more" goes on where it was pressed ──────────────────────────── */
  let before = null;
  document.body.addEventListener('htmx:beforeSwap', (event) => {
    const more = event.detail.target;
    before = more && more.matches && more.matches('[data-more]') ? more.previousElementSibling : null;
  });
  document.body.addEventListener('htmx:afterSettle', () => {
    if (before && before.nextElementSibling && document.activeElement === document.body) {
      const next = before.nextElementSibling.querySelector('a, button');
      if (next) next.focus({ preventScroll: true });
    }
    before = null;
  });

  /* ── Selecting several ─────────────────────────────────────────────────── */
  const list = document.querySelector('[data-selectable-list]');
  const bar = document.querySelector('[data-select-bar]');
  if (list && bar) {
    const selecting = () => list.classList.contains('is-selecting');
    const boxes = (which) => Array.from(list.querySelectorAll('.lib-check' + (which || '')));
    const start = document.querySelector('[data-select-start]');

    const count = () => {
      const n = boxes(':checked').length;
      document.querySelectorAll('[data-select-count]').forEach((el) => { el.textContent = n + ' selected'; });
      bar.querySelector('[data-select-edit]').disabled = !n;
    };
    const set = (on) => {
      list.classList.toggle('is-selecting', on);
      bar.hidden = !on;
      start.hidden = on;
      if (!on) boxes(':checked').forEach((box) => { box.checked = false; });
      count();
    };
    const stop = () => {
      if (!selecting()) return false;
      set(false);
      start.focus({ preventScroll: true });
      return true;
    };

    start.addEventListener('click', () => {
      set(true);
      const first = boxes()[0];
      if (first) first.focus({ preventScroll: true });
    });
    bar.querySelector('[data-select-stop]').addEventListener('click', stop);
    bar.querySelector('[data-select-all]').addEventListener('click', () => {
      const all = boxes().every((box) => box.checked);
      boxes().forEach((box) => { box.checked = !all; });
      count();
    });
    list.addEventListener('change', (event) => { if (event.target.matches('.lib-check')) count(); });
    // Meanwhile a tap anywhere on a row ticks it, instead of opening it.
    list.addEventListener('click', (event) => {
      const row = selecting() && event.target.closest('[data-selectable]');
      if (!row || event.target.matches('.lib-check')) return;
      event.preventDefault();
      event.stopPropagation();
      const box = row.querySelector('.lib-check');
      if (box) { box.checked = !box.checked; count(); }
    }, true);
    document.body.addEventListener('htmx:afterSettle', count);
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && !document.querySelector('dialog[open]')) stop();
    });
    window.audioreapStopSelecting = stop;   // Android's Back, see native.js

    const sheet = document.getElementById('bulk-sheet');
    sheet.addEventListener('htmx:afterRequest', (event) => {
      if (!event.detail.successful || event.detail.xhr.getResponseHeader('X-Feedback-Level')) return;
      sheet.close();
      sheet.querySelector('form').reset();
      document.getElementById('bulk-result').textContent = '';
      stop();
      htmx.trigger('#library-form', 'submit');
    });
  }

  /* ── Genres: filter the names ──────────────────────────────────────────── */
  const genreFilter = document.getElementById('genre-search');
  if (genreFilter) {
    const apply = () => {
      const wanted = genreFilter.value.trim().toLowerCase();
      const names = Array.from(document.querySelectorAll('[data-genre-name]'));
      names.forEach((el) => { el.hidden = !el.dataset.genreName.includes(wanted); });
      document.getElementById('genre-no-match').hidden = !names.length || names.some((el) => !el.hidden);
    };
    genreFilter.addEventListener('input', apply);
    document.body.addEventListener('htmx:afterSettle', apply);
  }

  // An empty list offers a rescan; afterwards there may be something in it.
  document.body.addEventListener('libraryChanged', () => {
    if (document.querySelector('[data-reload-page]')) location.reload();
  });

  /* ── Opening what a link or the address points at ──────────────────────── */
  function open(id, focus) {
    const target = id && document.getElementById(id);
    if (!target) return;
    for (let el = target; el; el = el.parentElement) if (el.tagName === 'DETAILS') el.open = true;
    target.scrollIntoView({ block: 'start' });
    const summary = target.querySelector('summary, button');
    if (focus && summary) summary.focus({ preventScroll: true });
  }
  document.addEventListener('click', (event) => {
    const opener = event.target.closest('[data-open]');
    if (!opener) return;
    event.preventDefault();
    const menu = opener.closest('details.menu');
    if (menu) menu.open = false;
    open(opener.dataset.open, true);
  });
  function openHash() {
    if (/^#(check|task)-[\w-]+$/.test(location.hash)) open(location.hash.slice(1));
  }
  // Only once htmx listens: opening a check is what loads its list.
  document.addEventListener('DOMContentLoaded', () => setTimeout(openHash));
  window.addEventListener('hashchange', openHash);

  /* ── Health: one fixed, on to the next ─────────────────────────────────── */
  const health = document.querySelector('[data-health]');
  if (!health) return;
  let after = null;   // where the focus goes when what had it disappears

  health.addEventListener('htmx:beforeRequest', (event) => {
    const row = event.target.closest('.fix-row');
    const check = event.target.closest('.check');
    if (!row || !check) return;
    after = { next: row.nextElementSibling || row.previousElementSibling, summary: check.querySelector('summary') };
  });
  health.addEventListener('htmx:afterRequest', (event) => {
    const { elt, successful, xhr, requestConfig } = event.detail;
    if (!successful || requestConfig.verb === 'get' || !elt.closest('[data-check-list]')) return;
    if ((xhr.getResponseHeader('X-Feedback-Level') || 'success') !== 'success') return;
    const list = elt.closest('[data-check-list]');
    if (elt.matches('[data-reload-list]') || !list.querySelector('.fix-row')) htmx.trigger(list, 'reload');
    htmx.trigger(document.body, 'healthChanged');
    setTimeout(moveOn);   // a row that is simply gone settles nothing
  });
  function moveOn() {
    if (!after || document.activeElement !== document.body) return;
    const next = after.next && after.next.isConnected && after.next.querySelector('.fix-row__actions :is(a, button)');
    (next || after.summary).focus({ preventScroll: true });
    after = null;
  }
  document.body.addEventListener('htmx:afterSettle', moveOn);
})();
