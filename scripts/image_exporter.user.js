// ==UserScript==
// @name         PC Parts Image Collector
// @namespace    https://pc-parts-an-deals.onrender.com/
// @version      3.0
// @description  One-click collection of product image URLs into a CSV, plus a cross-page queue.
// @match        https://*/*
// @run-at       document-idle
// @grant        GM_setClipboard
// @noframes
// ==/UserScript==

(function () {
  "use strict";
  if (window.top !== window.self) return;
  if (document.getElementById("pcparts-image-tools")) return;

  const QUEUE_KEY = "pcparts_image_queue_v3";
  const MAX_QUEUE = 4000;
  const MAX_PAGE_IMAGES = 14;
  const MAX_LISTING_ROWS = 240;
  const PRODUCT_PATH = /\/(?:p|product|products|dp|ip|itm|site|item|goods)\//i;

  // ---------- storage ----------

  function readQueue() {
    try {
      const raw = localStorage.getItem(QUEUE_KEY);
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }

  function writeQueue(rows) {
    try {
      localStorage.setItem(QUEUE_KEY, JSON.stringify(rows.slice(-MAX_QUEUE)));
    } catch (e) {
      // Private mode can reject storage; the current download still works.
    }
  }

  // ---------- text and URLs ----------

  function text(el) {
    return el ? String(el.textContent || "").replace(/\s+/g, " ").trim() : "";
  }

  function cleanName(value) {
    return String(value || "")
      .replace(/\s*[|\-:]\s*(Amazon\.com|Amazon|Newegg|B&H Photo Video|B&H|Best Buy|Micro Center|Walmart|eBay|Target|Adorama).*$/i, "")
      .replace(/\s*[-|]\s*Newegg\.com.*$/i, "")
      .replace(/\s+/g, " ")
      .trim();
  }

  function sourceName() {
    const host = location.hostname.replace(/^www\./, "");
    const names = [
      ["amazon.", "Amazon"],
      ["newegg.", "Newegg"],
      ["bhphotovideo.", "B&H"],
      ["bestbuy.", "Best Buy"],
      ["microcenter.", "Micro Center"],
      ["walmart.", "Walmart"],
      ["target.", "Target"],
      ["adorama.", "Adorama"],
      ["ebay.", "eBay"],
      ["pcpartpicker.", "PCPartPicker"],
    ];
    for (const [part, name] of names) {
      if (host.includes(part)) return name;
    }
    return host;
  }

  function absoluteUrl(value) {
    const raw = String(value || "").trim();
    if (!raw || /^(?:data|blob|javascript|about):/i.test(raw)) return "";
    try {
      const url = new URL(raw, location.href);
      if (url.protocol !== "https:" && url.protocol !== "http:") return "";
      url.hash = "";
      return url.href;
    } catch (e) {
      return "";
    }
  }

  function canonicalPage(url) {
    try {
      const parsed = new URL(url, location.href);
      parsed.hash = "";
      ["utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term",
       "cm_sp", "nm_mc", "source", "ICID", "cjdata", "ref", "ref_"].forEach(p => parsed.searchParams.delete(p));
      return parsed.toString();
    } catch (e) {
      return String(url || "");
    }
  }

  function amazonHiRes(url) {
    // Amazon encodes a resize instruction in the filename: .../61abc._AC_SL1500_.jpg
    return String(url || "").replace(/\._[A-Z0-9_,-]+_\.(jpe?g|png|webp)(\?|$)/i, ".$1$2");
  }

  function upgradeImage(url) {
    let value = amazonHiRes(url);
    if (/neweggimages\.com/i.test(value)) {
      value = value
        .replace(/\/ProductImageCompressAll\d+\//i, "/ProductImageCompressAll1280/")
        .replace(/\/productimage\/nb\d+\//i, "/ProductImageCompressAll1280/")
        .replace(/\/ProductImage\//i, "/ProductImageCompressAll1280/");
    }
    return value;
  }

  function normalizedImageKey(url) {
    return upgradeImage(url).replace(/^http:/i, "https:").replace(/#.*$/, "");
  }

  function isBadImage(url) {
    const low = String(url || "").toLowerCase();
    if (!/^https?:\/\//.test(low)) return true;
    if (/\.svg(?:[?#]|$)/.test(low)) return true;
    if (/brandimage|brand-image|brandlogo|brand-logo|webresource|themes\//.test(low)) return true;
    if (/(?:sprite|logo|favicon|icon|badge|pixel|spacer|placeholder|avatar|banner|tracking|transparent)/.test(low)
        && !/(?:productimage|product-image|images\/I\/|media-amazon)/.test(low)) {
      return true;
    }
    if (/(?:^|[/_-])(?:1x1|2x2|blank|clear|spacer)(?:[/_.-]|$)/.test(low)) return true;
    return false;
  }

  function largestSrcset(srcset) {
    let best = "";
    let bestScore = -1;
    String(srcset || "").split(",").forEach(part => {
      const bits = part.trim().split(/\s+/);
      if (!bits[0]) return;
      const descriptor = bits[1] || "";
      let score = 1;
      const width = descriptor.match(/^(\d+)w$/i);
      const density = descriptor.match(/^([\d.]+)x$/i);
      if (width) score = parseInt(width[1], 10);
      else if (density) score = parseFloat(density[1]) * 1000;
      if (score > bestScore) {
        best = bits[0];
        bestScore = score;
      }
    });
    return best;
  }

  function imageCandidates(img) {
    if (!img) return [];
    const urls = [];
    const push = value => {
      const url = absoluteUrl(value);
      if (url) urls.push(upgradeImage(url));
    };
    ["data-old-hires", "data-zoom-image", "data-large-image", "data-src-large",
     "data-image", "data-src", "currentSrc", "src"].forEach(attr => {
      if (attr === "currentSrc") {
        if (img.currentSrc && !img.currentSrc.startsWith("data:")) push(img.currentSrc);
      } else {
        push(img.getAttribute(attr));
      }
    });
    push(largestSrcset(img.getAttribute("srcset") || img.getAttribute("data-srcset")));
    const dynamic = img.getAttribute("data-a-dynamic-image");
    if (dynamic) {
      try {
        const parsed = JSON.parse(dynamic);
        Object.keys(parsed)
          .sort((a, b) => {
            const size = key => Array.isArray(parsed[key]) ? parsed[key][0] * parsed[key][1] : 0;
            return size(b) - size(a);
          })
          .forEach(push);
      } catch (e) {}
    }
    const width = img.naturalWidth || parseInt(img.getAttribute("width") || "0", 10) || 0;
    const height = img.naturalHeight || parseInt(img.getAttribute("height") || "0", 10) || 0;
    if ((width && width < 160) || (height && height < 160)) return [];
    return urls;
  }

  function jsonLdProducts() {
    const products = [];
    document.querySelectorAll('script[type="application/ld+json"]').forEach(script => {
      try {
        const data = JSON.parse(script.textContent);
        const walk = value => {
          if (!value) return;
          if (Array.isArray(value)) return value.forEach(walk);
          if (typeof value !== "object") return;
          const type = String(value["@type"] || "");
          if (/product/i.test(type) && value.name) products.push(value);
          Object.values(value).forEach(walk);
        };
        walk(data);
      } catch (e) {}
    });
    return products;
  }

  function productImageUrls(product) {
    const urls = [];
    const push = value => {
      if (!value) return;
      if (typeof value === "string") {
        const url = absoluteUrl(value);
        if (url) urls.push(url);
      } else if (Array.isArray(value)) {
        value.forEach(push);
      } else if (typeof value === "object") {
        push(value.url || value.contentUrl || value.thumbnailUrl);
      }
    };
    if (product) push(product.image);
    return urls;
  }

  function pageProduct() {
    const products = jsonLdProducts();
    if (products.length === 1) return products[0];
    if (products.length > 1) {
      const ogTitle = cleanName(document.querySelector('meta[property="og:title"]')?.content || "");
      return products.find(p => cleanName(p.name) === ogTitle) || null;
    }
    return null;
  }

  function isProductPage() {
    if (document.querySelector('#landingImage, #main-image, #mainImage, #mainImgHldr, ' +
      '.product-view-img-original, .product-view, .product-wrap, #product-view, ' +
      '.product-title, .product-header, .sku-title, [itemprop="image"], ' +
      '[data-selenium="productTitle"], [data-testid="product-title"], ' +
      'button[data-action*="add"], .product-buy-box, #buybox, #addToCart')) {
      return true;
    }
    try {
      const canonical = new URL(document.querySelector('link[rel="canonical"]')?.href || location.href);
      const path = canonical.pathname;
      if (/\/p\/pl(?:$|\/)/i.test(path)) return false;
      return /\/(?:p|product|products|dp|itm)\//i.test(path)
        && !/\/(?:s|search|category|collections?|browse)\b/i.test(path);
    } catch (e) {
      return false;
    }
  }

  function listingCardCount() {
    let count = 0;
    cardSelectors().forEach(selector => {
      try {
        count = Math.max(count, document.querySelectorAll(selector).length);
      } catch (e) {}
    });
    if (count >= 4) return count;
    const anchors = new Set();
    document.querySelectorAll("a[href] img").forEach(img => {
      const link = img.closest("a[href]");
      if (link && PRODUCT_PATH.test(link.getAttribute("href") || "")) anchors.add(link);
    });
    return anchors.size;
  }

  function detectKind() {
    if (isProductPage()) return "product";
    const products = jsonLdProducts();
    if (products.length === 1) return "product";
    if (products.length > 1 || listingCardCount() >= 4) return "listing";
    return "product";
  }

  // ---------- collection ----------

  function dedupeRows(rows) {
    const seen = new Set();
    const out = [];
    rows.forEach(row => {
      const key = cleanName(row.name).toLowerCase() + "|" + normalizedImageKey(row.image_url);
      if (!row.name || !row.image_url || seen.has(key)) return;
      seen.add(key);
      out.push(row);
    });
    return out;
  }

  function collectProduct() {
    const product = pageProduct();
    const metaTitle = document.querySelector('meta[property="og:title"]')?.content || "";
    const name = cleanName(product?.name || metaTitle || text(document.querySelector("h1")) || document.title);
    if (!name) return [];
    const urls = [];
    productImageUrls(product).forEach(url => urls.push(url));
    [document.querySelector('meta[property="og:image"]'),
     document.querySelector('meta[name="twitter:image"]'),
     document.querySelector('link[rel="image_src"]')].forEach(el => {
      const value = el ? (el.getAttribute("content") || el.getAttribute("href")) : "";
      const url = absoluteUrl(value);
      if (url) urls.push(upgradeImage(url));
    });
    const gallerySelectors = [
      "#landingImage", "#imgTagWrapperId img", "#main-image", "#mainImage",
      "#mainImgHldr img", ".product-view-img-original", ".product-image img",
      ".primary-image", '[itemprop="image"]', '[data-testid*="product-image"] img',
      '[class*="product-gallery"] img', '[class*="productGallery"] img',
      '[class*="gallery"] img',
    ];
    document.querySelectorAll(gallerySelectors.join(",")).forEach(img => {
      imageCandidates(img).forEach(url => urls.push(url));
    });
    // Fall back to the page body only when no dedicated gallery was found;
    // otherwise related-product images leak into the current product's row.
    if (urls.length < 2) {
      document.querySelectorAll("main img").forEach(img => {
        imageCandidates(img).forEach(url => urls.push(url));
      });
    }
    const unique = [];
    const seen = new Set();
    urls.forEach(raw => {
      const url = upgradeImage(raw);
      const key = normalizedImageKey(url);
      if (!url || seen.has(key) || isBadImage(url)) return;
      seen.add(key);
      unique.push(url);
    });
    const page = canonicalPage(location.href);
    const source = sourceName();
    const stamp = new Date().toISOString();
    return unique.slice(0, MAX_PAGE_IMAGES).map((url, index) => ({
      name,
      image_url: url,
      source_page: page,
      source,
      kind: "product",
      position: index + 1,
      collected_at: stamp,
    }));
  }

  function cardSelectors() {
    return [
      '[data-component-type="s-search-result"]',
      ".plp-results-section .grid-col",
      ".plp-results-section .goods-container",
      ".product-list .grid-col",
      ".item-cell", ".item-container",
      ".sku-item",
      '[data-selenium="miniProductPage"]',
      ".product-item", ".product_wrapper",
      '[class*="product-card"]', '[class*="productCard"]',
      '[class*="product-tile"]', '[class*="productTile"]',
    ];
  }

  function listingCards() {
    const cards = [];
    const seen = new Set();
    const add = card => {
      if (!card || seen.has(card)) return;
      seen.add(card);
      cards.push(card);
    };
    cardSelectors().forEach(selector => {
      try {
        document.querySelectorAll(selector).forEach(add);
      } catch (e) {}
    });
    if (cards.length < 4) {
      document.querySelectorAll("a[href]").forEach(link => {
        if (!PRODUCT_PATH.test(link.getAttribute("href") || "")) return;
        if (link.querySelector("img")) add(link);
      });
    }
    return cards;
  }

  function isProductUrl(value) {
    try {
      const url = new URL(value, location.href);
      if (/\/p\/pl(?:$|\/)/i.test(url.pathname)) return false;
      if (/eventsalestore|search|category|promo|deals?\b/i.test(url.pathname)) return false;
      return PRODUCT_PATH.test(url.pathname);
    } catch (e) {
      return false;
    }
  }

  function bestProductLink(card) {
    if (card.matches("a[href]") && isProductUrl(card.getAttribute("href"))) return card;
    const anchors = Array.from(card.querySelectorAll("a[href]"))
      .filter(anchor => isProductUrl(anchor.getAttribute("href")));
    if (!anchors.length) return card.querySelector("a[href]") || null;
    return anchors.find(anchor => {
      const cls = typeof anchor.className === "string" ? anchor.className : "";
      return /(?:goods-img|goods-title|product-image|product-title|item-img|image|title|name)/i.test(cls);
    }) || anchors[0];
  }

  function bestCardImage(card) {
    let best = "";
    let bestArea = 0;
    card.querySelectorAll("img").forEach(img => {
      const width = img.naturalWidth || parseInt(img.getAttribute("width") || "0", 10) || 0;
      const height = img.naturalHeight || parseInt(img.getAttribute("height") || "0", 10) || 0;
      if ((width && width < 100) || (height && height < 100)) return;
      const candidates = imageCandidates(img);
      const area = (width || 300) * (height || 300);
      for (const url of candidates) {
        if (isBadImage(url)) continue;
        if (area >= bestArea) {
          best = url;
          bestArea = area;
        }
        break;
      }
    });
    return best;
  }

  function collectListing() {
    const rows = [];
    const page = canonicalPage(location.href);
    const source = sourceName();
    const stamp = new Date().toISOString();
    listingCards().forEach(card => {
      const nameEl = card.querySelector('h2, h3, h4, [class*="title"], [class*="name"], [data-testid*="title"]');
      const image = bestCardImage(card);
      const link = bestProductLink(card);
      const name = cleanName(text(nameEl) || card.querySelector("img[alt]")?.alt || card.getAttribute("title") || "");
      if (!name || name.length < 6 || !image) return;
      rows.push({
        name,
        image_url: image,
        source_page: link ? canonicalPage(link.href) : page,
        source,
        kind: "listing",
        position: rows.length + 1,
        collected_at: stamp,
      });
    });
    return dedupeRows(rows).slice(0, MAX_LISTING_ROWS);
  }

  function collectPage() {
    const kind = detectKind();
    const rows = kind === "listing" ? collectListing() : collectProduct();
    if (!rows.length) {
      toast("No product images found on this page.", "Try a product detail page or a search/category listing.");
      return [];
    }
    const { added, total } = addRows(rows);
    downloadRows(rows, kind);
    const extra = added < rows.length ? ` · ${rows.length - added} already queued` : "";
    toast(`Saved ${rows.length} image${rows.length === 1 ? "" : "s"} to CSV${extra}.`, `Queue now holds ${total}.`);
    return rows;
  }

  function addRows(rows) {
    const queue = readQueue();
    const seen = new Set(queue.map(row => cleanName(row.name).toLowerCase() + "|" + normalizedImageKey(row.image_url)));
    let added = 0;
    rows.forEach(row => {
      const key = cleanName(row.name).toLowerCase() + "|" + normalizedImageKey(row.image_url);
      if (seen.has(key)) return;
      seen.add(key);
      queue.push(row);
      added += 1;
    });
    writeQueue(queue);
    updateBadge(queue.length);
    return { added, total: Math.min(queue.length, MAX_QUEUE) };
  }

  // ---------- CSV ----------

  function csvCell(value) {
    return '"' + String(value == null ? "" : value).replace(/"/g, '""').replace(/\r?\n/g, " ") + '"';
  }

  function slug(value) {
    return String(value || "images")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "")
      .slice(0, 48) || "images";
  }

  function timestamp() {
    const d = new Date();
    const pad = n => String(n).padStart(2, "0");
    return `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}-${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
  }

  function rowsToCsv(rows) {
    const header = ["name", "image_url", "source_page", "source", "kind", "position", "collected_at"];
    const lines = [header.join(",")];
    rows.forEach(row => lines.push(header.map(key => csvCell(row[key])).join(",")));
    return "\ufeff" + lines.join("\r\n") + "\r\n";
  }

  function saveBlob(content, filename) {
    const blob = new Blob([content], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    link.style.display = "none";
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  }

  function downloadRows(rows, kind) {
    if (!rows.length) return;
    saveBlob(rowsToCsv(rows), `images_${slug(sourceName())}_${kind}_${timestamp()}.csv`);
  }

  function downloadQueue() {
    const queue = readQueue();
    if (!queue.length) {
      toast("The image queue is empty.", "Collect a product or listing page first.");
      return;
    }
    downloadRows(queue, "queue");
    toast(`Saved ${queue.length} queued image${queue.length === 1 ? "" : "s"} to CSV.`);
  }

  // ---------- interface ----------

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(title, detail) {
    let box = document.getElementById("pci-toast");
    if (box) box.remove();
    box = document.createElement("div");
    box.id = "pci-toast";
    box.style.cssText = "position:fixed;left:18px;bottom:84px;z-index:2147483647;max-width:min(420px,calc(100vw - 36px));background:#0f172a;color:#f1f5f9;border:1px solid #334155;border-radius:10px;padding:12px 14px;box-shadow:0 10px 30px rgba(0,0,0,.45);font:13px/1.45 system-ui,sans-serif";
    box.innerHTML = `<strong style="display:block;margin-bottom:2px"></strong><span style="color:#94a3b8"></span>`;
    box.querySelector("strong").textContent = title;
    box.querySelector("span").textContent = detail || "";
    document.body.appendChild(box);
    setTimeout(() => box.remove(), 5200);
  }

  function updateBadge(count) {
    const badge = document.getElementById("pci-queue");
    if (!badge) return;
    const total = count == null ? readQueue().length : count;
    badge.textContent = `Queue ${total}`;
    badge.disabled = total === 0;
    badge.style.opacity = total === 0 ? ".55" : "1";
  }

  function panelRow(row, index) {
    return `
      <div style="display:flex;gap:10px;align-items:flex-start;padding:8px 0;border-top:1px solid #1e293b">
        <img src="${escapeHtml(row.image_url)}" alt="" width="46" height="46" loading="lazy" referrerpolicy="no-referrer"
             style="object-fit:contain;background:#020617;border-radius:6px;flex:none" onerror="this.style.visibility='hidden'">
        <div style="min-width:0;flex:1">
          <div style="color:#f1f5f9;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escapeHtml(row.name)}">${escapeHtml(row.name)}</div>
          <div style="color:#94a3b8;font-size:11px">${escapeHtml(row.source || "")} · ${escapeHtml(row.kind || "product")}</div>
        </div>
        <button type="button" data-index="${index}" data-pci-remove="1"
                style="background:transparent;color:#94a3b8;border:0;font-size:17px;line-height:1;cursor:pointer;padding:2px 4px">×</button>
      </div>`;
  }

  function openPanel() {
    const existing = document.getElementById("pci-panel");
    if (existing) existing.remove();
    const queue = readQueue();
    const panel = document.createElement("div");
    panel.id = "pci-panel";
    panel.style.cssText = "position:fixed;left:18px;bottom:84px;z-index:2147483647;width:min(520px,calc(100vw - 36px));max-height:min(70vh,620px);display:flex;flex-direction:column;background:#0f172a;color:#f1f5f9;border:1px solid #334155;border-radius:10px;box-shadow:0 14px 40px rgba(0,0,0,.5);font:13px/1.4 system-ui,sans-serif";
    panel.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:12px 14px;border-bottom:1px solid #1e293b">
        <div><strong>Image queue</strong> <span style="color:#94a3b8">· ${queue.length}</span></div>
        <button type="button" id="pci-close" style="background:transparent;color:#94a3b8;border:0;font-size:19px;cursor:pointer">×</button>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;padding:10px 14px;border-bottom:1px solid #1e293b">
        <button type="button" id="pci-collect-here" style="background:#2563eb;color:#fff;border:0;border-radius:6px;padding:7px 11px;cursor:pointer">Collect this page</button>
        <button type="button" id="pci-download-all" style="background:#1e293b;color:#f1f5f9;border:1px solid #334155;border-radius:6px;padding:7px 11px;cursor:pointer" ${queue.length ? "" : "disabled"}>Download all CSV</button>
        <button type="button" id="pci-clear" style="background:transparent;color:#fca5a5;border:1px solid #7f1d1d;border-radius:6px;padding:7px 11px;cursor:pointer" ${queue.length ? "" : "disabled"}>Clear</button>
      </div>
      <div id="pci-list" style="overflow:auto;padding:0 14px 10px">
        ${queue.length ? queue.map(panelRow).join("") : `<p style="color:#94a3b8;margin:14px 0">Nothing queued yet. Click “Collect images” on a product or listing page.</p>`}
      </div>
      <div style="padding:9px 14px;border-top:1px solid #1e293b;color:#94a3b8;font-size:11px">
        Rows are saved across pages. Download all, then run
        <code style="color:#cbd5e1">python scripts/collect_images.py "Downloads/images_*.csv"</code>.
      </div>`;
    document.body.appendChild(panel);

    const close = () => panel.remove();
    panel.querySelector("#pci-close").onclick = close;
    panel.querySelector("#pci-collect-here").onclick = () => {
      const rows = collectPage();
      if (rows.length) close();
    };
    panel.querySelector("#pci-download-all").onclick = () => downloadQueue();
    panel.querySelector("#pci-clear").onclick = () => {
      writeQueue([]);
      updateBadge(0);
      close();
      toast("Image queue cleared.");
    };
    panel.querySelectorAll("[data-pci-remove]").forEach(button => {
      button.onclick = () => {
        const current = readQueue();
        current.splice(Number(button.dataset.index), 1);
        writeQueue(current);
        updateBadge(current.length);
        close();
        openPanel();
      };
    });
  }

  function installButtons() {
    const box = document.createElement("div");
    box.id = "pcparts-image-tools";
    box.style.cssText = "position:fixed;left:18px;bottom:18px;z-index:2147483646;display:flex;gap:8px;align-items:center;font:600 12px system-ui,sans-serif";
    box.innerHTML = `
      <button type="button" id="pci-collect" title="Collect product image URLs on this page and download a CSV (Alt+Shift+I)"
              style="background:#2563eb;color:#fff;border:0;border-radius:999px;padding:10px 15px;font:600 12px system-ui,sans-serif;cursor:pointer;box-shadow:0 6px 20px rgba(0,0,0,.35)">Collect images</button>
      <button type="button" id="pci-queue" disabled
              style="background:#0f172a;color:#f1f5f9;border:1px solid #334155;border-radius:999px;padding:10px 13px;font:600 12px system-ui,sans-serif;cursor:pointer;box-shadow:0 6px 20px rgba(0,0,0,.25)">Queue 0</button>`;
    document.body.appendChild(box);
    box.querySelector("#pci-collect").onclick = () => collectPage();
    box.querySelector("#pci-queue").onclick = () => openPanel();
    updateBadge(readQueue().length);
  }

  function bindShortcut() {
    document.addEventListener("keydown", event => {
      if (!event.altKey || !event.shiftKey) return;
      if (String(event.key || "").toLowerCase() !== "i") return;
      event.preventDefault();
      collectPage();
    }, true);
  }

  installButtons();
  bindShortcut();
})();
