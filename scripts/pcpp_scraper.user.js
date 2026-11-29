// ==UserScript==
// @name         PCPartPicker Product Exporter
// @namespace    pcparts-deal-finder
// @version      2.1
// @description  Collect PCPartPicker product tables across pages and export one CSV
// @match        https://pcpartpicker.com/products/*
// @grant        none
// @run-at       document-idle
// @noframes
// ==/UserScript==

(function () {
  'use strict';

  const BATCH_KEY = 'pcpp_exporter_batch_v2';
  const MAX_PAGES_DEFAULT = 10;

  let autoRunning = false;
  let stopRequested = false;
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
      // ignore storage failures
    }
  }

  function cleanLegacyCell(value, header) {
    let textValue = String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
    const label = String(header || '').trim();
    if (label && textValue.toLowerCase().startsWith(label.toLowerCase())) {
      textValue = textValue.slice(label.length).trim();
    }
    if (/^name$/i.test(label)) {
      textValue = textValue.replace(/\s*\(\d[\d,]*\)\s*$/, '').trim();
    }
    if (/^rating$/i.test(label)) {
      textValue = textValue.replace(/[()]/g, '').trim();
    }
    if (/^price$/i.test(label)) {
      const match = textValue.match(/\$?\s*[\d,]+\.\d{2}/);
      if (match) textValue = match[0].replace(/\s+/g, '');
    }
    return textValue;
  }

  function migrateBatch(batch) {
    if (!Array.isArray(batch.headers) || !batch.headers.some(header => !String(header || '').trim())) {
      return batch;
    }
    const keep = batch.headers
      .map((header, index) => ({ header: String(header || '').trim(), index }))
      .filter(item => item.header);
    const headers = keep.map(item => item.header);
    const rows = [];
    const seen = new Set();
    for (const oldRow of batch.rows) {
      const row = keep.map(item => cleanLegacyCell(oldRow[item.index], item.header));
      if (!row.some(Boolean)) continue;
      const key = (row[0] || '').toLowerCase();
      if (key && seen.has(key)) continue;
      if (key) seen.add(key);
      rows.push(row);
    }
    batch.headers = headers;
    batch.rows = rows;
    return batch;
  }

  function loadBatch() {
    const batch = read(BATCH_KEY, null);
    if (!batch || !Array.isArray(batch.rows) || !Array.isArray(batch.headers)) {
      return { id: Date.now().toString(36), slug: '', headers: [], rows: [], pages: [] };
    }
    if (batch.headers.some(header => !String(header || '').trim())) {
      migrateBatch(batch);
      write(BATCH_KEY, batch);
    }
    return batch;
  }

  function saveBatch(batch) {
    write(BATCH_KEY, batch);
  }

  function clearBatch() {
    try {
      localStorage.removeItem(BATCH_KEY);
    } catch (e) {
      // ignore
    }
  }

  // ---------- helpers ----------

  function csvEscape(value) {
    return '"' + String(value == null ? '' : value).replace(/"/g, '""').replace(/\s+/g, ' ').trim() + '"';
  }

  function text(element) {
    return element
      ? element.textContent.replace(/\s+/g, ' ').replace(/[▲▼↑↓]/g, '').trim()
      : '';
  }

  function slugify(value) {
    return String(value || '')
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 50) || 'pcpartpicker';
  }

  function pageSlug() {
    const match = location.pathname.match(/\/products\/([^/]+)/i);
    const raw = match ? match[1] : document.title.replace(/\s*[-|]\s*PCPartPicker.*$/i, '');
    return slugify(decodeURIComponent(raw));
  }

  function canonical(url) {
    try {
      const parsed = new URL(url, location.href);
      parsed.hash = '';
      return parsed.toString();
    } catch (e) {
      return url || '';
    }
  }

  function toast(message, ms) {
    let element = document.getElementById('pcpp-toast');
    if (!element) {
      element = document.createElement('div');
      element.id = 'pcpp-toast';
      element.style.cssText = 'position:fixed;left:50%;bottom:24px;transform:translateX(-50%);z-index:2147483647;background:#111827;color:#fff;padding:10px 16px;border-radius:8px;font:13px/1.4 system-ui,sans-serif;box-shadow:0 8px 24px rgba(0,0,0,.35);max-width:440px;text-align:center;';
      document.body.appendChild(element);
    }
    element.textContent = message;
    element.style.display = 'block';
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { element.style.display = 'none'; }, ms || 2400);
  }

  function downloadCSV(filename, rows) {
    const csv = rows.map(row => row.map(csvEscape).join(',')).join('\r\n');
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

  // ---------- table scraping ----------

  function largestTable() {
    const tables = Array.from(document.querySelectorAll('table'));
    if (!tables.length) return null;
    return tables.reduce((a, b) =>
      a.querySelectorAll('tr').length >= b.querySelectorAll('tr').length ? a : b);
  }

  function cleanHeader(element) {
    return text(element).replace(/[▲▼↑↓]/g, '').trim();
  }

  function cellText(cell, header) {
    const clone = cell.cloneNode(true);
    clone.querySelectorAll('button, .specLabel, svg, .div__checkbox, input, .td__imageWrapper, .td__image, .td__rating, .product--rating, .td__add')
      .forEach(element => element.remove());

    let value = (clone.textContent || '').replace(/\s+/g, ' ').trim();
    if (/^price$/i.test(header)) {
      const match = value.match(/\$?\s*[\d,]+\.\d{2}/);
      value = match ? match[0].replace(/\s+/g, '') : '';
    }
    if (/^rating$/i.test(header)) {
      value = value.replace(/[()]/g, '').trim();
    }
    if (/^name$/i.test(header)) {
      value = value.replace(/\s*\(\d[\d,]*\)\s*$/, '').trim();
    }
    return value;
  }

  function tableInfo() {
    const table = largestTable();
    if (!table) return null;
    const own = selector => Array.from(table.querySelectorAll(selector))
      .filter(element => element.closest('table') === table);

    let headerCells = own('thead th, thead td');
    let bodyRows = own('tbody tr');
    let rawHeaders = headerCells.map(cleanHeader);

    if (!rawHeaders.length) {
      const first = own('tr')[0];
      if (first) {
        rawHeaders = Array.from(first.querySelectorAll('th, td')).map(cleanHeader);
        bodyRows = bodyRows.filter(row => row !== first);
      }
    }

    const keep = rawHeaders
      .map((header, index) => ({ header, index }))
      .filter(item => item.header);
    const headers = keep.map(item => item.header);
    const rows = [];

    for (const row of bodyRows) {
      const cells = Array.from(row.querySelectorAll('td'));
      if (!cells.length) continue;
      const values = keep.map(item => cellText(cells[item.index], item.header));
      if (values.some(Boolean)) rows.push(values);
    }
    return { headers, rows };
  }

  function rowKey(headers, row) {
    const nameIndex = headers.findIndex(header => /^name$/i.test(header));
    return nameIndex >= 0 ? (row[nameIndex] || '').toLowerCase() : row.join('|');
  }

  function firstRowName() {
    const table = largestTable();
    if (!table) return '';
    const row = table.querySelector('tbody tr');
    if (!row) return '';
    return text(row.querySelector('td p')) || text(row.querySelectorAll('td')[1]) || '';
  }

  // ---------- collection ----------

  function collectPage(silent) {
    const info = tableInfo();
    const batch = loadBatch();
    if (!info || !info.rows.length) {
      if (!silent) toast('No product table found on this page.');
      return { found: 0, added: 0, total: batch.rows.length };
    }

    const slug = pageSlug();
    if (!batch.rows.length) {
      batch.slug = slug;
    } else if (batch.slug && batch.slug !== slug && !silent) {
      if (confirm(`Start a new batch for "${slug}"? The current batch is "${batch.slug}" with ${batch.rows.length} rows.`)) {
        batch.id = Date.now().toString(36);
        batch.headers = [];
        batch.rows = [];
        batch.pages = [];
        batch.slug = slug;
      }
    }
    if (!batch.slug) batch.slug = slug;

    if (!batch.headers.length) batch.headers = info.headers.slice();
    const indexes = batch.headers.map(header => info.headers.indexOf(header));
    const existing = new Set(batch.rows.map(row => rowKey(batch.headers, row)));
    let added = 0;

    for (const cells of info.rows) {
      const row = indexes.map(index => index >= 0 ? (cells[index] || '') : '');
      const key = rowKey(batch.headers, row);
      if (!key || existing.has(key)) continue;
      existing.add(key);
      batch.rows.push(row);
      added += 1;
    }

    const pageUrl = canonical(location.href);
    if (!batch.pages.includes(pageUrl)) batch.pages.push(pageUrl);
    saveBatch(batch);
    updateStatus();
    if (!silent) toast(`Collected ${added} new row(s); ${batch.rows.length} total.`);
    return { found: info.rows.length, added, total: batch.rows.length };
  }

  function downloadBatch() {
    const batch = loadBatch();
    if (!batch.rows.length) {
      toast('No rows collected yet.');
      return;
    }
    const stamp = new Date().toISOString().slice(0, 19).replace(/[-:T]/g, '');
    const slug = batch.slug || pageSlug();
    const filename = `pcpartpicker_${slug}_${stamp}_${batch.rows.length}rows.csv`;
    downloadCSV(filename, [batch.headers, ...batch.rows]);
    toast(`Downloaded ${filename}`, 3600);
  }

  // ---------- hash pagination ----------

  function currentPageNumber() {
    const match = location.hash.match(/page=(\d+)/i);
    if (match) return parseInt(match[1], 10);
    const current = document.querySelector('.pagination--current');
    if (current) {
      const number = parseInt(text(current), 10);
      if (!Number.isNaN(number)) return number;
    }
    return 1;
  }

  function lastPageNumber() {
    let maximum = currentPageNumber();
    for (const anchor of document.querySelectorAll('a[href*="#page="]')) {
      const match = anchor.href.match(/#page=(\d+)/i);
      if (match) maximum = Math.max(maximum, parseInt(match[1], 10));
    }
    return maximum;
  }

  async function goToPage(page) {
    const before = firstRowName();
    if (currentPageNumber() === page) return true;
    location.hash = `#page=${page}`;
    const start = Date.now();
    while (Date.now() - start < 15000) {
      if (stopRequested) return false;
      await new Promise(resolve => setTimeout(resolve, 250));
      const name = firstRowName();
      if (name && name !== before) {
        await new Promise(resolve => setTimeout(resolve, 350));
        return true;
      }
      // Past the last populated page the table renders empty.
      if (!name && Date.now() - start > 2000) {
        return true;
      }
    }
    return false;
  }

  async function startAuto() {
    if (autoRunning) return;
    if (!tableInfo()) {
      toast('No product table found on this page.');
      return;
    }

    const startPage = currentPageNumber();
    const lastPage = lastPageNumber();
    const defaultPages = Math.max(1, Math.min(50, lastPage - startPage + 1));
    const answer = window.prompt('Maximum pages to collect (including this one):', String(defaultPages || MAX_PAGES_DEFAULT));
    if (answer === null) return;
    const maxPages = Math.max(1, parseInt(answer, 10) || defaultPages || MAX_PAGES_DEFAULT);

    const batch = loadBatch();
    const slug = pageSlug();
    if (batch.rows.length && batch.slug && batch.slug !== slug) {
      if (!confirm(`Clear the existing "${batch.slug}" batch (${batch.rows.length} rows) and start "${slug}"?`)) return;
      batch.headers = [];
      batch.rows = [];
      batch.pages = [];
      batch.id = Date.now().toString(36);
      batch.slug = slug;
      saveBatch(batch);
    }

    autoRunning = true;
    stopRequested = false;
    updateStatus();

    let page = startPage;
    let collected = 0;
    let stopped = false;

    try {
      while (!stopRequested && collected < maxPages && page <= lastPage) {
        const result = collectPage(true);
        if (!result.found) {
          toast('No products found; stopping.');
          break;
        }
        collected += 1;
        if (stopRequested || collected >= maxPages || page >= lastPage) break;

        const nextPage = page + 1;
        toast(`Loading page ${nextPage}...`, 900);
        const changed = await goToPage(nextPage);
        if (!changed) {
          toast(`Could not load page ${nextPage}; stopping.`);
          break;
        }
        page = nextPage;
      }
    } finally {
      stopped = stopRequested;
      autoRunning = false;
      stopRequested = false;
      updateStatus();
    }

    const finalBatch = loadBatch();
    if (stopped) {
      toast(`Auto-collect stopped. ${finalBatch.rows.length} rows kept; click Download CSV.`, 5200);
    } else {
      if (finalBatch.rows.length) downloadBatch();
      toast(`Auto-collect finished: ${finalBatch.rows.length} rows.`, 5200);
    }
  }

  function stopAuto() {
    stopRequested = true;
    updateStatus();
    toast('Stopping after the current page...');
  }

  // ---------- UI ----------

  function updateStatus() {
    const batch = loadBatch();
    const status = document.getElementById('pcpp-status');
    if (status) {
      status.textContent = `${batch.rows.length} rows · ${batch.pages.length} page(s)${autoRunning ? ' · auto' : ''}`;
    }
    const stop = document.getElementById('pcpp-stop');
    if (stop) stop.style.display = autoRunning ? '' : 'none';
  }

  function buildPanel() {
    if (document.getElementById('pcpp-panel')) return;

    const style = document.createElement('style');
    style.textContent = `
      #pcpp-panel { position: fixed; right: 16px; bottom: 16px; z-index: 2147483647; width: 238px;
        background: #111827; color: #f9fafb; border: 1px solid #374151; border-radius: 10px;
        padding: 12px; font: 13px/1.35 system-ui, -apple-system, Segoe UI, sans-serif;
        box-shadow: 0 10px 30px rgba(0,0,0,.35); }
      #pcpp-panel h3 { margin: 0 0 2px; font-size: 13px; font-weight: 700; color: #fff; }
      #pcpp-panel .pcpp-sub { color: #9ca3af; font-size: 11px; margin-bottom: 8px; }
      #pcpp-panel .pcpp-status { color: #fbbf24; font-size: 12px; margin-bottom: 8px; }
      #pcpp-panel button { width: 100%; margin: 0 0 6px; padding: 7px 9px; border: 0; border-radius: 6px;
        font: inherit; font-weight: 600; cursor: pointer; }
      #pcpp-panel button:hover { filter: brightness(1.08); }
      #pcpp-collect { background: #374151; color: #fff; }
      #pcpp-all { background: #2563eb; color: #fff; }
      #pcpp-download { background: #16a34a; color: #fff; }
      #pcpp-stop { background: #b91c1c; color: #fff; }
      #pcpp-clear { background: transparent; color: #9ca3af; box-shadow: inset 0 0 0 1px #4b5563; }
    `;
    document.head.appendChild(style);

    const panel = document.createElement('div');
    panel.id = 'pcpp-panel';
    panel.innerHTML = `
      <h3>PCPartPicker CSV</h3>
      <div class="pcpp-sub">Collect pages, then download one CSV</div>
      <div class="pcpp-status" id="pcpp-status">0 rows · 0 page(s)</div>
      <button id="pcpp-collect" type="button">Collect this page</button>
      <button id="pcpp-all" type="button">Collect all pages</button>
      <button id="pcpp-download" type="button">Download CSV</button>
      <button id="pcpp-stop" type="button" style="display:none">Stop auto-collect</button>
      <button id="pcpp-clear" type="button">Clear batch</button>
    `;
    document.body.appendChild(panel);

    document.getElementById('pcpp-collect').onclick = () => collectPage(false);
    document.getElementById('pcpp-all').onclick = startAuto;
    document.getElementById('pcpp-download').onclick = downloadBatch;
    document.getElementById('pcpp-stop').onclick = stopAuto;
    document.getElementById('pcpp-clear').onclick = () => {
      if (!confirm('Clear all collected rows?')) return;
      clearBatch();
      updateStatus();
      toast('Batch cleared.');
    };
  }

  // ---------- boot ----------

  buildPanel();
  updateStatus();
})();
