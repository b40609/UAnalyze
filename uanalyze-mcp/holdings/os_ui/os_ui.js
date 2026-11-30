/* UAnalyze OS 個人化層：個人化抽屜、月／年報酬熱力矩陣、個股四問＋價位梯、五合一風險與凱利計算器。
 * 全部是字串渲染器（回傳 HTML），可直接塞進各模板既有的 template string 流程；顏色一律走 CSS 變數，
 * 切換底色／輔色／漲跌慣例時不必重畫 DOM。canvas 圖表請監聽 window 的 ua-os-change 事件後重畫。 */
(function () {
  'use strict';
  var OS = window.UAOS;
  if (!OS || OS.renderHeatmap) return;
  var META = OS.meta;

  var esc = function (s) {
    return String(s === null || s === undefined ? '' : s).replace(/[&<>"']/g, function (m) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[m];
    });
  };
  var isNum = function (v) { return typeof v === 'number' && isFinite(v); };
  var pct = function (v, nd, sign) {
    if (!isNum(v)) return '—';
    var s = v.toFixed(nd === undefined ? 2 : nd);
    return (sign !== false && v > 0 ? '+' : '') + s + '%';
  };
  var money = function (v, nd) {
    if (!isNum(v)) return '—';
    return v.toLocaleString('zh-TW', { minimumFractionDigits: nd || 0, maximumFractionDigits: nd || 0 });
  };
  var num = function (v, nd) {
    if (!isNum(v)) return '—';
    return v.toLocaleString('zh-TW', { minimumFractionDigits: nd === undefined ? 2 : nd, maximumFractionDigits: nd === undefined ? 2 : nd });
  };
  var byId = function (list, id) {
    for (var i = 0; i < list.length; i++) if (list[i].id === id) return list[i];
    return null;
  };

  var GEAR_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>';

  /** 個人化入口按鈕（各頁頁首放這顆；找不到時自動補一顆浮動在右上）。 */
  OS.gearHtml = function (extraClass) {
    return '<button type="button" class="ua-os-gear' + (extraClass ? ' ' + esc(extraClass) : '') +
      '" data-ua-os-open aria-haspopup="dialog" aria-label="外觀與漲跌色設定" title="外觀與漲跌色設定">' +
      GEAR_SVG + '<span class="ua-os-lbl">外觀</span><span class="ua-os-dot" aria-hidden="true"></span></button>';
  };

  // ── 個人化抽屜 ─────────────────────────────────────────────────────────
  var layer = null;
  var opener = null;
  var prevOverflow = '';

  function optHtml(kind, item, inner) {
    return '<button type="button" class="ua-os-opt" data-ua-os-kind="' + kind + '" data-ua-os-val="' + esc(item.id) +
      '" aria-pressed="false">' + inner + '</button>';
  }
  function drawerHtml() {
    var presets = META.presets.map(function (p) {
      var s = byId(META.surfaces, p.tone), a = byId(META.accents, p.accent), c = byId(META.conventions, p.conv);
      return optHtml('preset', p,
        '<span class="ua-os-mini" style="background:' + esc(s.bg) + '"><b style="background:' + esc(s.raised) + '"></b>' +
        '<b style="background:' + esc(a.hex) + ';width:60%"></b><b style="background:linear-gradient(90deg,' + esc(c.up) + ' 50%,' + esc(c.down) + ' 50%)"></b></span>' +
        '<span class="tx"><span class="t">' + esc(p.name) + '</span><span class="d">' + esc(p.desc) + '</span></span>');
    }).join('');
    var tones = META.surfaces.map(function (s) {
      return optHtml('tone', s, '<span class="ua-os-sw" style="background:' + esc(s.bg) + ';box-shadow:inset 0 -6px 0 ' + esc(s.raised) + '"></span>' +
        '<span class="tx"><span class="t">' + esc(s.name) + '</span><span class="d">' + esc(s.desc) + '</span></span>');
    }).join('');
    var accents = META.accents.map(function (a) {
      return optHtml('accent', a, '<span class="ua-os-sw round" style="background:' + esc(a.hex) + '"></span><span class="t">' + esc(a.name) + '</span>');
    }).join('');
    var convs = META.conventions.map(function (c) {
      return optHtml('conv', c, '<span class="ua-os-pair" aria-hidden="true"><i style="background:' + esc(c.up) + '"></i><i style="background:' + esc(c.down) + '"></i></span>' +
        '<span class="tx"><span class="t">' + esc(c.name) + '</span></span>');
    }).join('');
    return '<div class="ua-os-scrim" data-ua-os-close></div>' +
      '<aside class="ua-os-drawer" role="dialog" aria-modal="true" aria-labelledby="uaOsTitle" tabindex="-1">' +
      '<div class="ua-os-dh"><h2 id="uaOsTitle">外觀與漲跌色</h2><button type="button" class="ua-os-x" data-ua-os-close>關閉</button></div>' +
      '<div class="ua-os-body">' +
      '<section class="ua-os-sec"><h3>目前組合</h3><div class="ua-os-preview"><div><div class="pv-name" data-ua-os-pv-name></div>' +
      '<div class="pv-sub" data-ua-os-pv-sub></div></div><div class="pv-chips"><span class="ua-os-chip up">+2.35%</span>' +
      '<span class="ua-os-chip down">-1.80%</span><span class="ua-os-chip acc">輔色</span></div></div></section>' +
      '<section class="ua-os-sec"><h3>快速組合</h3><div class="ua-os-list">' + presets + '</div></section>' +
      '<section class="ua-os-sec"><h3>底色</h3><div class="ua-os-grid">' + tones + '</div></section>' +
      '<section class="ua-os-sec"><h3>輔色</h3><div class="ua-os-grid cols4 ua-os-cols4">' + accents + '</div></section>' +
      '<section class="ua-os-sec"><h3>漲跌色慣例</h3><div class="ua-os-list">' + convs + '</div>' +
      '<p class="ua-os-note">只影響價格與報酬的漲跌方向色；通過／未過、警示等判斷色固定不變。</p></section>' +
      '<div class="ua-os-foot"><span>設定只存在這台瀏覽器；讀不到時照「台股墨黑紅漲」顯示。</span>' +
      '<button type="button" class="ua-os-reset" data-ua-os-reset>還原預設</button></div>' +
      '</div></aside>';
  }
  function syncDrawer() {
    if (!layer) return;
    var st = OS.get();
    var btns = layer.querySelectorAll('[data-ua-os-kind]');
    for (var i = 0; i < btns.length; i++) {
      var b = btns[i], k = b.getAttribute('data-ua-os-kind'), v = b.getAttribute('data-ua-os-val'), on;
      if (k === 'preset') {
        var p = byId(META.presets, v);
        on = !!p && p.tone === st.tone && p.accent === st.accent && p.conv === st.conv;
      } else {
        on = st[k] === v;
      }
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    }
    var s = byId(META.surfaces, st.tone), a = byId(META.accents, st.accent), c = byId(META.conventions, st.conv);
    var nm = layer.querySelector('[data-ua-os-pv-name]');
    var sub = layer.querySelector('[data-ua-os-pv-sub]');
    if (nm) nm.textContent = s.name + '・' + a.name;
    if (sub) sub.textContent = c.name;
  }
  function focusables() {
    return layer ? Array.prototype.slice.call(layer.querySelectorAll('button:not([disabled])')) : [];
  }
  function onKey(e) {
    if (!layer || layer.hidden) return;
    if (e.key === 'Escape') { e.preventDefault(); close(); return; }
    if (e.key === 'Tab') {
      var f = focusables();
      if (!f.length) return;
      var first = f[0], last = f[f.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  }
  function open(from) {
    if (!layer) {
      layer = document.createElement('div');
      layer.className = 'ua-os-layer';
      layer.hidden = true;
      layer.innerHTML = drawerHtml();
      document.body.appendChild(layer);
      layer.addEventListener('click', function (e) {
        var t = e.target.closest ? e.target.closest('[data-ua-os-kind],[data-ua-os-close],[data-ua-os-reset]') : null;
        if (!t) return;
        if (t.hasAttribute('data-ua-os-close')) { close(); return; }
        if (t.hasAttribute('data-ua-os-reset')) { OS.reset(); return; }
        var k = t.getAttribute('data-ua-os-kind'), v = t.getAttribute('data-ua-os-val');
        if (k === 'preset') OS.applyPreset(v);
        else { var patch = {}; patch[k] = v; OS.set(patch); }
      });
    }
    opener = from || null;
    syncDrawer();
    layer.hidden = false;
    prevOverflow = document.documentElement.style.overflow;
    document.documentElement.style.overflow = 'hidden';
    // 下一個影格再加 class，讓滑入動畫生效
    requestAnimationFrame(function () {
      layer.classList.add('ua-os-open');
      var pressed = layer.querySelector('.ua-os-opt[aria-pressed="true"]') || layer.querySelector('.ua-os-x');
      if (pressed) pressed.focus({ preventScroll: true });
    });
    document.addEventListener('keydown', onKey, true);
  }
  function close() {
    if (!layer || layer.hidden) return;
    layer.classList.remove('ua-os-open');
    layer.hidden = true;
    document.documentElement.style.overflow = prevOverflow;
    document.removeEventListener('keydown', onKey, true);
    if (opener && document.contains(opener)) opener.focus({ preventScroll: true });
  }
  OS.openPanel = open;
  OS.closePanel = close;
  OS.onChange(syncDrawer);

  document.addEventListener('click', function (e) {
    var t = e.target && e.target.closest ? e.target.closest('[data-ua-os-open]') : null;
    if (t) { e.preventDefault(); open(t); }
  });

  function ensureEntry() {
    var slots = document.querySelectorAll('[data-ua-os-slot]');
    for (var i = 0; i < slots.length; i++) {
      if (!slots[i].querySelector('[data-ua-os-open]')) slots[i].innerHTML = OS.gearHtml();
    }
    if (!document.querySelector('[data-ua-os-open]') && document.body) {
      var holder = document.createElement('div');
      holder.innerHTML = OS.gearHtml('is-floating');
      document.body.appendChild(holder.firstChild);
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ensureEntry);
  else ensureEntry();

  // ── 月／年報酬熱力矩陣 ─────────────────────────────────────────────────
  var MONTHS = ['1月', '2月', '3月', '4月', '5月', '6月', '7月', '8月', '9月', '10月', '11月', '12月'];
  function heatScale(values) {
    var a = values.filter(isNum).map(Math.abs).sort(function (x, y) { return x - y; });
    if (!a.length) return 1;
    var q = a[Math.min(a.length - 1, Math.floor(a.length * 0.9))];
    return Math.max(q, 0.5);
  }
  function heatCell(v, scale, extra, title, cls) {
    if (!isNum(v)) return '<td class="na' + (cls ? ' ' + cls : '') + '">–</td>';
    var h = 0.1 + 0.55 * Math.min(1, Math.abs(v) / scale);
    var s = v > 0 ? 'up' : (v < 0 ? 'down' : '');
    return '<td class="c' + (extra ? ' ' + extra : '') + (cls ? ' ' + cls : '') + '"' + (s ? ' data-s="' + s + '"' : '') +
      ' style="--heat:' + (s ? h.toFixed(3) : '0') + '"' + (title ? ' title="' + esc(title) + '"' : '') + '>' + pct(v, 2) + '</td>';
  }
  /**
   * matrix：holdings/monthly_returns.py 的 compute_monthly_returns() 輸出。
   * opts：{ title, sub, maxYears, howExtra }
   */
  OS.renderHeatmap = function (matrix, opts) {
    opts = opts || {};
    var title = opts.title || '月／年報酬熱力矩陣';
    if (!matrix || !matrix.ready || !(matrix.rows || []).length) {
      return '<div class="ua-hm"><div class="ua-hm-head"><h3>' + esc(title) + '</h3></div><p class="ua-os-note">無資料，無法計算月報酬。</p></div>';
    }
    var rows = matrix.rows.slice(0, opts.maxYears || matrix.rows.length);
    var mvals = [], yvals = [];
    rows.forEach(function (r) {
      r.months.forEach(function (c) { if (isNum(c.return_pct)) mvals.push(c.return_pct); });
      if (isNum(r.ytd_pct)) yvals.push(r.ytd_pct);
    });
    var ms = heatScale(mvals), ys = heatScale(yvals);
    var body = rows.map(function (r) {
      var tds = r.months.map(function (c) {
        if (!isNum(c.return_pct)) return '<td class="na">–</td>';
        var t = r.year + '-' + (c.month < 10 ? '0' : '') + c.month + '：' + pct(c.return_pct) +
          (c.start_date ? '（' + c.start_date + ' → ' + c.end_date + '，' + c.points + ' 個交易日）' : '') +
          (c.incomplete ? '。不完整月份：' + (c.incomplete_reason || '') + '，不計入底部統計' : '');
        return heatCell(c.return_pct, ms, c.incomplete ? 'inc' : '', t);
      }).join('');
      var yt = r.year + ' 全年：' + pct(r.ytd_pct) + (r.ytd_partial ? '（含不完整月份或未滿 12 個月）' : '');
      return '<tr><td class="yr">' + esc(r.year) + '</td>' + tds + heatCell(r.ytd_pct, ys, r.ytd_partial ? 'inc' : '', yt, 'ytd') + '</tr>';
    }).join('');
    var sm = matrix.summary || [];
    var foot = function (label, key, fmtFn) {
      return '<tr><th>' + label + '</th>' + sm.map(function (s) {
        var v = s[key];
        var cls = key === 'avg_pct' || key === 'median_pct' ? (v > 0 ? 'up' : (v < 0 ? 'down' : '')) : '';
        return '<td class="' + cls + '">' + fmtFn(v, s) + '</td>';
      }).join('') + '<td class="ytd">' + fmtFn(key === 'avg_pct' ? matrix.overall_avg_pct : key === 'median_pct' ? matrix.overall_median_pct :
        key === 'win_rate_pct' ? matrix.overall_win_rate_pct : matrix.total_complete_months, null, true) + '</td></tr>';
    };
    var tfoot = foot('平均', 'avg_pct', function (v) { return pct(v); }) +
      foot('中位數', 'median_pct', function (v) { return pct(v); }) +
      foot('上漲比例', 'win_rate_pct', function (v) { return isNum(v) ? v.toFixed(0) + '%' : '—'; }) +
      foot('樣本月數', 'sample_count', function (v) { return isNum(v) ? String(v) : '0'; });
    var meta = esc(matrix.from || '') + ' ～ ' + esc(matrix.to || '') + '｜完整月 ' + matrix.total_complete_months +
      ' 個、不完整 ' + matrix.total_incomplete_months + ' 個' + (rows.length < matrix.rows.length ? '｜顯示最近 ' + rows.length + ' 年' : '');
    return '<div class="ua-hm">' +
      '<div class="ua-hm-head"><h3>' + esc(title) + '</h3><span class="meta">' + meta + '</span></div>' +
      (opts.sub ? '<p class="ua-os-note" style="margin:-4px 0 8px">' + esc(opts.sub) + '</p>' : '') +
      '<div class="ua-hm-scroll" tabindex="0" role="region" aria-label="' + esc(title) + '"><table><thead><tr><th class="yr">年度</th>' +
      MONTHS.map(function (m) { return '<th>' + m + '</th>'; }).join('') + '<th class="ytd">全年</th></tr></thead>' +
      '<tbody>' + body + '</tbody><tfoot>' + tfoot + '</tfoot></table></div>' +
      '<div class="ua-hm-legend"><span class="k"><i class="u"></i>上漲（色深＝幅度大）</span><span class="k"><i class="d"></i>下跌</span>' +
      '<span class="k"><i class="inc"></i>虛線＝不完整月份，不計入底部統計</span></div>' +
      '<details class="ua-how"><summary>怎麼算</summary><div class="body">' + esc(matrix.method || '') +
      (matrix.basis ? '<br>資料口徑：' + esc(matrix.basis) : '') + (opts.howExtra ? '<br>' + esc(opts.howExtra) : '') +
      '<br>底部統計只用完整月份：平均 = 該月各年報酬加總 ÷ 樣本數；上漲比例 = 報酬 > 0 的年數 ÷ 樣本數。</div></details>' +
      '</div>';
  };

  // ── 個股四問決策總覽＋垂直關鍵價位梯 ─────────────────────────────────────
  OS.renderBrief = function (brief, opts) {
    opts = opts || {};
    if (!brief || !brief.ready) {
      return '<div class="ua-os-note">這檔沒有足夠的還原價、籌碼或估值資料，無法產出四問總覽。</div>';
    }
    var qs = (brief.questions || []).map(function (q, idx) {
      var segs = '';
      for (var i = 0; i < (q.total || 0); i++) segs += '<i class="' + (i < q.passed ? 'on' : '') + '"></i>';
      var conds = (q.conditions || []).map(function (c) {
        var cls = c.ok === true ? 'y' : (c.ok === false ? 'n' : 'u');
        var mk = c.ok === true ? '✓' : (c.ok === false ? '✗' : '－');
        var sr = c.ok === true ? '成立' : (c.ok === false ? '不成立' : '無資料');
        return '<li class="' + cls + '"><span class="mk" aria-hidden="true">' + mk + '</span><span><span class="lb">' + esc(c.label) +
          '<span class="sr-only" style="position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)">（' + sr + '）</span></span>' +
          '<span class="dt">' + esc(c.detail) + '</span></span></li>';
      }).join('');
      return '<article class="ua-q' + (q.ready ? '' : ' na') + '">' +
        '<div class="ua-q-top"><h4><span class="n">Q' + (idx + 1) + '</span>' + esc(q.title) + '</h4>' +
        '<span class="ua-q-cnt">' + (q.total ? q.passed + '<small> / ' + q.total + ' 條件成立</small>' : '<small>無資料</small>') + '</span></div>' +
        (q.total ? '<div class="ua-q-bar" aria-hidden="true">' + segs + '</div>' : '') +
        '<p class="ua-q-st">' + esc(q.status) + '</p><ul>' + conds + '</ul>' +
        '<p class="ua-q-fz"><b>證偽條件</b>：' + esc(q.falsify) + '</p></article>';
    }).join('');
    var lad = brief.ladder || {};
    var atr = lad.atr || {};
    var rungs = (lad.levels || []).map(function (lv) {
      var cur = lv.kind === 'current';
      var ds = cur ? '基準' : pct(lv.distance_pct);
      var dcls = cur ? '' : (lv.distance_pct > 0 ? 'up' : (lv.distance_pct < 0 ? 'down' : ''));
      var sub = esc(lv.date || '') + (isNum(lv.distance_atr) ? '・' + (lv.distance_atr > 0 ? '+' : '') + lv.distance_atr.toFixed(1) + ' 倍 ATR' : '');
      return '<li class="ua-rung ' + esc(cur ? 'cur' : lv.kind) + '" title="' + esc(lv.detail || '') + '">' +
        '<span class="lb">' + esc(lv.label) + '</span><span class="px">' + num(lv.price) + '</span>' +
        '<span class="sub">' + sub + '</span><span class="ds ' + dcls + '">' + ds + '</span></li>';
    }).join('');
    var ladder = '<section class="ua-ladder" aria-label="垂直關鍵價位梯"><div class="ua-ladder-h"><h4>垂直關鍵價位梯</h4>' +
      '<span class="meta">ATR' + esc(atr.window || 14) + ' ' + num(atr.value) + '（' + pct(atr.pct, 2, false) + '）</span></div>' +
      (rungs ? '<ol class="ua-rungs">' + rungs + '</ol>' : '<p class="ua-os-note">無還原價資料。</p>') +
      '<p class="ua-ladder-foot">由高到低排列；百分比＝該價位相對現價的距離，「倍 ATR」＝距離 ÷ ATR。ATR 算法：' + esc(atr.method || '—') +
      '。價位全部由還原收盤與高低價算出，不是預測。</p></section>';
    return '<div class="ua-brief-wrap">' +
      '<div class="ua-brief-h"><h3>' + esc(opts.title || '個股四問決策總覽') + '</h3><span class="meta">' + esc(brief.code) + ' ' + esc(brief.name) +
      '｜截至 ' + esc(brief.as_of || '—') + '｜' + esc(brief.price_basis || '') + '</span></div>' +
      '<div class="ua-brief"><div class="ua-qs">' + qs + '</div>' + ladder + '</div>' +
      '<p class="ua-brief-note">' + esc(brief.note || '') + '</p></div>';
  };

  // ── 五合一風險與凱利計算器 ─────────────────────────────────────────────
  var RISK_KEY = 'ua_risk_calc_v1';
  var RISK_DEFAULTS = { capital: '1000000', entry: '100', riskExit: '92', profitExit: '120', winRatePct: '45',
    feeDiscount: '1', tradeType: 'stock', riskPerTradePct: '1', minFee: '20' };
  var riskState = (function () {
    var s = {};
    for (var k in RISK_DEFAULTS) s[k] = RISK_DEFAULTS[k];
    try {
      var raw = window.localStorage.getItem(RISK_KEY);
      var saved = raw ? JSON.parse(raw) : null;
      if (saved && typeof saved === 'object') for (var k2 in RISK_DEFAULTS) if (typeof saved[k2] === 'string') s[k2] = saved[k2];
    } catch (e) { /* 讀不到就用示範數字 */ }
    return s;
  })();
  function saveRisk() {
    try { window.localStorage.setItem(RISK_KEY, JSON.stringify(riskState)); } catch (e) { /* 存不了就只留在記憶體 */ }
  }
  function riskOutHtml() {
    var M = window.UARiskMath;
    if (!M) return '<p class="ua-risk-err">計算模組沒有載入。</p>';
    var r = M.computeRiskPlan(riskState);
    if (!r.ok) return '<p class="ua-risk-err">' + r.errors.map(esc).join('<br>') + '</p>';
    var sz = r.sizing;
    var lotsTxt = sz.wholeLots > 0 ? sz.wholeLots + ' 張' + (sz.oddShares ? '＋零股 ' + money(sz.oddShares) + ' 股' : '') : '零股 ' + money(sz.oddShares) + ' 股';
    var warn = '';
    if (r.negativeEdge) {
      warn = '<p class="ua-risk-warn">依你填的勝率與價位，含成本每筆期望值 ' + r.expectancyR.toFixed(3) + ' R（<= 0），凱利公式算出的比例為 0%。下方股數只是把「每筆風險比例」換算成股數的算術結果。</p>';
    } else if (sz.cappedByCash) {
      warn = '<p class="ua-risk-warn">依每筆風險比例可買 ' + money(sz.sharesByRisk) + ' 股，但資金只夠 ' + money(sz.sharesByCash) + ' 股，股數以資金上限計。</p>';
    }
    var cd = r.costDetail;
    var costRow = function (label, c) {
      if (!c) return '';
      return '<tr><td>' + label + '</td><td>' + money(c.buyFee) + '</td><td>' + money(c.sellFee) + '</td><td>' + money(c.tax) + '</td><td>' +
        money(c.total) + '</td><td class="' + (c.pnl > 0 ? 'up' : (c.pnl < 0 ? 'down' : '')) + '" style="color:var(--' + (c.pnl > 0 ? 'up' : 'down') + ')">' +
        (c.pnl > 0 ? '+' : '') + money(c.pnl) + '</td></tr>';
    };
    var stress = r.stress.map(function (s) {
      return '<tr><td>連續 ' + s.streak + ' 次</td><td>' + s.remainingPct.toFixed(1) + '%</td><td>' +
        (isNum(s.recoveryNeededPct) ? '+' + s.recoveryNeededPct.toFixed(1) + '%' : '—') + '</td></tr>';
    }).join('');
    return warn +
      '<div class="ua-risk-kpis">' +
      '<div class="ua-risk-kpi em"><div class="k">風險報酬比（含成本）</div><div class="v">' + r.rewardRiskNet.toFixed(2) + '</div><div class="s">未含成本 ' + r.rewardRiskRaw.toFixed(2) + '</div></div>' +
      '<div class="ua-risk-kpi"><div class="k">含成本損益兩平勝率</div><div class="v">' + r.breakEvenNetPct.toFixed(1) + '%</div><div class="s">未含成本 ' + r.breakEvenRawPct.toFixed(1) + '%</div></div>' +
      '<div class="ua-risk-kpi"><div class="k">凱利比例／半凱利</div><div class="v">' + r.kellyPct.toFixed(1) + '%／' + r.halfKellyPct.toFixed(1) + '%</div><div class="s">每筆期望值 ' + (r.expectancyR > 0 ? '+' : '') + r.expectancyR.toFixed(3) + ' R</div></div>' +
      '<div class="ua-risk-kpi em"><div class="k">換算股數</div><div class="v">' + esc(lotsTxt) + '</div><div class="s">合計 ' + money(sz.shares) + ' 股</div></div>' +
      '<div class="ua-risk-kpi"><div class="k">每筆風險金額</div><div class="v">' + money(sz.riskBudget) + '</div><div class="s">資金 × ' + r.input.riskPerTradePct + '%</div></div>' +
      '<div class="ua-risk-kpi"><div class="k">部位金額</div><div class="v">' + money(sz.positionAmount) + '</div><div class="s">佔資金 ' + sz.positionPctOfCapital.toFixed(1) + '%</div></div>' +
      '</div>' +
      '<dl>' +
      '<div><dt>每股淨獲利（到獲利出場價，扣手續費與稅）</dt><dd>' + num(r.perShare.winNet) + '</dd></div>' +
      '<div><dt>每股淨虧損（到風險出場價，含手續費與稅）</dt><dd>' + num(r.perShare.lossNet) + '</dd></div>' +
      '<div><dt>依每筆風險比例算的股數／資金上限股數</dt><dd>' + money(sz.sharesByRisk) + '／' + money(sz.sharesByCash) + '</dd></div>' +
      '<div><dt>只買整張時</dt><dd>' + sz.wholeLots + ' 張（' + money(sz.lotShares) + ' 股）</dd></div>' +
      '<div><dt>手續費率（0.1425% × 折扣）／證交稅</dt><dd>' + r.feeRatePct.toFixed(4) + '%／' + (r.taxRate * 100).toFixed(2) + '%</dd></div>' +
      '</dl>' +
      '<h4>成本明細（以' + esc(cd.basisLabel) + '計，手續費每筆捨去到元、最低 ' + money(r.input.minFee) + ' 元）</h4>' +
      '<div class="ua-risk-scroll"><table><thead><tr><th>情境</th><th>買進手續費</th><th>賣出手續費</th><th>證交稅</th><th>成本合計</th><th>淨損益</th></tr></thead><tbody>' +
      costRow('到獲利出場價', cd.atProfitExit) + costRow('到風險出場價', cd.atRiskExit) +
      (cd.atProfitExit ? '' : '<tr><td colspan="6">股數為 0，沒有成本明細</td></tr>') + '</tbody></table></div>' +
      '<h4>連續碰到風險出場價後的剩餘資金（每筆風險 ' + r.input.riskPerTradePct + '%，複利扣減）</h4>' +
      '<div class="ua-risk-scroll"><table><thead><tr><th>連續次數</th><th>剩餘資金</th><th>回到原點需要的報酬</th></tr></thead><tbody>' + stress + '</tbody></table></div>' +
      '<details class="ua-how"><summary>怎麼算</summary><div class="body">' +
      '每股淨獲利 = (獲利出場價 - 進場價) - 進場價 × 手續費率 - 獲利出場價 × (手續費率 + 證交稅率)<br>' +
      '每股淨虧損 = (進場價 - 風險出場價) + 進場價 × 手續費率 + 風險出場價 × (手續費率 + 證交稅率)<br>' +
      '風險報酬比（賠率）= 每股淨獲利 ÷ 每股淨虧損<br>' +
      '含成本損益兩平勝率 = 每股淨虧損 ÷ (每股淨獲利 + 每股淨虧損)<br>' +
      '凱利比例 = 勝率 - (1 - 勝率) ÷ 賠率（小於 0 時以 0 表示）；半凱利 = 凱利比例 ÷ 2<br>' +
      '股數 = min(資金 × 每筆風險比例 ÷ 每股淨虧損, 資金 ÷ (進場價 × (1 + 手續費率)))，取整數；整張 = 股數 ÷ 1000 取整數，餘數為零股<br>' +
      '手續費率 = 0.1425% × 折扣；證交稅率：一般股票 0.3%、現股當沖 0.15%、股票型 ETF 0.1%、債券 ETF 0%。' +
      '</div></details>';
  }
  function field(key, label, attrs, hint, wide) {
    return '<label' + (wide ? ' class="wide"' : '') + '>' + esc(label) + '<input data-ua-risk-f="' + key + '" value="' + esc(riskState[key]) + '" ' + attrs + '>' +
      (hint ? '<span class="hint">' + esc(hint) + '</span>' : '') + '</label>';
  }
  OS.renderRiskCalc = function () {
    var M = window.UARiskMath;
    var types = M ? Object.keys(M.TRADE_TYPE_LABELS) : ['stock'];
    var sel = '<label class="wide">交易型態（決定證交稅率）<select data-ua-risk-f="tradeType">' + types.map(function (t) {
      return '<option value="' + esc(t) + '"' + (riskState.tradeType === t ? ' selected' : '') + '>' + esc(M ? M.TRADE_TYPE_LABELS[t] : t) + '</option>';
    }).join('') + '</select></label>';
    return '<div class="ua-risk" data-ua-risk>' +
      '<p class="ua-risk-banner"><b>純確定性算術，不是行情預測，也不是部位建議。</b>價位與勝率都由你自己填；預設值只是示範數字。</p>' +
      '<div class="ua-risk-in">' +
      field('capital', '資金（元）', 'type="text" inputmode="decimal" autocomplete="off"', '', true) +
      field('entry', '進場價', 'type="text" inputmode="decimal" autocomplete="off"') +
      field('riskExit', '風險出場價（你自己填）', 'type="text" inputmode="decimal" autocomplete="off"') +
      field('profitExit', '獲利出場價（你自己填）', 'type="text" inputmode="decimal" autocomplete="off"') +
      field('winRatePct', '勝率（%，你自己估）', 'type="text" inputmode="decimal" autocomplete="off"') +
      field('feeDiscount', '手續費折扣', 'type="text" inputmode="decimal" autocomplete="off"', '六折填 0.6，不打折填 1') +
      field('minFee', '最低手續費（元）', 'type="text" inputmode="decimal" autocomplete="off"', '依你的券商，常見 20 元') +
      field('riskPerTradePct', '每筆風險比例（%）', 'type="text" inputmode="decimal" autocomplete="off"', '碰到風險出場價時，願意承擔的虧損佔資金比例', true) +
      sel + '</div>' +
      '<div class="ua-risk-out" data-ua-risk-out aria-live="polite">' + riskOutHtml() + '</div></div>';
  };
  function onRiskInput(e) {
    var t = e.target;
    if (!t || !t.getAttribute) return;
    var key = t.getAttribute('data-ua-risk-f');
    if (!key || !t.closest) return;
    var rootEl = t.closest('[data-ua-risk]');
    if (!rootEl) return;
    riskState[key] = String(t.value);
    saveRisk();
    var out = rootEl.querySelector('[data-ua-risk-out]');
    if (out) out.innerHTML = riskOutHtml();
  }
  document.addEventListener('input', onRiskInput);
  document.addEventListener('change', onRiskInput);
})();
