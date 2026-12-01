// ==UserScript==
// @name         PC Parts Image Collector
// @namespace    https://pc-parts-an-deals.onrender.com/
// @version      4.1
// @description  One-click collection of product image URLs from one page or every listing page, plus a cross-page queue.
// @match        https://*/*
// @updateURL    https://raw.githubusercontent.com/AiGoesBurr/pc-parts-deal-finder/main/scripts/image_exporter.user.js
// @downloadURL  https://raw.githubusercontent.com/AiGoesBurr/pc-parts-deal-finder/main/scripts/image_exporter.user.js
// @run-at       document-idle
// @grant        none
// @noframes
// ==/UserScript==

(function () {
  "use strict";
  if (window.top !== window.self) return;
  if (document.getElementById("pcparts-image-tools")) return;

  const QUEUE_KEY = "pcparts_image_queue_v3";
  const AUTO_KEY = "pcparts_image_auto_v3";
  const MAX_QUEUE = 4000;
  const MAX_PAGE_IMAGES = 14;
  const MAX_LISTING_ROWS = 240;
  const AUTO_MAX_PAGES = 50;
  const AUTO_MAX_MS = 30 * 60 * 1000;
  const PAGE_DELAY_MS = 2400;
  const LOAD_DELAY_MS = 1800;
  const PRODUCT_PATH = /\/(?:p|product|products|dp|ip|itm|site|item|goods)\//i;

  let navTimer = null;
  let resuming = false;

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

  function readAuto() {
    try {
      const raw = localStorage.getItem(AUTO_KEY);
      const parsed = raw ? JSON.parse(raw) : null;
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (e) {
      return null;
    }
  }

  function loadAuto() {
    const auto = readAuto();
    return auto && auto.active ? auto : null;
  }

  function saveAuto(auto) {
    try {
      localStorage.setItem(AUTO_KEY, JSON.stringify(auto));
    } catch (e) {
      // Private mode can reject storage.
    }
  }

  function clearAuto() {
    try {
      localStorage.removeItem(AUTO_KEY);
    } catch (e) {
      // ignore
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

  function navigationUrl(url) {
    try {
      const parsed = new URL(url, location.href);
      ["utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term",
       "cm_sp", "nm_mc", "source", "ICID", "cjdata", "ref", "ref_"].forEach(p => parsed.searchParams.delete(p));
      return parsed.toString();
    } catch (e) {
      return String(url || "");
    }
  }

  function canonicalPage(url) {
    try {
      const parsed = new URL(navigationUrl(url));
      parsed.hash = "";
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
    if (/brandimage|brand-image|brandlogo|brand-logo|webresource|themes\/|promotions?\.|doorbuster|marketing|sale-banner/.test(low)) return true;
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

  function imageCandidates(img, minSide) {
    if (!img) return [];
    minSide = minSide || 160;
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
    if ((width && width < minSide) || (height && height < minSide)) return [];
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
      const candidates = imageCandidates(img, 80);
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

  function collectCurrentPage(download) {
    const kind = detectKind();
    const rows = kind === "listing" ? collectListing() : collectProduct();
    if (!rows.length) {
      return { rows: [], added: 0, total: readQueue().length, kind };
    }
    const { added, total } = addRows(rows);
    if (download) downloadRows(rows, kind);
    return { rows, added, total, kind };
  }

  function collectPage() {
    const result = collectCurrentPage(true);
    if (!result.rows.length) {
      toast("No product images found on this page.", "Try a product detail page or a search/category listing.");
      return [];
    }
    const extra = result.added < result.rows.length ? ` · ${result.rows.length - result.added} already queued` : "";
    toast(`Saved ${result.rows.length} image${result.rows.length === 1 ? "" : "s"} to CSV${extra}.`, `Queue now holds ${result.total}.`);
    return result.rows;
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

  // ---------- paginated batch ----------

  function pageKey(url) {
    try {
      const parsed = new URL(url, location.href);
      parsed.hash = "";
      ["page", "pageNumber", "currentPage", "offset", "start", "cp", "_pgn"].forEach(key => {
        parsed.searchParams.delete(key);
      });
      const params = Array.from(parsed.searchParams.entries())
        .sort((a, b) => a[0].localeCompare(b[0]))
        .map(([key, value]) => `${key}=${value}`)
        .join("&");
      const path = parsed.pathname.replace(/\/page[-/]\d+(?=\/|$)/i, "");
      return `${parsed.hostname.replace(/^www\./i, "")}${path}${params ? "?" + params : ""}`.toLowerCase();
    } catch (e) {
      return String(url || "").toLowerCase();
    }
  }

  function currentPageNumber() {
    try {
      const url = new URL(location.href);
      for (const key of ["page", "pageNumber", "currentPage", "cp", "_pgn"]) {
        if (!url.searchParams.has(key)) continue;
        const value = parseInt(url.searchParams.get(key), 10);
        if (value > 0) return { kind: "query", key, value };
      }
      let match = url.pathname.match(/\/page[-/](\d+)/i);
      if (match) return { kind: "path", value: parseInt(match[1], 10) };
      match = url.hash.match(/page=(\d+)/i);
      if (match) return { kind: "hash", value: parseInt(match[1], 10) };
    } catch (e) {}
    return null;
  }

  function nextPageFromParam() {
    const current = currentPageNumber();
    if (!current) return null;
    const next = new URL(location.href);
    if (current.kind === "query") {
      next.searchParams.set(current.key, String(current.value + 1));
    } else if (current.kind === "path") {
      next.pathname = next.pathname.replace(
        /(\/page[-/])(\d+)/i,
        (match, prefix, digits) => prefix + (parseInt(digits, 10) + 1)
      );
    } else {
      next.hash = next.hash.replace(/page=\d+/i, `page=${current.value + 1}`);
    }
    return next.href;
  }

  function isCarousel(element) {
    const cls = typeof element.className === "string" ? element.className : "";
    return /swiper|carousel|slider|slick|dots|bullets|thumbnail/i.test(cls);
  }

  function paginationTextStatus() {
    let best = null;
    document.querySelectorAll('[class*="pagination"], [class*="pager"]').forEach(element => {
      if (isCarousel(element)) return;
      const text = element.textContent || "";
      const pattern = /\bpage\s+(\d+)\s*\/\s*(\d{1,4})(?!\d)/gi;
      let match;
      while ((match = pattern.exec(text))) {
        const current = parseInt(match[1], 10);
        const total = parseInt(match[2], 10);
        if (current > 0 && total >= current && (!best || total > best.total)) {
          best = { current, total };
        }
      }
    });
    return best;
  }

  function totalPageCount() {
    const status = paginationTextStatus();
    return status ? status.total : null;
  }

  function pageSignal(url) {
    try {
      const parsed = new URL(url, location.href);
      for (const key of ["page", "pageNumber", "currentPage", "cp", "_pgn"]) {
        if (parsed.searchParams.has(key)) return true;
      }
      return /\/page[-/]\d+/i.test(parsed.pathname) || /page=\d+/i.test(parsed.hash);
    } catch (e) {
      return false;
    }
  }

  function isDisabledLink(anchor) {
    if (!anchor) return false;
    const cls = typeof anchor.className === "string" ? anchor.className : "";
    return /(?:^|\s)(?:is-)?disabled(?:\s|$)/i.test(cls)
      || anchor.getAttribute("aria-disabled") === "true";
  }

  function validNextUrl(url, visited) {
    try {
      const current = new URL(location.href);
      const next = new URL(url, location.href);
      if (!/^https?:$/i.test(next.protocol)) return false;
      if (next.href === current.href) return false;
      if (pageKey(next.href) !== pageKey(current.href)) return false;
      if (!pageSignal(next.href)) return false;
      if (visited && visited.includes(navigationUrl(next.href))) return false;
      return true;
    } catch (e) {
      return false;
    }
  }

  function nextPageFromText() {
    const status = paginationTextStatus();
    if (!status || status.current >= status.total) return null;
    const current = currentPageNumber();
    const next = new URL(location.href);
    if (current && current.kind === "path") {
      next.pathname = next.pathname.replace(
        /(\/page[-/])(\d+)/i,
        (match, prefix, digits) => prefix + (status.current + 1)
      );
    } else if (current && current.kind === "hash") {
      next.hash = next.hash.replace(/page=\d+/i, `page=${status.current + 1}`);
    } else {
      const key = current && current.kind === "query" ? current.key : "page";
      next.searchParams.set(key, String(status.current + 1));
    }
    return next.href;
  }

  function isNextLink(anchor) {
    const label = (anchor.textContent || "").replace(/\s+/g, " ").trim().toLowerCase();
    const aria = (anchor.getAttribute("aria-label") || "").trim().toLowerCase();
    const title = (anchor.getAttribute("title") || "").trim().toLowerCase();
    const cls = (typeof anchor.className === "string" ? anchor.className : "").toLowerCase();
    if (/paginations-next|pagination-next|pager-next|next-page|next_page/.test(cls)) return true;
    if (/\bnext\b/.test(aria) || /\bnext\b/.test(title)) return true;
    return ["next", "next page", "next ›", "next »", "›", "»", ">", "→"].includes(label);
  }

  function findNextPage(visited) {
    const seen = Array.isArray(visited) ? visited : [];
    const candidates = [];
    const add = (url, anchor) => {
      if (!url || /^javascript:/i.test(url)) return;
      if (isDisabledLink(anchor)) return;
      candidates.push(url);
    };

    const head = document.querySelector('link[rel="next"]');
    if (head && head.href) add(head.href, head);

    const scopes = Array.from(document.querySelectorAll(
      '[class*="pagination"], [class*="pager"], [class*="paginator"]'
    )).filter(element => !isCarousel(element));
    document.querySelectorAll("nav[aria-label]").forEach(nav => {
      if (!isCarousel(nav) && /pagination|pager/i.test(nav.getAttribute("aria-label") || "")) scopes.push(nav);
    });
    scopes.forEach(scope => {
      scope.querySelectorAll("a[href]").forEach(anchor => {
        if (isNextLink(anchor)) add(anchor.href, anchor);
      });
    });
    document.querySelectorAll('a[href][aria-label*="next" i], a[href][title*="next" i]').forEach(anchor => {
      if (isNextLink(anchor)) add(anchor.href, anchor);
    });

    for (const url of candidates) {
      if (validNextUrl(url, seen)) return url;
    }
    const status = paginationTextStatus();
    if (status && status.current >= status.total) return null;
    // A pager with no page count and no usable next control is at the end.
    if (scopes.length && !status) return null;
    const param = nextPageFromParam();
    if (param && validNextUrl(param, seen)) return param;
    const text = nextPageFromText();
    if (text && validNextUrl(text, seen)) return text;
    return null;
  }

  function afterListingReady(callback, attempts) {
    if (detectKind() === "listing" || attempts <= 0) {
      callback();
      return;
    }
    setTimeout(() => afterListingReady(callback, attempts - 1), 500);
  }

  function recordAutoPage(pageUrl) {
    const auto = loadAuto();
    if (!auto) return;
    const clean = navigationUrl(pageUrl);
    if (!auto.visited.includes(clean)) auto.visited.push(clean);
    auto.pages = auto.visited.length;
    auto.lastCollectedUrl = clean;
    saveAuto(auto);
    updateAutoUI();
  }

  function startAuto() {
    if (loadAuto()) {
      stopAuto();
      return;
    }
    if (detectKind() !== "listing") {
      toast("Open a search or category page first.", "Collect all pages follows the listing's own pagination.");
      return;
    }
    const queue = readQueue();
    if (queue.length && !confirm(`Start a new batch? This clears ${queue.length} queued image(s).`)) {
      return;
    }
    if (queue.length) {
      writeQueue([]);
      updateBadge(0);
    }
    const total = totalPageCount();
    const start = canonicalPage(location.href);
    const auto = {
      active: true,
      host: location.hostname,
      key: pageKey(start),
      startUrl: start,
      visited: [],
      pages: 0,
      maxPages: Math.min(AUTO_MAX_PAGES, total || AUTO_MAX_PAGES),
      startedAt: new Date().toISOString(),
    };
    saveAuto(auto);
    updateAutoUI();
    const result = collectCurrentPage(false);
    if (!result.rows.length) {
      finishAuto("No images found on the first page.");
      return;
    }
    recordAutoPage(start);
    toast("Page 1 collected", `${result.added} new · ${readQueue().length} images so far`);
    advanceAuto();
  }

  function resumeAuto() {
    if (resuming) return;
    const auto = loadAuto();
    if (!auto) return;
    if (Date.now() - (Date.parse(auto.startedAt || "") || 0) > AUTO_MAX_MS) {
      finishAuto("Auto-collect expired.");
      return;
    }
    if (auto.host !== location.hostname || pageKey(location.href) !== auto.key) {
      finishAuto("The page left the search being collected.");
      return;
    }
    const currentUrl = navigationUrl(location.href);
    if (auto.lastCollectedUrl === currentUrl) {
      // A reload of a page we already captured should continue, not duplicate.
      setTimeout(() => {
        if (loadAuto()) advanceAuto();
      }, LOAD_DELAY_MS);
      return;
    }
    resuming = true;
    updateAutoUI();
    setTimeout(() => {
      afterListingReady(() => {
        try {
          const current = loadAuto();
          if (!current) return;
          if (detectKind() !== "listing") {
            finishAuto("No listing found on this page.");
            return;
          }
          const pageUrl = navigationUrl(location.href);
          const already = current.visited.includes(pageUrl);
          const result = collectCurrentPage(false);
          if (!result.rows.length) {
            finishAuto("No images found on this page.");
            return;
          }
          if (already && result.added === 0) {
            finishAuto("This page was already collected.");
            return;
          }
          recordAutoPage(pageUrl);
          const updated = loadAuto();
          toast(`Page ${updated ? updated.pages : current.pages} collected`, `${result.added} new · ${readQueue().length} images so far`);
          advanceAuto();
        } finally {
          resuming = false;
        }
      }, 10);
    }, LOAD_DELAY_MS);
  }

  function advanceAuto() {
    const auto = loadAuto();
    if (!auto) return;
    if (auto.pages >= auto.maxPages) {
      finishAuto(`Reached the ${auto.maxPages}-page limit.`);
      return;
    }
    const total = totalPageCount();
    if (total && auto.pages >= total) {
      finishAuto(`Reached the last page (${total}).`);
      return;
    }
    const next = findNextPage(auto.visited || []);
    if (!next) {
      const status = paginationTextStatus();
      finishAuto(status && status.current >= status.total
        ? `Reached the last page (${status.total}).`
        : "No next page link found. This page may use Load more or a different pagination style.");
      return;
    }
    const nextUrl = navigationUrl(next);
    if (pageKey(nextUrl) !== auto.key) {
      finishAuto("Pagination left this search.");
      return;
    }
    if (auto.visited.includes(nextUrl)) {
      finishAuto("Next page was already visited.");
      return;
    }
    toast(`Next page in ${Math.round(PAGE_DELAY_MS / 1000)}s`, `${auto.pages} page(s) · ${readQueue().length} images collected`);
    clearTimeout(navTimer);
    navTimer = setTimeout(() => location.assign(nextUrl), PAGE_DELAY_MS);
  }

  function finishAuto(reason) {
    const auto = readAuto();
    clearTimeout(navTimer);
    if (auto) {
      auto.active = false;
      auto.finishedAt = new Date().toISOString();
      auto.reason = reason;
      saveAuto(auto);
    }
    updateAutoUI();
    const queue = readQueue();
    if (queue.length) {
      toast(`Finished: ${reason}`, `${queue.length} images ready — opening the queue. Click Download all CSV.`);
      openPanel();
    } else {
      toast(`Finished: ${reason}`, "No images were collected.");
    }
  }

  function stopAuto() {
    const auto = readAuto();
    clearTimeout(navTimer);
    if (auto) {
      auto.active = false;
      auto.finishedAt = new Date().toISOString();
      auto.reason = "Stopped by you.";
      saveAuto(auto);
    }
    updateAutoUI();
    toast("Auto-collect stopped.", "Collected images are kept in the queue.");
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
    const total = count == null ? readQueue().length : count;
    if (badge) {
      badge.textContent = `Queue ${total}`;
      badge.disabled = total === 0;
      badge.style.opacity = total === 0 ? ".55" : "1";
    }
    updateAutoUI();
  }

  function updateAutoUI() {
    const auto = loadAuto();
    const raw = readAuto();
    const collect = document.getElementById("pci-collect");
    if (collect) {
      collect.textContent = auto ? "Stop collecting" : "Collect all pages";
      collect.style.background = auto ? "#b91c1c" : "#2563eb";
    }
    const panelAuto = document.getElementById("pci-auto");
    if (panelAuto) {
      panelAuto.textContent = auto ? "Stop collecting" : "Collect all pages";
      panelAuto.style.background = auto ? "#b91c1c" : "#2563eb";
    }
    const single = document.getElementById("pci-single");
    if (single) single.disabled = !!auto;
    const status = document.getElementById("pci-status");
    if (status) {
      const queue = readQueue();
      if (auto) {
        status.textContent = `Collecting page ${auto.pages || 1} · ${auto.visited.length} page(s) visited · ${queue.length} images`;
      } else if (raw && raw.finishedAt) {
        status.textContent = `Finished${raw.reason ? ": " + raw.reason : ""} · ${queue.length} images ready`;
      } else {
        status.textContent = `Queue: ${queue.length} images`;
      }
    }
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
      <div id="pci-status" style="padding:8px 14px;border-bottom:1px solid #1e293b;color:#94a3b8;font-size:12px">Queue: ${queue.length} images</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;padding:10px 14px;border-bottom:1px solid #1e293b">
        <button type="button" id="pci-auto" style="background:#2563eb;color:#fff;border:0;border-radius:6px;padding:7px 11px;cursor:pointer">Collect all pages</button>
        <button type="button" id="pci-single" style="background:#1e293b;color:#f1f5f9;border:1px solid #334155;border-radius:6px;padding:7px 11px;cursor:pointer">Collect this page</button>
        <button type="button" id="pci-download-all" style="background:#1e293b;color:#f1f5f9;border:1px solid #334155;border-radius:6px;padding:7px 11px;cursor:pointer" ${queue.length ? "" : "disabled"}>Download all CSV</button>
        <button type="button" id="pci-clear" style="background:transparent;color:#fca5a5;border:1px solid #7f1d1d;border-radius:6px;padding:7px 11px;cursor:pointer" ${queue.length ? "" : "disabled"}>Clear</button>
      </div>
      <div id="pci-list" style="overflow:auto;padding:0 14px 10px">
        ${queue.length ? queue.map(panelRow).join("") : `<p style="color:#94a3b8;margin:14px 0">Nothing queued yet. Click “Collect all pages” on a search/category page.</p>`}
      </div>
      <div style="padding:9px 14px;border-top:1px solid #1e293b;color:#94a3b8;font-size:11px">
        Rows are saved across pages. Download all, then run
        <code style="color:#cbd5e1">python scripts/collect_images.py "Downloads/images_*.csv"</code>.
      </div>`;
    document.body.appendChild(panel);

    const close = () => panel.remove();
    panel.querySelector("#pci-close").onclick = close;
    panel.querySelector("#pci-auto").onclick = () => {
      if (loadAuto()) stopAuto();
      else startAuto();
    };
    panel.querySelector("#pci-single").onclick = () => {
      const rows = collectPage();
      if (rows.length) close();
    };
    panel.querySelector("#pci-download-all").onclick = () => downloadQueue();
    panel.querySelector("#pci-clear").onclick = () => {
      clearTimeout(navTimer);
      clearAuto();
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
    updateAutoUI();
  }

  function installButtons() {
    const box = document.createElement("div");
    box.id = "pcparts-image-tools";
    box.style.cssText = "position:fixed;left:18px;bottom:18px;z-index:2147483646;display:flex;gap:8px;align-items:center;flex-wrap:wrap;max-width:calc(100vw - 36px);font:600 12px system-ui,sans-serif";
    box.innerHTML = `
      <button type="button" id="pci-collect" title="Collect every listing page and finish with one CSV (Alt+Shift+I)"
              style="background:#2563eb;color:#fff;border:0;border-radius:999px;padding:10px 15px;font:600 12px system-ui,sans-serif;cursor:pointer;box-shadow:0 6px 20px rgba(0,0,0,.35)">Collect all pages</button>
      <button type="button" id="pci-single" title="Collect only the page you are on"
              style="background:#0f172a;color:#f1f5f9;border:1px solid #334155;border-radius:999px;padding:10px 13px;font:600 12px system-ui,sans-serif;cursor:pointer;box-shadow:0 6px 20px rgba(0,0,0,.25)">This page</button>
      <button type="button" id="pci-queue" disabled
              style="background:#0f172a;color:#f1f5f9;border:1px solid #334155;border-radius:999px;padding:10px 13px;font:600 12px system-ui,sans-serif;cursor:pointer;box-shadow:0 6px 20px rgba(0,0,0,.25)">Queue 0</button>`;
    document.body.appendChild(box);
    box.querySelector("#pci-collect").onclick = () => {
      if (loadAuto()) stopAuto();
      else startAuto();
    };
    box.querySelector("#pci-single").onclick = () => collectPage();
    box.querySelector("#pci-queue").onclick = () => openPanel();
    updateBadge(readQueue().length);
  }

  function bindShortcut() {
    document.addEventListener("keydown", event => {
      if (!event.altKey || !event.shiftKey) return;
      if (String(event.key || "").toLowerCase() !== "i") return;
      event.preventDefault();
      if (loadAuto()) {
        stopAuto();
      } else if (detectKind() === "listing") {
        startAuto();
      } else {
        collectPage();
      }
    }, true);
  }

  installButtons();
  bindShortcut();
  window.addEventListener("hashchange", () => {
    if (!loadAuto() || !/page=\d+/i.test(location.hash)) return;
    setTimeout(resumeAuto, LOAD_DELAY_MS);
  });
  resumeAuto();
})();
