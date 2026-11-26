// UAnalyze 看盤被動側錄 Service Worker（Manifest V3）
// 安全底線：
// 1. 僅在用戶親手點擊擴充圖示時掛載該單一優分析分頁；再點一下即匯出並立刻卸載。
// 2. 絕不發送任何額外網路請求，絕不讀取 cookies、localStorage 或 Request/Response Headers。
// 3. 僅保留白名單資料端點的純 JSON 回應本體，嚴格排除所有帳密／權杖／個人端點。

const SKIP_BODY_RE = /auth|token|login|logout|session|user|member|profile|account|payment/i;
const ALLOWED_PATH_PATTERNS = [
  /\/EPSRevenueConsensusEstimate\//,
  /\/QEPSRevenueConsensusEstimateRoute\//,
  /\/EPSGrowthRankings/,
  /\/OrderVisibilitySingleRankings/,
  /\/DynamicTable2_120HighRankings/,
  /\/DynamicTable2_240HighRankings/,
  /\/api\/guides\//,
  /\/api\/stock-questions/,
  /\/StockComparisonStockPool\//,
];

// tabId -> { items: Map<url, {url, status, captured_at, body}>, pending: Map<requestId, {url, status}>, failedReads: number }
const sessions = new Map();
const MAX_DATAURL_JSON_BYTES = 1_200_000; // 超過 1.2MB 自動分片下載，避免瀏覽器 data URL 長度上限

function decodeResponseBody(rawBody, base64Encoded) {
  if (!base64Encoded) return rawBody;
  const bin = atob(rawBody);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    bytes[i] = bin.charCodeAt(i);
  }
  return new TextDecoder("utf-8").decode(bytes);
}

function utf8ToBase64(str) {
  const bytes = new TextEncoder().encode(str);
  const chunk = 0x8000;
  let bin = "";
  for (let i = 0; i < bytes.length; i += chunk) {
    bin += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(bin);
}

function isAllowedUaDataUrl(rawUrl) {
  try {
    const u = new URL(rawUrl);
    if (!(u.hostname === "uanalyze.com.tw" || u.hostname.endsWith(".uanalyze.com.tw"))) {
      return false;
    }
    if (SKIP_BODY_RE.test(rawUrl)) {
      return false;
    }
    return ALLOWED_PATH_PATTERNS.some((re) => re.test(rawUrl));
  } catch {
    return false;
  }
}

function updateBadge(tabId, text, color) {
  chrome.action.setBadgeText({ tabId, text });
  if (color) {
    chrome.action.setBadgeBackgroundColor({ tabId, color });
  }
}

function splitItemsBySize(allItems, capturedAt, failedReads) {
  const batches = [];
  let cur = [];
  let curBytes = 256;
  for (const item of allItems) {
    const est = new TextEncoder().encode(JSON.stringify(item)).length + 2;
    if (cur.length > 0 && curBytes + est > MAX_DATAURL_JSON_BYTES) {
      batches.push(cur);
      cur = [];
      curBytes = 256;
    }
    cur.push(item);
    curBytes += est;
  }
  if (cur.length > 0) batches.push(cur);
  return batches.map((items, idx) => ({
    format: "ua_passive_capture_v1",
    captured_at: capturedAt,
    zero_extra_requests: true,
    part: idx + 1,
    total_parts: batches.length,
    failed_body_reads: failedReads,
    items,
  }));
}

async function exportAndStop(tabId, { forceCleanup = false } = {}) {
  const sess = sessions.get(tabId);
  if (!sess) return;

  const allItems = Array.from(sess.items.values());
  if (allItems.length === 0) {
    sessions.delete(tabId);
    try { await chrome.debugger.detach({ tabId }); } catch {}
    updateBadge(tabId, "", "#555555");
    return;
  }

  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  const payloads = splitItemsBySize(allItems, now.toISOString(), sess.failedReads || 0);

  try {
    for (let i = 0; i < payloads.length; i++) {
      const jsonText = JSON.stringify(payloads[i]);
      const dataUrl = "data:application/json;base64," + utf8ToBase64(jsonText);
      const suffix = payloads.length > 1 ? `-part${i + 1}` : "";
      await chrome.downloads.download({
        url: dataUrl,
        filename: `ua-capture-${stamp}${suffix}.json`,
        saveAs: false,
      });
    }
    // 確認所有下載均已成功交給瀏覽器後，才清空 session 並卸載偵錯器（防下載失敗遺失側錄資料）
    sessions.delete(tabId);
    try { await chrome.debugger.detach({ tabId }); } catch {}
    updateBadge(tabId, "", "#555555");
  } catch (err) {
    console.error("UAnalyze passive capture export failed:", err);
    if (forceCleanup) {
      sessions.delete(tabId);
    } else {
      updateBadge(tabId, "ERR", "#b2372a");
    }
  }
}

chrome.action.onClicked.addListener(async (tab) => {
  if (!tab || !tab.id) return;
  const tabId = tab.id;

  if (sessions.has(tabId)) {
    await exportAndStop(tabId);
    return;
  }

  const tabUrl = tab.url || "";
  let hostOk = false;
  try {
    const h = new URL(tabUrl).hostname;
    hostOk = h === "uanalyze.com.tw" || h.endsWith(".uanalyze.com.tw");
  } catch {
    hostOk = false;
  }
  if (!hostOk) {
    updateBadge(tabId, "NO", "#b2372a");
    setTimeout(() => updateBadge(tabId, "", "#555555"), 2000);
    return;
  }

  try {
    await chrome.debugger.attach({ tabId }, "1.3");
    await chrome.debugger.sendCommand({ tabId }, "Network.enable", {
      maxTotalBufferSize: 50 * 1024 * 1024,
      maxResourceBufferSize: 10 * 1024 * 1024,
    });
    sessions.set(tabId, { items: new Map(), pending: new Map(), failedReads: 0 });
    updateBadge(tabId, "REC", "#236c48");
  } catch (err) {
    console.warn("UAnalyze passive capture attach failed:", err);
    updateBadge(tabId, "ERR", "#b2372a");
  }
});

chrome.debugger.onEvent.addListener((source, method, params) => {
  const tabId = source.tabId;
  const sess = sessions.get(tabId);
  if (!sess) return;

  if (method === "Network.responseReceived") {
    const resp = params.response || {};
    if (resp.status === 200 && isAllowedUaDataUrl(resp.url)) {
      sess.pending.set(params.requestId, { url: resp.url, status: resp.status });
    }
  } else if (method === "Network.loadingFinished") {
    const meta = sess.pending.get(params.requestId);
    if (!meta) return;
    sess.pending.delete(params.requestId);
    chrome.debugger.sendCommand(
      { tabId },
      "Network.getResponseBody",
      { requestId: params.requestId },
      (res) => {
        if (chrome.runtime.lastError || !res || !res.body) {
          sess.failedReads += 1;
          updateBadge(tabId, `${sess.items.size}!`, "#966010");
          return;
        }
        try {
          const text = decodeResponseBody(res.body, !!res.base64Encoded);
          const body = JSON.parse(text);
          sess.items.set(meta.url, {
            url: meta.url,
            status: meta.status,
            captured_at: new Date().toISOString(),
            body,
          });
          const label = sess.failedReads > 0 ? `${sess.items.size}!` : String(sess.items.size);
          updateBadge(tabId, label, sess.failedReads > 0 ? "#966010" : "#236c48");
        } catch {
          sess.failedReads += 1;
          updateBadge(tabId, `${sess.items.size}!`, "#966010");
        }
      }
    );
  }
});

chrome.debugger.onDetach.addListener((source) => {
  if (source.tabId && sessions.has(source.tabId)) {
    exportAndStop(source.tabId, { forceCleanup: true });
  }
});

chrome.tabs.onRemoved.addListener((tabId) => {
  if (sessions.has(tabId)) {
    exportAndStop(tabId, { forceCleanup: true });
  }
});
