/* ── Artists' releases, and the album sheet ───────────────────────────────────
 *
 * partials/discography_content.html holds every release; what is shown of them is
 * decided here: the type, a filter on the title, the order, a grid or a list, and
 * selecting several. The choices are kept for the visit, so Back finds them again.
 *
 * The album sheet (partials/album_sheet.html) is used by search results as well.
 */
(function () {
  'use strict';

  const root = () => document.querySelector('[data-disco]');
  const releases = () => Array.from(document.querySelectorAll('.release'));
  const LAYOUT = 'ar-disco-layout';   // the same for every artist, and kept

  let artist = '';
  let state = { kind: '', sort: 'new', filter: '' };
  let selecting = false;
  const opened = new Set();           // releases whose other editions are shown

  function stored() {
    try { return JSON.parse(sessionStorage.getItem('ar-disco:' + artist) || 'null') || {}; } catch (e) { return {}; }
  }
  function layout() {
    try { return localStorage.getItem(LAYOUT) === 'list' ? 'list' : 'grid'; } catch (e) { return 'grid'; }
  }

  const year = (el) => Number(el.dataset.year) || 0;
  const byTitle = (a, b) => a.dataset.title.localeCompare(b.dataset.title);
  const have = (el) => (el.dataset.state === 'in_library' ? 0 : 1);
  const ORDERS = {
    new: (a, b) => year(b) - year(a) || byTitle(a, b),
    // Without a year it isn't the oldest, it is unknown.
    old: (a, b) => (year(a) || 9999) - (year(b) || 9999) || byTitle(a, b),
    title: byTitle,
    have: (a, b) => have(a) - have(b) || ORDERS.new(a, b),
    missing: (a, b) => have(b) - have(a) || ORDERS.new(a, b),
  };

  function apply() {
    const page = root();
    if (!page || !page.querySelector('.releases')) return;
    const list = page.querySelector('.releases');
    const wanted = state.filter.trim().toLowerCase();
    let shown = 0;
    releases().forEach((el) => {
      const match = el.dataset.title.toLowerCase().includes(wanted);
      const edition = el.dataset.editionOf;
      // Typing looks everywhere: what is typed may well be a single.
      el.hidden = wanted ? !match : el.dataset.kind !== state.kind || Boolean(edition && !opened.has(edition));
      if (!el.hidden) shown += 1;
    });

    const originals = releases().filter((el) => !el.dataset.editionOf).sort(ORDERS[state.sort] || ORDERS.new);
    const editions = releases().filter((el) => el.dataset.editionOf);
    originals.forEach((el) => {
      const id = el.querySelector('[data-album]').dataset.album;
      list.append(el, ...editions.filter((other) => other.dataset.editionOf === id));
    });

    page.querySelector('[data-disco-none]').hidden = shown > 0;
    page.querySelectorAll('[data-kind-choice]').forEach((chip) => {
      const on = !wanted && chip.dataset.kindChoice === state.kind;
      chip.classList.toggle('chip--on', on);
      chip.setAttribute('aria-pressed', String(on));
    });
    list.dataset.layout = layout();
    const button = page.querySelector('[data-disco-layout]');
    button.setAttribute('aria-pressed', String(layout() === 'list'));
    button.setAttribute('aria-label', layout() === 'list' ? 'Show as a grid' : 'Show as a list');
    showSelection();
  }

  function set(change) {
    state = { ...state, ...change };
    try { sessionStorage.setItem('ar-disco:' + artist, JSON.stringify(state)); } catch (e) {}
    apply();
  }

  /* The list is replaced when the rest of a long discography arrives; what was ticked in
     the old one is ticked in the new. */
  let ticked = [];
  document.body.addEventListener('htmx:beforeSwap', () => {
    if (selecting) ticked = Array.from(document.querySelectorAll('.release__check:checked'), (box) => box.value);
  });

  /* ── Selecting ───────────────────────────────────────────────────────────── */
  function showSelection() {
    const page = root();
    const bar = page.querySelector('[data-disco-bulk]');
    const count = page.querySelectorAll('.release__check:checked').length;
    page.classList.toggle('is-selecting', selecting);
    page.querySelector('[data-disco-select]').hidden = selecting;
    bar.hidden = !selecting;
    bar.querySelector('[data-bulk-count]').textContent = count + ' selected';
    const get = bar.querySelector('[data-bulk-get]');
    get.disabled = !count;
    get.textContent = count === 1 ? 'Get 1 release' : count ? 'Get ' + count + ' releases' : 'Get';
  }

  function select(on) {
    const was = selecting;
    selecting = on;
    if (!on) document.querySelectorAll('.release__check:checked').forEach((box) => { box.checked = false; });
    if (root() && root().querySelector('.releases')) showSelection();
    return was;
  }

  const stopSearchSelecting = window.audioreapStopSelecting;
  window.audioreapStopSelecting = () =>    // Android's Back, see native.js
    (selecting && select(false)) || Boolean(stopSearchSelecting && stopSearchSelecting());

  // Capture: while selecting, a tap on an album ticks it, and must not open it as well.
  document.addEventListener('click', (event) => {
    const opener = selecting && event.target.closest('.release__open');
    if (!opener) return;
    event.preventDefault();
    event.stopPropagation();
    const box = opener.parentElement.querySelector('.release__check');
    if (box) { box.checked = !box.checked; showSelection(); }
  }, true);

  document.addEventListener('click', (event) => {
    const hit = (selector) => event.target.closest(selector);
    const page = root();
    if (!page) return;
    if (hit('[data-kind-choice]')) {
      page.querySelector('[data-disco-filter]').value = '';
      set({ kind: hit('[data-kind-choice]').dataset.kindChoice, filter: '' });
    } else if (hit('[data-disco-layout]')) {
      try { localStorage.setItem(LAYOUT, layout() === 'list' ? 'grid' : 'list'); } catch (e) {}
      apply();
    } else if (hit('[data-disco-select]')) {
      select(true);
    } else if (hit('[data-bulk-cancel]')) {
      select(false);
    } else if (hit('[data-bulk-missing]')) {
      releases().filter((el) => !el.hidden && el.dataset.state !== 'queued' && el.dataset.state !== 'downloading')
        .forEach((el) => {
          const box = el.querySelector('.release__check');
          if (box) box.checked = true;
        });
      showSelection();
    } else if (hit('[data-editions]')) {
      const button = hit('[data-editions]');
      const id = button.dataset.editions;
      if (opened.has(id)) opened.delete(id); else opened.add(id);
      button.setAttribute('aria-expanded', String(opened.has(id)));
      apply();
    }
  });
  document.addEventListener('change', (event) => {
    if (event.target.matches('[data-disco-sort]')) set({ sort: event.target.value });
    else if (event.target.matches('.release__check')) showSelection();
  });
  document.addEventListener('input', (event) => {
    if (event.target.matches('[data-disco-filter]')) set({ filter: event.target.value });
  });
  document.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && event.target.matches('[data-disco-filter]')) event.preventDefault();
    if (event.key === 'Escape' && !document.querySelector('dialog[open]')) select(false);
  });

  // Selected and queued: the receipt under the list says so.
  document.body.addEventListener('htmx:afterRequest', (event) => {
    if (event.detail.elt && event.detail.elt.id === 'disco-form' && event.detail.successful) {
      document.querySelectorAll('.release:has(.release__check:checked)').forEach((el) => { el.dataset.state = 'queued'; });
      select(false);
      document.getElementById('disco-result').scrollIntoView({ block: 'center', behavior: 'smooth' });
    }
  });

  function start() {
    const page = root();
    if (!page || page.dataset.ready || !page.querySelector('.releases')) return;
    page.dataset.ready = 'true';
    const kinds = Array.from(page.querySelectorAll('[data-kind-choice]')).map((chip) => chip.dataset.kindChoice);
    if (artist !== page.dataset.disco) {
      artist = page.dataset.disco;
      state = { sort: 'new', filter: '', ...stored() };
    }
    if (!kinds.includes(state.kind)) state.kind = kinds[0];
    page.querySelector('[data-disco-sort]').value = state.sort;
    page.querySelector('[data-disco-filter]').value = state.filter;
    if (selecting) page.querySelectorAll('.release__check').forEach((box) => { box.checked = ticked.includes(box.value); });
    apply();
  }
  document.body.addEventListener('htmx:afterSettle', start);
  start();

  /* ── The album sheet ─────────────────────────────────────────────────────── */
  const sheet = document.getElementById('album-sheet');
  const body = document.getElementById('album-sheet-body');
  document.body.addEventListener('htmx:beforeRequest', (event) => {
    if (!sheet || event.detail.target !== body) return;
    // Not the album that was open before, while this one is fetched.
    sheet.dataset.album = event.detail.elt.dataset.album || '';
    body.innerHTML = '<p class="search-note" role="status"><span class="spinner"></span> Loading tracks…</p>';
  });
  ['htmx:responseError', 'htmx:sendError'].forEach((name) => {
    document.body.addEventListener(name, (event) => {
      if (sheet && event.detail.target === body) {
        body.innerHTML = '<p class="search-note" role="status">The track list could not be loaded. Close this and try again.</p>';
      }
    });
  });

  // Closing the list of artists in a genre.
  document.addEventListener('click', (event) => {
    if (event.target.closest('[data-genre-close]')) document.getElementById('genre-artists').replaceChildren();
  });
})();
