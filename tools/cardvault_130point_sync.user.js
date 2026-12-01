// ==UserScript==
// @name         Card Vault × 130point 海外实售一键同步伴侣
// @namespace    http://192.168.100.200:8088/
// @version      1.2.0
// @description  常驻不消失 + 单行直传：在 130point 搜索结果每一行旁生成「⚡ 存入 Card Vault」按钮（兼容 cards.130point.com 内嵌框架与 eBay 详情页），点一下即把真实成交价与 eBay 链接存入群晖！
// @author       Card Vault
// @match        *://130point.com/*
// @match        *://*.130point.com/*
// @match        https://www.ebay.com/itm/*
// @match        http://192.168.100.200:8088/*
// @downloadURL  http://192.168.100.200:8088/api/tampermonkey/130point.user.js
// @updateURL    http://192.168.100.200:8088/api/tampermonkey/130point.user.js
// @grant        GM_xmlhttpRequest
// @grant        GM_setValue
// @grant        GM_getValue
// @connect      192.168.100.200
// @connect      localhost
// @connect      127.0.0.1
// @run-at       document-end
// ==/UserScript==

(function () {
  'use strict';

  const VAULT_BASE = 'http://192.168.100.200:8088';
  const host = window.location.hostname.toLowerCase();

  // 1) 在 Card Vault 本站记录当前打开详情的卡片 ID，供跨标签页一键归档
  if (host === '192.168.100.200' || host === 'localhost' || host === '127.0.0.1') {
    if (window !== window.top) return;
    setInterval(() => {
      try {
        const w = typeof unsafeWindow !== 'undefined' ? unsafeWindow : window;
        if (w.DETAIL_CID) {
          const card = (w.CARD_CACHE && w.CARD_CACHE[w.DETAIL_CID]) || {};
          GM_setValue('cv_active_card', JSON.stringify({
            cid: w.DETAIL_CID,
            player: card.player || '',
            ts: Date.now()
          }));
        }
      } catch (_) {}
    }, 800);
    return;
  }

  // 若是无关小型广告 iframe 则跳过（保留主窗口与 130point 搜索结果所在的同域 iframe）
  if (window !== window.top && !host.includes('130point.com')) return;

  function getActiveCard() {
    try {
      const h = (window.location.hash || '').replace(/^#/, '');
      if (h) {
        const sp = new URLSearchParams(h);
        if (sp.get('cv_cid')) return { cid: sp.get('cv_cid'), player: sp.get('cv_cid') };
      }
      const raw = GM_getValue('cv_active_card', '');
      if (raw) {
        const d = JSON.parse(raw);
        if (d && d.cid && (Date.now() - (d.ts || 0)) < 3600000) return d;
      }
    } catch (_) {}
    return { cid: '', player: '' };
  }

  function parseRowItem(row) {
    const clone = row.cloneNode(true);
    clone.querySelectorAll('s, strike, del, .STRIKETHROUGH, [style*="line-through"], .cv-row-btn').forEach(el => el.remove());
    const rawText = (clone.innerText || clone.textContent || '').replace(/\s+/g, ' ').trim();
    if (!rawText || rawText.length < 10) return null;

    const clean = rawText.replace(/(?:List\s*Price|Original\s*Price|Asking\s*Price)\s*[:：]?\s*(?:[A-Z]{1,3}\s*)?\$?\s*[0-9,]+(?:\.\d+)?\s*(?:USD|GBP|EUR|CAD|AUD)?/gi, ' ');
    const a = row.querySelector('a[href*="ebay."]');
    const href = a ? a.href : '';
    const idMatch = href.match(/\/itm\/(?:[^/?#]+\/)?(\d{9,15})|[?&]item=(\d{9,15})/);
    const itemId = idMatch ? (idMatch[1] || idMatch[2]) : '';

    let title = '';
    const titleEl = row.querySelector('#titleText a, .titleText a, td:nth-child(2) a, b a, a[href*="ebay."]');
    if (titleEl && (titleEl.textContent || '').trim().length > 8) {
      title = titleEl.textContent.trim();
    } else {
      title = rawText.slice(0, 120);
    }

    let priceUsd = 0;
    const approxM = clean.match(/Approx\.?\s*[:：]?\s*(?:US\s*)?\$?\s*([0-9][0-9,]*(?:\.\d+)?)\s*USD\b/i);
    const boM = clean.match(/(?:Best\s*Offer(?:\s*Accepted)?|Accepted\s*Price|Sale\s*Price|Sold\s*(?:For|Price)?|Winning\s*Bid|Price)\s*[:：]?\s*(?:(?:US\s*\$|\$|USD)\s*([0-9][0-9,]*(?:\.\d+)?)|([0-9][0-9,]*(?:\.\d+)?)\s*USD\b)/i);
    const usdM = clean.match(/(?:US\s*\$\s*|\$\s*|\bUSD\s*)([0-9][0-9,]*(?:\.\d+)?)|([0-9][0-9,]*(?:\.\d+)?)\s*USD\b/i);
    const picked = (approxM && approxM[1]) || (boM && (boM[1] || boM[2])) || (usdM && (usdM[1] || usdM[2])) || '';
    if (picked) priceUsd = parseFloat(picked.replace(/,/g, '')) || 0;
    if (!(priceUsd > 0)) return null;

    let soldDate = '';
    const dm = rawText.match(/(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)?\s*(\d{1,2}\s+[A-Za-z]{3,9}\s+20\d{2}|[A-Za-z]{3,9}\s+\d{1,2},?\s+20\d{2}|20\d{2}-\d{2}-\d{2})/i);
    if (dm) soldDate = dm[1].trim();

    return {
      item_id: itemId ? ('ebay-' + itemId) : '',
      title: title,
      price_usd: priceUsd,
      currency: 'USD',
      sold_date: soldDate,
      sale_type: /best\s*offer/i.test(rawText) ? 'best_offer' : (/bids?/i.test(rawText) ? 'auction' : 'sold'),
      url: itemId ? ('https://www.ebay.com/itm/' + itemId) : href.split('?')[0]
    };
  }

  function sendSingleItem(item, btnEl) {
    const active = getActiveCard();
    if (!active.cid) {
      const manualCid = prompt('请输入要绑定的 Card Vault 卡片 ID（或者先在 Card Vault 点开那张卡的详情窗即可自动记住）：', '');
      if (!manualCid) return;
      active.cid = manualCid.trim();
    }
    const oldTxt = btnEl.textContent;
    btnEl.textContent = '⏳ 录入中...';
    btnEl.disabled = true;
    GM_xmlhttpRequest({
      method: 'POST',
      url: VAULT_BASE + '/api/sales/import-130point',
      headers: { 'Content-Type': 'application/json' },
      data: JSON.stringify({
        card_id: active.cid,
        items: [item],
        strict_filter: false,
        adopt_valuation: true
      }),
      onload: function (res) {
        btnEl.disabled = false;
        try {
          const d = JSON.parse(res.responseText || '{}');
          if (res.status >= 200 && res.status < 300 && d.status === 'success') {
            btnEl.textContent = `✅ 已存 $${item.price_usd} (¥${d.updated_est_rmb || Math.round(item.price_usd * d.fx_rate)})`;
            btnEl.style.background = '#16a34a';
          } else {
            btnEl.textContent = '❌ ' + (d.detail || res.status);
          }
        } catch (e) {
          btnEl.textContent = oldTxt;
        }
      },
      onerror: function () {
        btnEl.disabled = false;
        btnEl.textContent = '❌ 连接群晖失败';
      }
    });
  }

  // 每秒巡检：1) 在 130point 搜索结果每一行挂上「⚡ 存入 Card Vault」按钮；2) 挂载在 <html> 根节点防被框架重绘清掉
  setInterval(() => {
    if (host.includes('130point.com')) {
      const links = document.querySelectorAll('a[href*="ebay."][href*="/itm/"], a[href*="ebay."][href*="item="]');
      links.forEach(a => {
        const row = a.closest('tr') || a.closest('.dRow') || a.closest('.row') || a.parentElement?.parentElement;
        if (!row || row.querySelector('.cv-row-btn')) return;
        const item = parseRowItem(row);
        if (!item) return;
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'cv-row-btn';
        btn.textContent = `⚡ 存入 Card Vault ($${item.price_usd})`;
        btn.style.cssText = 'margin-left:8px;background:#0284c7;color:#fff;border:none;border-radius:5px;padding:2px 8px;font-size:12px;font-weight:600;cursor:pointer;';
        btn.addEventListener('click', (e) => {
          e.preventDefault();
          e.stopPropagation();
          sendSingleItem(item, btn);
        });
        a.insertAdjacentElement('afterend', btn);
      });
    }
  }, 1000);
})();
