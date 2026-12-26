/* ── Jobs: the list, the selection, and one track's review ────────────────────
 *
 * The list (#job-list) refreshes itself and is replaced whole; the review
 * (#job-detail) sits outside it, so a refresh can never take away what somebody is
 * editing. On a wide screen the two are side by side and the first track opens by
 * itself; on a phone a review takes the screen (body.review-open) and Back returns.
 *
 * The address says what is shown: /jobs?view=…&origin=…&job=…. There are no keyboard
 * shortcuts for approving or rejecting, on purpose: they were pressed by mistake.
 */
(function () {
  'use strict';
  const on = window.audioreapPage();   // for what outlives the page, see pages.js

  const list = document.getElementById('job-list');
  const detail = document.getElementById('job-detail');
  if (!list || !detail) return;

  const wide = window.matchMedia('(min-width: 840px)');
  const queue = () => list.querySelector('.jobs-queue');
  const listQuery = () => (queue() ? queue().dataset.listQs : 'view=review');
  const rows = () => Array.from(list.querySelectorAll('[data-review-row]'));
  const rowOf = (id) => document.getElementById('job-' + id);

  let openId = null;       // the track in #job-detail
  let openIndex = 0;       // where it was in the list, for when its row has gone
  let pushed = false;      // this page added the history entry, so Back can leave it

  /* ── Edits not saved yet ────────────────────────────────────────────────────
   * Kept per track, and only the fields that differ, so going to the next track and
   * back (or reloading) loses nothing. Approving from the list sends them too.
   */
  const DRAFTS = 'ar-review-drafts';
  let drafts = {};
  try { drafts = JSON.parse(sessionStorage.getItem(DRAFTS) || '{}') || {}; } catch (e) { drafts = {}; }

  function saveDrafts() {
    try { sessionStorage.setItem(DRAFTS, JSON.stringify(drafts)); } catch (e) {}
    markEdited();
  }

  function dropDraft(id) {
    if (!drafts[id]) return;
    delete drafts[id];
    saveDrafts();
  }

  function markEdited() {
    rows().forEach((row) => row.toggleAttribute('data-edited', Boolean(drafts[row.dataset.jobId])));
    const flag = detail.querySelector('[data-review-edited]');
    if (flag) flag.hidden = !drafts[openId];
  }

  function fields() {
    const form = detail.querySelector('form.review-actions');
    return form ? Array.from(form.elements).filter((el) => el.matches('input[name]')) : [];
  }

  /* The review shows what will be saved, so it follows the editor. */
  function mirror(el) {
    detail.querySelectorAll('[data-mirror="' + el.name + '"]').forEach((target) => {
      const value = el.value.trim();
      target.textContent = value ? (target.dataset.mirrorPrefix || '') + value : (target.dataset.mirrorEmpty || '');
    });
    if (el.name === 'album') mirrorAlbum(el.value.trim());
  }

  /* "Add to album" and the album field are the same choice. Without the tick the field is
     empty, and the row still names the album that ticking it again brings back. */
  function mirrorAlbum(album) {
    const keep = detail.querySelector('[data-keep-album]');
    if (!keep) return;
    keep.checked = Boolean(album);
    if (!album) return;
    keep.dataset.keepAlbum = album;
    detail.querySelector('[data-album-name]').textContent = album;
    detail.querySelector('[data-album-row]').hidden = false;
  }

  function applyDraft() {
    const draft = drafts[openId];
    if (draft) {
      fields().forEach((el) => {
        if (!(el.name in draft)) return;
        el.value = draft[el.name];
        mirror(el);
      });
    }
    markEdited();
  }

  function setField(el, value) {
    el.value = value;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  }

  detail.addEventListener('input', (event) => {
    const el = event.target;
    if (!openId || !fields().includes(el)) return;
    const draft = drafts[openId] || {};
    if (el.value === el.defaultValue) delete draft[el.name];
    else draft[el.name] = el.value;
    if (Object.keys(draft).length) drafts[openId] = draft;
    else delete drafts[openId];
    mirror(el);
    saveDrafts();
  });

  detail.addEventListener('change', (event) => {
    const keep = event.target.closest('[data-keep-album]');
    if (!keep) return;
    const album = fields().find((el) => el.name === 'album');
    if (album) setField(album, keep.checked ? keep.dataset.keepAlbum : '');
  });

  /* Enter in the editor means "done", not "save this to the library". */
  detail.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || !fields().includes(event.target)) return;
    event.preventDefault();
    const sheet = event.target.closest('dialog');
    if (sheet) sheet.close();
  });

  /* ── Opening and closing a review ─────────────────────────────────────────── */
  function address(id) {
    return '/jobs?' + listQuery() + (id ? '&job=' + encodeURIComponent(id) : '');
  }

  /* `asked` is false for the track a wide screen opens by itself: that changes neither
     the address nor the focus, and a phone would not show it. */
  function openReview(id, options) {
    const { asked = true, history: remember = true } = options || {};
    if (asked && remember) {
      if (!wide.matches && !new URLSearchParams(location.search).get('job')) {
        history.pushState({}, '', address(id));
        pushed = true;
      } else {
        history.replaceState({}, '', address(id));
      }
    }
    leaveReview();
    openId = id;
    detail.setAttribute('aria-busy', 'true');
    if (asked) document.body.classList.add('review-open');
    if (asked && !wide.matches) detail.replaceChildren();
    markCurrent();
    htmx.ajax('GET', '/jobs/' + encodeURIComponent(id) + '/review-card', {
      source: detail, target: detail, swap: 'innerHTML',
    });
  }

  function closeReview(options) {
    const { history: remember = true } = options || {};
    leaveReview();
    openId = null;
    document.body.classList.remove('review-open');
    detail.removeAttribute('aria-busy');
    detail.replaceChildren();
    markCurrent();
    if (!remember || !new URLSearchParams(location.search).get('job')) return;
    if (pushed) { pushed = false; history.back(); }
    else history.replaceState({}, '', address(null));
  }

  function openFirst() {
    if (!wide.matches || openId || !queue() || queue().dataset.jobsView !== 'review') return;
    const first = rows()[0];
    if (first) openReview(first.dataset.jobId, { asked: false });
  }

  function markCurrent() {
    const all = rows();
    const index = all.findIndex((row) => row.dataset.jobId === openId);
    if (index >= 0) openIndex = index;
    all.forEach((row, i) => {
      const link = row.querySelector('[data-review-open]');
      if (i === index) link.setAttribute('aria-current', 'true');
      else link.removeAttribute('aria-current');
    });
    const position = detail.querySelector('[data-review-position]');
    // Where you are among the others, when there are others.
    if (position) position.textContent = all.length > 1 && index >= 0 ? (index + 1) + ' of ' + all.length : 'Review track';
    const steps = detail.querySelector('[data-review-steps]');
    if (steps) steps.hidden = !neighbour(-1) && !neighbour(1);
    detail.querySelectorAll('[data-review-step]').forEach((button) => {
      button.disabled = !neighbour(Number(button.dataset.reviewStep));
    });
  }

  /* A row that has left the list took its place with it, so the next one is there now. */
  function neighbour(step) {
    const all = rows();
    const index = all.findIndex((row) => row.dataset.jobId === openId);
    if (index >= 0) return all[index + step] || null;
    return all[step > 0 ? openIndex : openIndex - 1] || null;
  }

  detail.addEventListener('click', (event) => {
    const step = event.target.closest('[data-review-step]');
    if (step) {
      const row = neighbour(Number(step.dataset.reviewStep));
      if (row) openReview(row.dataset.jobId);
      return;
    }
    if (event.target.closest('[data-review-close]')) { closeReview(); openFirst(); return; }
    if (event.target.closest('[data-review-discard]')) {
      fields().forEach((el) => { if (el.value !== el.defaultValue) setField(el, el.defaultValue); });
      return;
    }
    const fill = event.target.closest('[data-fill]');
    if (fill) { setField(document.getElementById(fill.dataset.fill), fill.dataset.value); return; }
    const source = event.target.closest('[data-source-toggle]');
    if (source) {
      const panel = document.getElementById(source.getAttribute('aria-controls'));
      panel.hidden = !panel.hidden;
      source.setAttribute('aria-expanded', String(!panel.hidden));
    }
  });

  /* Sideways through the review goes to the next or the previous track. What moves
     sideways by itself, and the screen's edges (Android's Back), are left alone. */
  (function () {
    const EDGE = 28, FAR = 72;
    let start = null, dx = 0, sideways = null;
    const review = () => detail.querySelector('.review-detail');
    const settle = () => { const el = review(); if (el) el.style.transform = ''; };
    detail.addEventListener('touchstart', (event) => {
      start = null; dx = 0; sideways = null;
      const { clientX, clientY } = event.touches[0];
      if (event.touches.length > 1 || clientX < EDGE || clientX > window.innerWidth - EDGE) return;
      if (event.target.closest('input, select, textarea, dialog, .chip-row')) return;
      start = { x: clientX, y: clientY };
    }, { passive: true });
    detail.addEventListener('touchmove', (event) => {
      if (!start || sideways === false) return;
      dx = event.touches[0].clientX - start.x;
      const dy = event.touches[0].clientY - start.y;
      if (sideways === null) {
        if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return;
        sideways = Math.abs(dx) > Math.abs(dy) * 1.4;
        if (!sideways) return;
      }
      event.preventDefault();
      // With no track on that side it gives a little and comes back.
      const el = review();
      if (el) el.style.transform = 'translateX(' + (neighbour(dx < 0 ? 1 : -1) ? dx : dx / 5) + 'px)';
    }, { passive: false });
    detail.addEventListener('touchend', () => {
      if (!start || !sideways) return;
      start = null;
      const row = Math.abs(dx) >= FAR ? neighbour(dx < 0 ? 1 : -1) : null;
      if (row) openReview(row.dataset.jobId);
      else settle();
    });
    detail.addEventListener('touchcancel', () => { start = null; settle(); });
  })();

  /* Two quick steps can be answered out of order; only the last one asked for counts. */
  on(document.body, 'htmx:beforeSwap', (event) => {
    const info = event.detail;
    if (info.target !== detail) return;
    if (info.pathInfo.requestPath !== '/jobs/' + encodeURIComponent(openId) + '/review-card') info.shouldSwap = false;
  });

  let shown = null;
  on(document.body, 'htmx:afterSwap', (event) => {
    const config = event.detail.requestConfig || {};
    // Linking a recording fills in new details; edits to the old ones no longer apply.
    if (/\/mb-apply$/.test(config.path || '')) dropDraft(openId);
    const review = detail.firstElementChild;
    if (review === shown) return;
    const first = shown === null;
    shown = review;
    if (!review) return;
    detail.removeAttribute('aria-busy');
    applyDraft();
    markCurrent();
    if (document.body.classList.contains('review-open') && !first) review.focus({ preventScroll: true });
  });

  /* One decision per track: while one is on its way, the buttons wait for it. The
     arrows don't, because going on to the next track is no reason to hurry. */
  on(document.body, 'htmx:beforeRequest', (event) => {
    const { requestConfig, target } = event.detail;
    if (requestConfig.verb !== 'get' && target && target.id === 'review-' + openId) detail.dataset.settling = openId;
  });
  on(document.body, 'htmx:afterRequest', (event) => {
    const { requestConfig, target } = event.detail;
    if (requestConfig.verb === 'get' || !target) return;
    if (target.id === 'review-' + detail.dataset.settling) delete detail.dataset.settling;
    leaving.querySelectorAll('[id="' + target.id + '"]').forEach((review) => review.remove());
  });

  /* A review that is left before its answer came waits here, out of sight: htmx tells
     the page nothing about an element that has gone, and a save can still fail. */
  const leaving = document.createElement('div');
  leaving.hidden = true;
  detail.after(leaving);
  function leaveReview() {
    if (openId) window.audioreapStopPreview('staged:' + openId);
    if (detail.dataset.settling && detail.firstElementChild) leaving.append(detail.firstElementChild);
    delete detail.dataset.settling;
  }

  on(document.body, 'htmx:afterRequest', (event) => {
    if (event.detail.elt !== detail || event.detail.successful) return;
    detail.removeAttribute('aria-busy');
    window.showStatus({
      state: 'error', message: 'Could not open this track.',
      retry: () => { if (openId) openReview(openId, { history: false }); },
    });
  });

  /* Saved, rejected or sent back for another download: on to the next track. */
  on(document.body, 'reviewSettled', (event) => {
    const { jobId, openNext } = event.detail;
    const all = rows();
    const index = all.findIndex((row) => row.dataset.jobId === jobId);
    const next = all[index + 1] || all.find((row) => row.dataset.jobId !== jobId);
    dropDraft(jobId);
    selected.delete(jobId);
    const row = rowOf(jobId);
    if (row) row.remove();
    if (jobId !== openId) return;
    if (openNext && next) openReview(next.dataset.jobId, { asked: document.body.classList.contains('review-open') });
    else closeReview();
  });

  /* ── The list ─────────────────────────────────────────────────────────────── */
  function loadList(query, asked) {
    htmx.ajax('GET', '/jobs/list?' + query, {
      source: list, target: list, swap: 'innerHTML', headers: asked ? { 'X-Jobs-Asked': '1' } : {},
    });
  }

  /* Something in the list that a refresh would take away from the user. Checkboxes are
     not: what is selected is put back afterwards. */
  function listInUse() {
    const active = document.activeElement;
    return Boolean(list.querySelector('.source-card, .replacement-sources[open]') ||
      (active && list.contains(active) && active.matches('input:not([type="checkbox"]), textarea, select')));
  }

  /* The poll, as opposed to a list somebody asked for (goTo, refresh). */
  const isPoll = (event) => event.detail.target === list && event.detail.requestConfig.verb === 'get' &&
    !event.detail.requestConfig.headers['X-Jobs-Asked'];
  on(document.body, 'htmx:beforeRequest', (event) => {
    if (isPoll(event) && listInUse()) event.preventDefault();
  });

  /* The poll asks for the list that is showing. htmx keeps the address the element had when
     the poll was set up, whatever hx-get says by now, and that is another tab's. */
  on(document.body, 'htmx:configRequest', (event) => {
    const { elt, verb, headers } = event.detail;
    if (elt === list && verb === 'get' && !headers['X-Jobs-Asked']) event.detail.path = '/jobs/list?' + listQuery();
  });

  // A poll can start before the user does something and be answered after.
  on(document.body, 'htmx:beforeSwap', (event) => {
    if (isPoll(event) && listInUse()) event.detail.shouldSwap = false;
  });

  on(document.body, 'htmx:afterSwap', (event) => {
    if (event.detail.target !== list && !list.contains(event.detail.target)) return;
    list.dataset.ptrUrl = '/jobs/list?' + listQuery();   // pull-to-refresh, as the poll
    if (!queue()) return;
    markOrigin();
    markApproving();
    restoreSelection();
    markEdited();
    markCurrent();
    openFirst();
  });

  let regroup = null;
  on(document.body, 'jobsChanged', () => {
    if (regroup) return;
    regroup = setTimeout(() => {
      regroup = null;
      if (listInUse()) return;
      pollEvery('12s');
      loadList(listQuery());
    }, 400);
  });
  /* With nothing going on it asks less often. It never stops: what is asked for on another
     device has to turn up here too, and Refresh is behind the three dots. */
  function pollEvery(time) {
    if (list.getAttribute('hx-trigger') === 'every ' + time) return;
    list.setAttribute('hx-trigger', 'every ' + time);
    htmx.process(list);
  }
  on(document.body, 'stopJobPoll', () => pollEvery('60s'));
  on(document, 'visibilitychange', () => {
    if (!document.hidden && !listInUse()) loadList(listQuery());
  });

  function listAddress() {
    const params = new URLSearchParams(location.search);
    params.delete('job');
    return params.toString();
  }
  let shownFor = listAddress();   // what the list was loaded for; plain /jobs is the default view

  function goTo(query) {
    shownFor = query;
    if (openId) closeReview({ history: false });
    stopSelecting();
    htmx.trigger(list, 'htmx:abort');   // a poll on its way is for the list being left
    loadList(query, true);
  }

  on(document, 'click', (event) => {
    const link = event.target.closest('#job-list [data-jobs-link], [data-origin]');
    if (!link || event.metaKey || event.ctrlKey || event.shiftKey) return;
    event.preventDefault();
    const url = new URL(link.href);
    history.pushState({}, '', url.pathname + url.search);
    pushed = false;
    goTo(url.searchParams.toString());
  });

  /* The filter by source sits in the app bar, outside what a refresh replaces, so it is told
     what the list shows. */
  const origins = document.querySelector('[data-origin-menu]');
  function markOrigin() {
    const { jobsView, jobsOrigin } = queue().dataset;
    origins.hidden = !queue().hasAttribute('data-origins');
    origins.querySelectorAll('[data-origin]').forEach((link) => {
      const key = link.dataset.origin;
      link.href = '/jobs?view=' + jobsView + (key === 'all' ? '' : '&origin=' + key);
      if (key === jobsOrigin) link.setAttribute('aria-current', 'true');
      else link.removeAttribute('aria-current');
    });
  }

  document.querySelectorAll('[data-jobs-refresh]').forEach((button) => {
    button.addEventListener('click', () => loadList(listQuery(), true));
  });

  on(window, 'popstate', () => {
    const job = new URLSearchParams(location.search).get('job');
    const wanted = listAddress();
    pushed = false;
    document.querySelectorAll('dialog[open]').forEach((dialog) => dialog.close('cancel'));
    if (wanted !== shownFor && wanted !== listQuery()) goTo(wanted);
    if (job && job !== openId) openReview(job, { history: false });
    else if (!job && document.body.classList.contains('review-open')) {
      closeReview({ history: false });
      openFirst();
    }
  });

  /* ── Selecting ────────────────────────────────────────────────────────────────
   * Bulk actions exist only while tracks are being selected, which starts with a long
   * press or the Select button. What is selected outlives the list's refreshes.
   */
  const selected = new Set();
  const selecting = () => document.body.classList.contains('is-selecting');

  function startSelecting(row) {
    if (!list.querySelector('[data-selectable]')) return;
    document.body.classList.add('is-selecting');
    if (row) toggleRow(row, true);
    else refreshSelection();
  }

  /* True when there was something to stop, which is what Android's Back asks. */
  function stopSelecting() {
    if (!selecting()) return false;
    document.body.classList.remove('is-selecting');
    selected.clear();
    restoreSelection();
    return true;
  }
  window.audioreapStopSelecting = stopSelecting;

  function toggleRow(row, on) {
    const box = row.querySelector('.job-check');
    if (!box) return;
    box.checked = on === undefined ? !box.checked : on;
    if (box.checked) selected.add(box.value);
    else selected.delete(box.value);
    refreshSelection();
  }

  function restoreSelection() {
    const boxes = Array.from(list.querySelectorAll('.job-check'));
    boxes.forEach((box) => { box.checked = selected.has(box.value); });
    const present = new Set(boxes.map((box) => box.value));
    selected.forEach((id) => { if (!present.has(id)) selected.delete(id); });
    if (selecting() && !boxes.length) document.body.classList.remove('is-selecting');
    refreshSelection();
  }

  function refreshSelection() {
    const label = document.getElementById('batch-count-label');
    if (label) label.textContent = selected.size + ' selected';
    list.querySelectorAll('[data-requires-job-selection]').forEach((button) => { button.disabled = !selected.size; });
    list.querySelectorAll('[data-selectable]').forEach((row) => {
      row.classList.toggle('job-row--selected', selected.has(row.dataset.jobId));
    });
    list.querySelectorAll('[data-group]').forEach((group) => {
      const boxes = Array.from(group.querySelectorAll('.job-check'));
      const on = boxes.filter((box) => box.checked).length;
      const all = group.querySelector('[data-group-check]');
      if (!all) return;
      all.checked = on > 0 && on === boxes.length;
      all.indeterminate = on > 0 && on < boxes.length;
    });
  }

  list.addEventListener('change', (event) => {
    if (event.target.matches('.job-check')) toggleRow(event.target.closest('[data-selectable]'), event.target.checked);
    if (event.target.matches('[data-group-check]')) {
      event.target.closest('[data-group]').querySelectorAll('[data-selectable]')
        .forEach((row) => toggleRow(row, event.target.checked));
    }
  });

  document.querySelectorAll('[data-select-enter]').forEach((button) => {
    button.addEventListener('click', () => startSelecting());
  });
  list.addEventListener('click', (event) => {
    if (event.target.closest('[data-select-exit]')) stopSelecting();
    if (event.target.closest('[data-select-all]')) {
      list.querySelectorAll('[data-selectable]').forEach((row) => toggleRow(row, true));
    }
  });
  on(document, 'keydown', (event) => {
    if (event.key === 'Escape' && !document.querySelector('dialog[open]')) stopSelecting();
  });

  /* Long press. Android offers its own menu for a held link at about the same moment,
     which is why the menu event counts as one too. */
  const HOLD_MS = 450;
  let hold = null, heldRow = null, pointer = '';
  function endHold() { clearTimeout(hold); hold = null; }
  function held(row) {
    endHold();
    heldRow = row;   // the click that follows letting go must not open the track
    if (selecting()) return;
    startSelecting(row);
    if (navigator.vibrate) navigator.vibrate(15);
  }
  list.addEventListener('pointerdown', (event) => {
    pointer = event.pointerType;
    heldRow = null;
    const row = event.target.closest('[data-selectable]');
    if (!row || event.button !== 0 || event.target.closest('button, input')) return;
    const { clientX, clientY } = event;
    endHold();
    hold = setTimeout(() => held(row), HOLD_MS);
    const moved = (move) => {
      if (Math.hypot(move.clientX - clientX, move.clientY - clientY) > 8) done();
    };
    const done = () => {
      endHold();
      document.removeEventListener('pointermove', moved);
      document.removeEventListener('pointerup', done);
      document.removeEventListener('pointercancel', done);
    };
    document.addEventListener('pointermove', moved);
    document.addEventListener('pointerup', done);
    document.addEventListener('pointercancel', done);
  });
  list.addEventListener('contextmenu', (event) => {
    const row = event.target.closest('[data-selectable]');
    if (!row || pointer !== 'touch') return;
    event.preventDefault();
    if (heldRow !== row) held(row);
  });

  /* A tap on a row: select it while selecting, open its review otherwise. */
  list.addEventListener('click', (event) => {
    const row = event.target.closest('[data-selectable]');
    if (!row || event.target.closest('button, input')) return;
    const link = event.target.closest('[data-review-open]');
    if (heldRow === row) {
      heldRow = null;
      event.preventDefault();
    } else if (selecting()) {
      event.preventDefault();
      toggleRow(row);
    } else if (link && !event.metaKey && !event.ctrlKey && !event.shiftKey) {
      event.preventDefault();
      openReview(row.dataset.jobId);
    }
  });

  /* Approving from the list saves edits that were left in a review. */
  on(document.body, 'htmx:configRequest', (event) => {
    const { path, parameters, elt } = event.detail;
    if (path.startsWith('/jobs/batch-approve')) {
      const ids = parameters.getAll ? parameters.getAll('job_id') : [].concat(parameters.job_id || []);
      const edits = {};
      ids.forEach((id) => { if (drafts[id]) edits[id] = drafts[id]; });
      if (Object.keys(edits).length) parameters.edits = JSON.stringify(edits);
    } else if (elt.matches && elt.matches('[data-review-row]') && path.endsWith('/approve')) {
      Object.assign(parameters, drafts[elt.dataset.jobId] || {});
    }
  });
  /* Placing an album takes a while. Its rows say so at once and can't be pressed again, also
     when the list refreshes in between. */
  const approving = new Set();
  const markApproving = () => rows().forEach((row) => row.classList.toggle('is-approving', approving.has(row.dataset.jobId)));
  const isBatchApproval = (event) => event.detail.requestConfig.path.startsWith('/jobs/batch-approve');
  on(document.body, 'htmx:beforeRequest', (event) => {
    if (!isBatchApproval(event)) return;
    const { parameters } = event.detail.requestConfig;
    (parameters.getAll ? parameters.getAll('job_id') : [].concat(parameters.job_id || [])).forEach((id) => approving.add(id));
    markApproving();
  });
  on(document.body, 'htmx:afterRequest', (event) => {
    if (!isBatchApproval(event)) return;
    approving.clear();
    markApproving();
  });
  on(document.body, 'htmx:afterSwap', (event) => {
    const path = (event.detail.requestConfig || {}).path || '';
    if (!path.startsWith('/jobs/batch-approve') && !path.startsWith('/jobs/bulk-action')) return;
    // Whatever was asked for and has left the list is settled.
    Object.keys(drafts).forEach((id) => { if (!rowOf(id)) dropDraft(id); });
    if (openId && !rowOf(openId)) { closeReview(); openFirst(); }
    if (!list.querySelector('.jobs-batch-result--warning')) stopSelecting();
  });

  /* ── Swipe a row (touch): right approves, left rejects ────────────────────────
   * Only once the movement is clearly sideways; touch-action: pan-y leaves scrolling
   * to the browser. Approving saves the metadata as it stands, like opening the track
   * and pressing Save. Rejecting asks first.
   */
  (function () {
    if (!('ontouchstart' in window)) return;
    let row = null, startX = 0, startY = 0, dx = 0, decided = false, sideways = false;

    function badge(el, kind, label) {
      let found = el.querySelector('.swipe-badge--' + kind);
      if (!found) {
        found = document.createElement('span');
        found.className = 'swipe-badge swipe-badge--' + kind;
        found.textContent = label;
        el.appendChild(found);
      }
      return found;
    }
    function reset(el) {
      el.classList.remove('swipe-return', 'swipe-commit');
      el.style.transform = '';
      el.querySelectorAll('.swipe-badge').forEach((b) => b.remove());
    }
    const threshold = (el) => Math.max(72, Math.min(el.offsetWidth * 0.35, 150));

    list.addEventListener('touchstart', (event) => {
      row = null;
      if (selecting() || event.target.closest('button, input')) return;
      const found = event.target.closest('[data-review-row]');
      if (!found || found.dataset.swipeBusy) return;
      row = found;
      startX = event.touches[0].clientX;
      startY = event.touches[0].clientY;
      dx = 0; decided = false; sideways = false;
    }, { passive: true });

    list.addEventListener('touchmove', (event) => {
      if (!row || !row.isConnected || selecting()) return;
      dx = event.touches[0].clientX - startX;
      const dy = event.touches[0].clientY - startY;
      if (!decided) {
        if (Math.abs(dx) < 10 && Math.abs(dy) < 10) return;
        decided = true;
        sideways = Math.abs(dx) > Math.abs(dy) * 1.4;
      }
      if (!sideways) return;
      event.preventDefault();
      row.classList.remove('swipe-return');
      row.style.transform = 'translateX(' + dx + 'px)';
      const limit = threshold(row);
      badge(row, 'approve', 'Approve').style.opacity = dx > 0 ? Math.min(dx / limit, 1) : 0;
      badge(row, 'reject', 'Reject').style.opacity = dx < 0 ? Math.min(-dx / limit, 1) : 0;
    }, { passive: false });

    function commit(el, direction) {
      const id = el.dataset.jobId;
      el.dataset.swipeBusy = '1';
      el.classList.add('swipe-commit');
      el.style.transform = 'translateX(' + direction * el.offsetWidth + 'px)';
      const request = htmx.ajax('POST', '/jobs/' + id + (direction > 0 ? '/approve' : '/reject'),
        { source: el, target: el, swap: 'outerHTML' });
      const after = () => {
        if (el.isConnected) { delete el.dataset.swipeBusy; reset(el); return; }
        const now = rowOf(id);
        if (now && now.matches('[data-review-row]')) return;   // it failed, and says so
        dropDraft(id);
        if (openId === id) { closeReview(); openFirst(); }
      };
      if (request && request.then) request.then(after, after);
    }

    function end() {
      const el = row;
      row = null;
      if (!el || !el.isConnected || !decided || !sideways) return;
      if (Math.abs(dx) < threshold(el)) {
        el.classList.add('swipe-return');
        el.style.transform = '';
        setTimeout(() => { if (el.isConnected) reset(el); }, 220);
        return;
      }
      if (dx > 0) { commit(el, 1); return; }
      reset(el);
      window.requestConfirmation({
        opener: el,
        title: 'Reject this track?',
        message: 'The downloaded file goes to Trash. You can undo it.',
        actionLabel: 'Reject',
        variant: 'danger',
      }).then((confirmed) => { if (confirmed && el.isConnected) commit(el, -1); });
    }
    list.addEventListener('touchend', end);
    list.addEventListener('touchcancel', end);
  })();

  /* ── Start ────────────────────────────────────────────────────────────────── */
  on(wide, 'change', openFirst);
  markEdited();
  refreshSelection();
  if (detail.dataset.openJob) openReview(detail.dataset.openJob, { history: false });
  else openFirst();
})();
