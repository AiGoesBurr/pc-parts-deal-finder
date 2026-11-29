// ==UserScript==
// @name         PC Parts Image Exporter
// @namespace    https://pc-parts-an-deals.onrender.com/
// @version      1.0
// @description  Copy a CSV row with a verified product image URL from a retailer or maker page.
// @match        https://*/*
// @run-at       document-idle
// @grant        GM_setClipboard
// ==/UserScript==

(function () {
  "use strict";
  if (window.top !== window.self) return;

  function text(el) {
    return (el && (el.getAttribute("content") || el.textContent) || "").trim();
  }

  function jsonImages() {
    const urls = [];
    document.querySelectorAll('script[type="application/ld+json"]').forEach(script => {
      try {
        const data = JSON.parse(script.textContent);
        const walk = value => {
          if (!value) return;
          if (typeof value === "string") return;
          if (Array.isArray(value)) return value.forEach(walk);
          if (typeof value === "object") {
            if (value.image) {
              if (typeof value.image === "string") urls.push(value.image);
              else if (Array.isArray(value.image)) value.image.forEach(v => typeof v === "string" && urls.push(v));
              else if (typeof value.image === "object" && value.image.url) urls.push(value.image.url);
            }
            Object.values(value).forEach(walk);
          }
        };
        walk(data);
      } catch (e) {}
    });
    return urls;
  }

  function imageUrl() {
    const candidates = [
      text(document.querySelector('meta[property="og:image"]')),
      text(document.querySelector('meta[name="twitter:image"]')),
      text(document.querySelector('link[rel="image_src"]')),
      ...jsonImages(),
    ];
    for (const url of candidates) {
      if (typeof url === "string" && url.startsWith("https://")) return url;
    }
    const img = document.querySelector('img[itemprop="image"], main img, #landingImage, .product-image img');
    if (img && img.src && img.src.startsWith("https://")) return img.src;
    return "";
  }

  function productName() {
    const raw = (document.querySelector("h1")?.innerText || text(document.querySelector('meta[property="og:title"]')) || document.title || "").trim();
    return raw
      .replace(/\s*[\-|:]\s*(Amazon\.com|Amazon|Newegg|B&H Photo Video|B&H|Best Buy|Micro Center|Walmart|eBay).*$/i, "")
      .replace(/\s+/g, " ")
      .trim();
  }

  function sourceName() {
    const host = location.hostname.replace(/^www\./, "");
    if (host.endsWith("amazon.com")) return "Amazon";
    if (host.endsWith("newegg.com")) return "Newegg";
    if (host.endsWith("bhphotovideo.com")) return "B&H";
    if (host.endsWith("bestbuy.com")) return "Best Buy";
    if (host.endsWith("microcenter.com")) return "Micro Center";
    if (host.endsWith("walmart.com")) return "Walmart";
    if (host.endsWith("ebay.com")) return "eBay";
    return host;
  }

  function csvCell(value) {
    const s = String(value || "");
    return /[",\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  }

  function buildRow() {
    const name = productName();
    const image = imageUrl();
    if (!name || !image) return "";
    return [name, image, location.href, sourceName()].map(csvCell).join(",");
  }

  function showPanel() {
    const existing = document.getElementById("pcparts-image-exporter");
    if (existing) existing.remove();
    const row = buildRow();
    const box = document.createElement("div");
    box.id = "pcparts-image-exporter";
    box.style.cssText = "position:fixed;right:18px;bottom:18px;z-index:2147483647;width:min(560px,calc(100vw - 36px));background:#0f172a;color:#f1f5f9;border:1px solid #334155;border-radius:10px;padding:14px;box-shadow:0 10px 30px rgba(0,0,0,.45);font:13px/1.4 system-ui,sans-serif";
    box.innerHTML = `
      <div style="display:flex;justify-content:space-between;gap:12px;align-items:center;margin-bottom:8px">
        <strong>PC Parts image exporter</strong>
        <button type="button" id="pce-close" style="background:transparent;color:#94a3b8;border:0;font-size:18px;cursor:pointer">×</button>
      </div>
      <div style="color:#94a3b8;margin-bottom:8px">${row ? "Copy this row into modern_images.template.csv." : "No HTTPS product image found on this page."}</div>
      <textarea id="pce-row" readonly style="width:100%;height:76px;background:#1e293b;color:#f1f5f9;border:1px solid #334155;border-radius:6px;padding:8px;font:12px/1.4 ui-monospace,monospace">${row}</textarea>
      <div style="display:flex;gap:8px;margin-top:8px">
        <button type="button" id="pce-copy" style="background:#2563eb;color:#fff;border:0;border-radius:6px;padding:7px 12px;cursor:pointer" ${row ? "" : "disabled"}>Copy CSV row</button>
        <a href="https://pc-parts-an-deals.onrender.com/methodology" target="_blank" rel="noopener" style="color:#60a5fa;align-self:center">How images are used</a>
      </div>`;
    document.body.appendChild(box);
    box.querySelector("#pce-close").onclick = () => box.remove();
    const copy = box.querySelector("#pce-copy");
    if (row) {
      copy.onclick = async () => {
        try {
          if (typeof GM_setClipboard === "function") GM_setClipboard(row);
          else await navigator.clipboard.writeText(row);
          copy.textContent = "Copied";
        } catch (e) {
          box.querySelector("#pce-row").select();
          document.execCommand("copy");
          copy.textContent = "Copied";
        }
      };
    }
  }

  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "Export image";
  button.style.cssText = "position:fixed;right:18px;bottom:18px;z-index:2147483646;background:#2563eb;color:#fff;border:0;border-radius:999px;padding:9px 14px;font:600 12px system-ui,sans-serif;cursor:pointer;box-shadow:0 6px 20px rgba(0,0,0,.35)";
  button.onclick = showPanel;
  document.body.appendChild(button);
})();
