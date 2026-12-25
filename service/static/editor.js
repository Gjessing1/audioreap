/* ── The track editor ─────────────────────────────────────────────────────────
 *
 * partials/track_sheet.html is the sheet, filled with partials/track_editor.html by the
 * pencil on a track's row. Here: opening and closing it, not losing what was typed,
 * filling in a recording from MusicBrainz, and the timing of the lyrics.
 */
(function () {
  'use strict';
  const on = window.audioreapPage();   // for what outlives the page, see pages.js

  const sheet = document.getElementById('track-sheet');
  if (!sheet) return;
  const body = document.getElementById('track-sheet-body');
  const save = sheet.querySelector('[data-editor-save]');
  let rowId = '';

  const note = (text, spinner) => {
    body.innerHTML = '<p class="search-note" role="status">' + (spinner ? '<span class="spinner"></span> ' : '') + text + '</p>';
  };

  /* ── Opening ───────────────────────────────────────────────────────────── */
  on(document.body, 'htmx:beforeRequest', (event) => {
    if (event.detail.target !== body) return;
    save.disabled = true;
    note('Loading…', true);
  });
  ['htmx:responseError', 'htmx:sendError'].forEach((name) => {
    on(document.body, name, (event) => {
      if (event.detail.target === body) note('The track could not be loaded. Close this and try again.');
    });
  });
  on(document.body, 'htmx:afterSwap', (event) => {
    if (event.detail.target !== body) return;
    const form = document.getElementById('track-editor');
    save.disabled = !form;
    rowId = form ? form.getAttribute('hx-target').slice(1) : '';
    sheet.scrollTop = 0;
  });

  // Save pressed in the moment before htmx knows the form would leave the page, and the edit
  // with it. Send it the way it was meant.
  body.addEventListener('submit', (event) => {
    if (event.defaultPrevented) return;
    event.preventDefault();
    htmx.process(event.target);
    htmx.trigger(event.target, 'submit');
  });

  /* ── Closing, with or without what was typed ───────────────────────────── */
  const edited = () => Array.from(sheet.querySelectorAll('[data-keep-edits]')).some((form) =>
    Array.from(form.elements).some((el) => el.name && el.type !== 'hidden' && 'defaultValue' in el && el.value !== el.defaultValue));

  sheet.addEventListener('cancel', (event) => {
    if (event.target !== sheet || !edited()) return;
    event.preventDefault();
    window.requestConfirmation({
      title: 'Leave without saving?', message: 'What you changed is not saved yet.',
      actionLabel: 'Leave', variant: 'danger',
    }).then((leave) => { if (leave) sheet.close(); });
  });
  sheet.addEventListener('close', () => {
    // Emptied, so that its player is gone too and the page's own is back.
    body.replaceChildren();
    save.disabled = true;
    if (currentId !== null) syncScrubber();
    // The pencil it was opened with has been replaced along with its row.
    if (document.activeElement !== document.body) return;
    const row = document.getElementById(rowId);
    const pencil = row && row.querySelector('button[data-sheet-open="track-sheet"]');
    if (pencil) pencil.focus({ preventScroll: true });
  });

  // Saved, or gone: the row says the rest. A save that failed is told beside the fields.
  on(document.body, 'htmx:afterRequest', (event) => {
    const { elt, successful, xhr } = event.detail;
    if (!successful || !sheet.open || !elt.matches('#track-editor, [data-editor-delete]')) return;
    if (xhr.getResponseHeader('X-Feedback-Level') === 'error') sheet.scrollTop = 0;
    else sheet.close();
  });

  /* ── A recording from MusicBrainz, into the fields ─────────────────────── */
  sheet.addEventListener('click', (event) => {
    const use = event.target.closest('[data-use-recording]');
    if (!use) return;
    const form = document.getElementById('track-editor');
    Object.entries(JSON.parse(use.dataset.useRecording)).forEach(([name, value]) => {
      if (value) form.elements[name].value = value;
    });
    sheet.scrollTop = 0;
    form.elements.title.focus({ preventScroll: true });
    window.showStatus({ message: 'Filled in. Save to keep it.' });
  });

  /* ── The timing of the lyrics ──────────────────────────────────────────────
   * The lines follow the page's one player, moved by what was chosen. Nothing is written
   * until Apply. */
  const audio = document.getElementById('audio-el');
  const TIME = /\[(\d{1,3}):(\d{2}(?:\.\d{1,3})?)\]/g;
  const WORD = /<\d{1,3}:\d{2}(?:\.\d{1,3})?>/g;

  function lines(text) {
    return text.split('\n').flatMap((raw) => {
      const words = raw.replace(TIME, '').replace(WORD, '').trim();
      return Array.from(raw.matchAll(TIME), (m) => ({ at: Number(m[1]) * 60 + Number(m[2]), words: words }));
    }).sort((a, b) => a.at - b.at);
  }

  function follow() {
    const sync = sheet.querySelector('[data-lyrics-sync][open]');
    if (!sync || sync.querySelector('[data-scrubber]').dataset.scrubber !== currentId) return;
    const all = lines(sync.closest('form').elements.lyrics.value);
    const offset = Number(sync.querySelector('[name=offset]').value);
    const now = all.filter((line) => line.at + offset <= audio.currentTime).length - 1;
    const show = (which, text) => {
      const el = sync.querySelector('[data-line="' + which + '"]');
      if (el.textContent !== text) el.textContent = text;
    };
    show('before', now > 0 ? all[now - 1].words : '');
    show('now', now >= 0 ? all[now].words || '♪' : '…');
    show('after', now + 1 < all.length ? all[now + 1].words : '');
  }
  // timeupdate comes four times a second, which is too late to judge a tenth by.
  let frame = 0;
  const tick = () => { follow(); frame = audio.paused || !sheet.open ? 0 : requestAnimationFrame(tick); };
  on(audio, 'play', () => { if (!frame && sheet.open) tick(); });
  on(audio, 'timeupdate', follow);

  sheet.addEventListener('click', (event) => {
    const nudge = event.target.closest('[data-nudge]');
    if (!nudge) return;
    const sync = nudge.closest('[data-lyrics-sync]');
    const field = sync.querySelector('[name=offset]');
    const by = Number(nudge.dataset.nudge);
    const total = by ? Math.round((Number(field.value) + by) * 10) / 10 : 0;
    field.value = total;
    sync.querySelector('[data-nudge-total]').textContent = (total > 0 ? '+' : '') + total.toFixed(1) + ' s';
    if (!total && document.activeElement.matches('[data-nudge="0"]')) sync.querySelector('[data-nudge="0.1"]').focus();
    sync.querySelectorAll('[value=offset], [data-nudge="0"]').forEach((button) => { button.disabled = !total; });
    follow();
  });
})();
