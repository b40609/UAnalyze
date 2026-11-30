/* UAnalyze OS 個人化層：head 內同步執行，先套好 data-* 屬性再畫頁面（避免閃色）。 */
(function () {
  'use strict';
  var META = /*__UA_OS_META__*/null;
  if (!META || window.UAOS) return;
  var root = document.documentElement;
  var KEYS = ['tone', 'accent', 'conv'];
  var ATTR = { tone: 'data-surface-tone', accent: 'data-accent', conv: 'data-color-conv' };
  var VALID = {
    tone: META.surfaces.map(function (x) { return x.id; }),
    accent: META.accents.map(function (x) { return x.id; }),
    conv: META.conventions.map(function (x) { return x.id; }),
  };

  function sanitize(s) {
    var o = {};
    KEYS.forEach(function (k) {
      o[k] = s && typeof s[k] === 'string' && VALID[k].indexOf(s[k]) >= 0 ? s[k] : META.defaults[k];
    });
    return o;
  }
  function load() {
    try {
      var raw = window.localStorage.getItem(META.storageKey);
      return sanitize(raw ? JSON.parse(raw) : null);
    } catch (e) {
      return sanitize(null);
    }
  }
  function save(s) {
    try {
      window.localStorage.setItem(META.storageKey, JSON.stringify(s));
      return true;
    } catch (e) {
      return false;
    }
  }
  function apply(s) {
    KEYS.forEach(function (k) { root.setAttribute(ATTR[k], s[k]); });
    root.setAttribute('data-ua-os', '1');
  }

  var state = load();
  apply(state);

  function emit() {
    var detail = { tone: state.tone, accent: state.accent, conv: state.conv };
    try {
      window.dispatchEvent(new CustomEvent('ua-os-change', { detail: detail }));
    } catch (e) { /* 舊瀏覽器沒有 CustomEvent 建構子時略過 */ }
  }

  var probe = null;
  /** 把 CSS 變數解析成 canvas 圖表吃得下的具體色碼（#rrggbb 或 rgba()）。 */
  function color(name, fallback) {
    var raw = '';
    try { raw = getComputedStyle(root).getPropertyValue(name).trim(); } catch (e) { raw = ''; }
    if (!raw) return fallback || '';
    try {
      if (!probe) probe = document.createElement('canvas').getContext('2d');
      if (!probe) return raw;
      probe.fillStyle = '#010203';
      probe.fillStyle = raw;
      var v = probe.fillStyle;
      return v === '#010203' && raw.toLowerCase() !== '#010203' ? (fallback || raw) : v;
    } catch (e) {
      return raw;
    }
  }
  /** 帶透明度的版本（給圖表面積、柱狀圖用）。 */
  function alpha(name, a, fallback) {
    var c = color(name, fallback);
    var m = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(c);
    if (m) return 'rgba(' + parseInt(m[1], 16) + ',' + parseInt(m[2], 16) + ',' + parseInt(m[3], 16) + ',' + a + ')';
    // 用 [(] [)] 而不是跳脫括號：頁面合規掃描會把反斜線加括號當成 LaTeX 行內公式
    var r = /^rgba?[(]([^)]+)[)]$/i.exec(c);
    if (r) {
      var p = r[1].split(',');
      return 'rgba(' + p[0] + ',' + p[1] + ',' + p[2] + ',' + a + ')';
    }
    return c;
  }

  window.UAOS = {
    meta: META,
    get: function () { return { tone: state.tone, accent: state.accent, conv: state.conv }; },
    set: function (patch) {
      var next = sanitize({
        tone: patch && patch.tone !== undefined ? patch.tone : state.tone,
        accent: patch && patch.accent !== undefined ? patch.accent : state.accent,
        conv: patch && patch.conv !== undefined ? patch.conv : state.conv,
      });
      state = next;
      apply(state);
      var saved = save(state);
      emit();
      return saved;
    },
    applyPreset: function (id) {
      for (var i = 0; i < META.presets.length; i++) {
        var p = META.presets[i];
        if (p.id === id) return this.set({ tone: p.tone, accent: p.accent, conv: p.conv });
      }
      return false;
    },
    reset: function () { return this.set(META.defaults); },
    color: color,
    alpha: alpha,
    onChange: function (fn) {
      window.addEventListener('ua-os-change', function (e) { fn(e.detail); });
    },
  };

  // 其他分頁改了設定時同步
  window.addEventListener('storage', function (e) {
    if (e.key !== META.storageKey) return;
    state = load();
    apply(state);
    emit();
  });
})();
