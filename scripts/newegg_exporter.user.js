// ==UserScript==
// @name         Newegg Product Exporter
// @namespace    pcparts-deal-finder
// @version      2.0
// @description  Collect Newegg search/category results across pages and export one CSV
// @match        https://www.newegg.com/*
// @grant        none
// @run-at       document-idle
// @noframes
// ==/UserScript==

(function () {
  'use strict';

  const BATCH_KEY = 'newegg_exporter_batch_v2';
  const AUTO_KEY = 'newegg_exporter_auto_v2';
  const HEADER = ['Name', 'Price', 'Rating', 'Promo', 'Link'];
  const PAGE_DELAY_MS = 2500;
  const LOAD_DELAY_MS = 1200;
  const MAX_PAGES_DEFAULT = 10;

  let navTimer = null;
  let toastTimer = null;

  // ---------- storage ----------

  function read(key, fallback) {
    try {
      const raw = localStorage.getItem(key);
      return raw ? JSON.parse(raw) : fallback;
    } catch (e) {
      return fallback;
    }
  }

  function write(key, value) {
    try {
      localStorage.setItem(key, JSON.stringify(value));
    } catch (e) {
      // Storage can be unavailable in private mode; keep the session usable.
    }
  }

  function loadBatch() {
    const batch = read(BATCH_KEY, null);
    if (!batch || !Array.isArray(batch.rows)) {
      return { id: Date.now().toString(36), slug: '', rows: [], pages: [] };
    }
    return batch;
  }

  function saveBatch(batch) {
    write(BATCH_KEY, batch);
  }

  function loadAuto() {
    const auto = read(AUTO_KEY, null);
    return auto && auto.active ? auto : null;
  }

  function saveAuto(auto) {
    write(AUTO_KEY, auto);
  }

  function clearBatch() {
    try {
      localStorage.removeItem(BATCH_KEY);
      localStorage.removeItem(AUTO_KEY);
    } catch (e) {
      // ignore
    }
  }

  // ---------- helpers ----------

  function csvEscape(value) {
    return '"' + String(value == null ? '' : value).replace(/"/g, '""').replace(/\s+/g, ' ').trim() + '"';
  }

  function text(el) {
    return el ? el.textContent.replace(/\s+/g, ' ').trim() : '';
  }

  function slugify(value) {
    return String(value || '')
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 50) || 'newegg';
  }

  function pageSlug() {
    const h1 = document.querySelector('h1');
    let raw = h1 ? text(h1) : '';
    if (!raw || /search results|product results/i.test(raw)) {
      const params = new URLSearchParams(location.search);
      raw = params.get('d') || params.get('Keyword') || params.get('N') || '';
    }
    if (!raw) {
      const parts = location.pathname.split('/').filter(Boolean);
      raw = parts[parts.length - 1] || document.title;
    }
    raw = raw.replace(/\s*[-|]\s*Newegg.*$/i, '').replace(/\s*-\s*Newegg\.com.*$/i, '');
    return slugify(raw);
  }

  function canonical(url) {
    try {
      const parsed = new URL(url, location.href);
      parsed.hash = '';
      ['utm_source', 'utm_medium', 'utm_campaign', 'utm_content', 'utm_term',
       'cm_sp', 'nm_mc', 'source', 'ICID', 'cjdata'].forEach(p => parsed.searchParams.delete(p));
      return parsed.toString();
    } catch (e) {
      return url || '';
    }
  }

  function toast(message, ms) {
    let el = document.getElementById('nxe-toast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'nxe-toast';
      el.style.cssText = 'position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:2147483647;background:#111827;color:#fff;padding:10px 16px;border-radius:8px;font:13px/1.4 system-ui,sans-serif;box-shadow:0 8px 24px rgba(0,0,0,.35);max-width:440px;text-align:center;';
      document.body.appendChild(el);
    }
    el.textContent = message;
    el.style.display = 'block';
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.style.display = 'none'; }, ms || 2400);
  }

  function downloadCSV(filename, rows) {
    const csv = rows.map(r => r.map(csvEscape).join(',')).join('\r\n');
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
  }

  // ---------- scraping ----------

  function scrapeRows() {
    const cells = Array.from(document.querySelectorAll('.item-cell, .item-container, [class*="item-cell"]'));
    const rows = [];
    const seen = new Set();

    for (const cell of cells) {
      const titleEl = cell.querySelector('.item-title, a.item-title, [class*="item-title"]');
      const name = text(titleEl);
      if (!name) continue;

      const priceText = text(cell.querySelector('.price-current, [class*="price-current"]'));
      const priceMatch = priceText.match(/\d[\d,]*\.\d{2}/);
      const price = priceMatch ? priceMatch[0].replace(/,/g, '') : priceText.replace(/[^0-9.]/g, '');
      const rating = text(cell.querySelector('.item-rating, [class*="item-rating"]'));
      const promo = text(cell.querySelector('.item-promo, [class*="item-promo"]'));
      const href = titleEl && titleEl.href
        ? titleEl.href
        : (cell.querySelector('a[href]') || {}).href || '';
      const link = canonical(href);
      const key = link || (name + '|' + price);
      if (seen.has(key)) continue;
      seen.add(key);
      rows.push([name, price, rating, promo, link]);
    }
    return rows;
  }

  function collectPage(silent) {
    const batch = loadBatch();
    const pageRows = scrapeRows();
    if (!pageRows.length) {
      if (!silent) toast('No products found on this page.');
      return { found: 0, added: 0, total: batch.rows.length };
    }

    const slug = pageSlug();
    if (!batch.rows.length) {
      batch.slug = slug;
    } else if (batch.slug && batch.slug !== slug && !silent) {
      if (confirm(`Start a new batch for "${slug}"? The current batch is "${batch.slug}" with ${batch.rows.length} rows.`)) {
        batch.id = Date.now().toString(36);
        batch.rows = [];
        batch.pages = [];
        batch.slug = slug;
      }
    }
    if (!batch.slug) batch.slug = slug;

    const existing = new Set(batch.rows.map(r => r[4] || (r[0] + '|' + r[1])));
    let added = 0;
    for (const row of pageRows) {
      const key = row[4] || (row[0] + '|' + row[1]);
      if (existing.has(key)) continue;
      existing.add(key);
      batch.rows.push(row);
      added += 1;
    }

    const pageUrl = canonical(location.href);
    if (!batch.pages.includes(pageUrl)) batch.pages.push(pageUrl);
    saveBatch(batch);
    updateStatus();
    if (!silent) toast(`Collected ${added} new row(s); ${batch.rows.length} total.`);
    return { found: pageRows.length, added, total: batch.rows.length };
  }

  function downloadBatch() {
    const batch = loadBatch();
    if (!batch.rows.length) {
      toast('No rows collected yet.');
      return;
    }
    const stamp = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, '');
    const slug = batch.slug || pageSlug();
    const filename = `newegg_${slug}_${stamp}_${batch.rows.length}rows.csv`;
    downloadCSV(filename, [HEADER, ...batch.rows]);
    toast(`Downloaded ${filename}`, 3600);
  }

  // ---------- pagination ----------

  function isNextLink(a) {
    const label = (a.textContent || '').trim().toLowerCase();
    const aria = (a.getAttribute('aria-label') || '').trim().toLowerCase();
    const title = (a.getAttribute('title') || '').trim().toLowerCase();
    const cls = String(a.className || '').toLowerCase();
    if (cls.includes('paginator-next') || cls.includes('pagination-next')) return true;
    if (['next', '>', '›', '»', 'next page', 'next ›', 'next »'].includes(label)) return true;
    if (['next', 'next page', 'go to next page'].includes(aria)) return true;
    if (['next', 'next page'].includes(title)) return true;
    return false;
  }

  function findNextPage() {
    const head = document.querySelector('link[rel="next"]');
    if (head && head.href) return head.href;

    const pager = document.querySelector('.list-tool-pagination, .paginator, [class*="pagination"], [class*="pager"]');
    const scope = pager || document;
    const found = Array.from(scope.querySelectorAll('a[href]')).find(isNextLink);
    if (found && found.href && !/^javascript:/i.test(found.href)) return found.href;
    return null;
  }

  function advanceAuto() {
    const auto = loadAuto();
    if (!auto) return;

    const batch = loadBatch();
    const maxPages = Math.max(1, Number(auto.maxPages) || MAX_PAGES_DEFAULT);
    if (batch.pages.length >= maxPages) {
      finishAuto(`Reached the ${maxPages}-page limit.`);
      return;
    }

    const next = findNextPage();
    if (!next) {
      finishAuto('No next page found.');
      return;
    }

    const nextUrl = canonical(next);
    const visited = Array.isArray(auto.visited) ? auto.visited : [];
    if (visited.includes(nextUrl)) {
      finishAuto('Next page was already visited.');
      return;
    }
    visited.push(nextUrl);
    auto.visited = visited;
    saveAuto(auto);

    toast(`Moving to next page in ${Math.round(PAGE_DELAY_MS / 1000)}s...`);
    clearTimeout(navTimer);
    navTimer = setTimeout(() => { location.assign(next); }, PAGE_DELAY_MS);
  }

  function finishAuto(reason) {
    const auto = read(AUTO_KEY, null);
    if (auto) {
      auto.active = false;
      saveAuto(auto);
    }
    clearTimeout(navTimer);
    updateStatus();

    const batch = loadBatch();
    if (batch.rows.length) {
      downloadBatch();
      toast(`Finished: ${reason} ${batch.rows.length} rows exported.`, 5200);
    } else {
      toast(`Finished: ${reason} No rows collected.`, 4200);
    }
  }

  function stopAuto() {
    const auto = read(AUTO_KEY, null);
    if (auto) {
      auto.active = false;
      saveAuto(auto);
    }
    clearTimeout(navTimer);
    updateStatus();
    toast('Auto-collect stopped. Collected rows are kept.');
  }

  function startAuto() {
    if (!scrapeRows().length) {
      toast('No products found on this page.');
      return;
    }

    const answer = window.prompt('Maximum pages to collect (including this one):', String(MAX_PAGES_DEFAULT));
    if (answer === null) return;
    const maxPages = Math.max(1, parseInt(answer, 10) || MAX_PAGES_DEFAULT);

    const batch = loadBatch();
    const slug = pageSlug();
    if (batch.rows.length && batch.slug && batch.slug !== slug) {
      if (!confirm(`Clear the existing "${batch.slug}" batch (${batch.rows.length} rows) and start "${slug}"?`)) return;
      batch.rows = [];
      batch.pages = [];
      batch.id = Date.now().toString(36);
      batch.slug = slug;
      saveBatch(batch);
    }

    saveAuto({ active: true, maxPages, visited: [canonical(location.href)] });
    updateStatus();

    const result = collectPage(true);
    if (!result.found) {
      finishAuto('No products found.');
      return;
    }
    advanceAuto();
  }

  // ---------- UI ----------

  function updateStatus() {
    const batch = loadBatch();
    const auto = loadAuto();
    const status = document.getElementById('nxe-status');
    if (status) {
      status.textContent = `${batch.rows.length} rows · ${batch.pages.length} page(s)${auto ? ' · auto' : ''}`;
    }
    const stop = document.getElementById('nxe-stop');
    if (stop) stop.style.display = auto ? '' : 'none';
  }

  function buildPanel() {
    if (document.getElementById('nxe-panel')) return;

    const style = document.createElement('style');
    style.textContent = `
      #nxe-panel { position: fixed; right: 16px; bottom: 16px; z-index: 2147483647; width: 238px;
        background: #111827; color: #f9fafb; border: 1px solid #374151; border-radius: 10px;
        padding: 12px; font: 13px/1.35 system-ui, -apple-system, Segoe UI, sans-serif;
        box-shadow: 0 10px 30px rgba(0,0,0,.35); }
      #nxe-panel h3 { margin: 0 0 2px; font-size: 13px; font-weight: 700; color: #fff; }
      #nxe-panel .nxe-sub { color: #9ca3af; font-size: 11px; margin-bottom: 8px; }
      #nxe-panel .nxe-status { color: #fbbf24; font-size: 12px; margin-bottom: 8px; }
      #nxe-panel button { width: 100%; margin: 0 0 6px; padding: 7px 9px; border: 0; border-radius: 6px;
        font: inherit; font-weight: 600; cursor: pointer; }
      #nxe-panel button:hover { filter: brightness(1.08); }
      #nxe-collect { background: #374151; color: #fff; }
      #nxe-all { background: #f7981d; color: #111; }
      #nxe-download { background: #2563eb; color: #fff; }
      #nxe-stop { background: #b91c1c; color: #fff; }
      #nxe-clear { background: transparent; color: #9ca3af; box-shadow: inset 0 0 0 1px #4b5563; }
    `;
    document.head.appendChild(style);

    const panel = document.createElement('div');
    panel.id = 'nxe-panel';
    panel.innerHTML = `
      <h3>Newegg CSV</h3>
      <div class="nxe-sub">Collect pages, then download one CSV</div>
      <div class="nxe-status" id="nxe-status">0 rows · 0 page(s)</div>
      <button id="nxe-collect" type="button">Collect this page</button>
      <button id="nxe-all" type="button">Collect all pages</button>
      <button id="nxe-download" type="button">Download CSV</button>
      <button id="nxe-stop" type="button" style="display:none">Stop auto-collect</button>
      <button id="nxe-clear" type="button">Clear batch</button>
    `;
    document.body.appendChild(panel);

    document.getElementById('nxe-collect').onclick = () => collectPage(false);
    document.getElementById('nxe-all').onclick = startAuto;
    document.getElementById('nxe-download').onclick = downloadBatch;
    document.getElementById('nxe-stop').onclick = stopAuto;
    document.getElementById('nxe-clear').onclick = () => {
      if (!confirm('Clear all collected rows?')) return;
      clearBatch();
      clearTimeout(navTimer);
      updateStatus();
      toast('Batch cleared.');
    };
  }

  // ---------- boot ----------

  buildPanel();
  updateStatus();

  const auto = loadAuto();
  if (auto) {
    setTimeout(() => {
      const before = loadBatch();
      const pageUrl = canonical(location.href);
      const alreadyCollected = before.pages.includes(pageUrl);
      const result = collectPage(true);
      if (!result.found) {
        finishAuto('No products found on this page.');
      } else if (alreadyCollected && result.added === 0) {
        finishAuto('This page was already collected.');
      } else {
        advanceAuto();
      }
    }, LOAD_DELAY_MS);
  }
})();
