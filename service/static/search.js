/* ── The Find page's search bar ───────────────────────────────────────────────
 *
 * Results answer a pause in typing, Enter, and a paste. An empty bar shows what was
 * searched for lately, which is kept on this device only.
 *
 * Clear and Paste work in every search bar on the page (partials/search_field.html);
 * CSS decides which of the two is shown.
 */
(function () {
  'use strict';

  const form = document.getElementById('search-form');
  if (!form) return;
  const input = form.elements.q;
  const results = document.getElementById('acquire-results');

  /* ── Recent searches ─────────────────────────────────────────────────────── */
  const KEY = 'ar-recent-searches';
  const KEPT = 8;
  const list = document.getElementById('recent-list');
  const rowTemplate = document.getElementById('recent-row');

  function recent() {
    try {
      const saved = JSON.parse(localStorage.getItem(KEY) || '[]');
      return Array.isArray(saved) ? saved.filter((q) => typeof q === 'string' && q) : [];
    } catch (e) {
      return [];
    }
  }

  function keep(searches) {
    try { localStorage.setItem(KEY, JSON.stringify(searches)); } catch (e) {}
    renderRecent();
  }

  const same = (a) => (b) => a.toLowerCase() === b.toLowerCase();

  function remember(q) {
    if (q) keep([q, ...recent().filter((other) => !same(q)(other))].slice(0, KEPT));
  }

  function renderRecent() {
    const searches = recent();
    list.replaceChildren(...searches.map((q) => {
      const row = rowTemplate.content.cloneNode(true);
      row.querySelector('a').href = '/acquire?q=' + encodeURIComponent(q);
      row.querySelector('span').textContent = q;
      const remove = row.querySelector('[data-recent-remove]');
      remove.dataset.recentRemove = q;
      remove.setAttribute('aria-label', 'Remove ' + q);
      return row;
    }));
    document.getElementById('recent-empty').hidden = searches.length > 0;
    document.querySelector('[data-recent-clear]').hidden = !searches.length;
  }

  document.getElementById('recent-searches').addEventListener('click', (event) => {
    const remove = event.target.closest('[data-recent-remove]');
    if (remove) {
      const row = remove.closest('li');
      const at = Array.from(list.children).indexOf(row);
      keep(recent().filter((q) => q !== remove.dataset.recentRemove));
      // The button that had focus is gone; stay where it was in the list.
      const next = list.children[Math.min(at, list.children.length - 1)];
      if (next) next.querySelector('[data-recent-remove]').focus();
    } else if (event.target.closest('[data-recent-clear]')) {
      keep([]);
    }
  });

  /* ── Searching ───────────────────────────────────────────────────────────── */
  let shown = input.value.trim();   // the query the results below belong to
  let timer = 0;

  function showNothing() {
    htmx.trigger(form, 'htmx:abort');
    results.replaceChildren();
    shown = '';
    history.replaceState(history.state, '', '/acquire');
  }

  input.addEventListener('input', () => {
    clearTimeout(timer);
    const q = input.value.trim();
    if (!q) { showNothing(); return; }
    if (q === shown) return;
    timer = setTimeout(() => {
      shown = q;
      htmx.trigger(form, 'typed');
    }, 500);
  });

  // Capture: before htmx, which must not be asked to search for nothing.
  form.addEventListener('submit', (event) => {
    clearTimeout(timer);
    const q = input.value.trim();
    if (!q) {
      event.preventDefault();
      event.stopImmediatePropagation();
      input.focus();
      return;
    }
    shown = q;
    remember(q);
    // On a phone the keyboard covers the results.
    if (window.matchMedia('(pointer: coarse)').matches) input.blur();
  }, true);

  // Whatever was pasted is meant as it is; no need to wait for more typing.
  input.addEventListener('paste', () => setTimeout(() => {
    if (input.value.trim()) form.requestSubmit();
  }, 0));

  // Results come without Enter, so using them, or leaving them, also counts as a search.
  results.addEventListener('click', () => remember(shown));
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') remember(shown);
  });

  /* ── Clear and Paste ─────────────────────────────────────────────────────── */
  document.querySelectorAll('.search-field').forEach((field) => {
    const target = field.querySelector('input');
    field.querySelector('[data-field-clear]').addEventListener('click', () => {
      if (target === input) remember(shown);
      target.value = '';
      target.dispatchEvent(new Event('input', { bubbles: true }));
      target.focus();
    });

    const paste = field.querySelector('[data-field-paste]');
    const read = window.audioreapReadClipboard;
    if (!read) return;
    paste.hidden = false;
    paste.addEventListener('click', async () => {
      let text = '';
      try {
        text = String(await read() || '').trim().replace(/\s+/g, ' ').slice(0, 2000);
      } catch (e) {
        showStatus({ state: 'warning', message: 'The clipboard could not be read. Paste into the field instead.' });
        target.focus();
        return;
      }
      if (!text) {
        showStatus({ state: 'info', message: 'There is no text on the clipboard.' });
        return;
      }
      target.value = text;
      target.form.requestSubmit();
    });
  });

  // Back can bring this page out of memory, with a list that has since changed.
  window.addEventListener('pageshow', renderRecent);
  renderRecent();
})();
