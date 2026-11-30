/*
 * UAnalyze 五合一風險與凱利計算（純確定性算術，不是行情預測，也不是部位建議）。
 * 移植 CatOS computeKellyAndPlanMath 的語意，改成台股現股成本：
 *   手續費 = 成交金額 × 0.1425% × 折扣（每筆無條件捨去到元，低於最低手續費時以最低手續費計）
 *   證交稅（賣出時）：一般股票 0.3%、現股當沖 0.15%、股票型 ETF 0.1%、債券 ETF 免稅（可作選項）
 * 公式（純文字）：
 *   賠率 = 每股淨獲利 ÷ 每股淨虧損
 *   含成本損益兩平勝率 = 每股淨虧損 ÷ (每股淨獲利 + 每股淨虧損)
 *   凱利比例 = 勝率 - (1 - 勝率) ÷ 賠率；半凱利 = 凱利比例 ÷ 2
 *   每筆風險金額 = 資金 × 每筆風險比例；股數 = 每筆風險金額 ÷ 每股淨虧損（再受資金上限約束）
 * 同一份檔案同時給瀏覽器（window.UARiskMath）與 Node 測試（module.exports）用。
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module && module.exports) module.exports = api;
  if (root) root.UARiskMath = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  const FEE_RATE = 0.001425;
  const TAX_RATES = Object.freeze({
    stock: 0.003,        // 一般股票（現股波段）
    day_trade: 0.0015,   // 現股當沖
    etf: 0.001,          // 股票型 ETF
    bond_etf: 0,         // 債券 ETF（免證交稅）
  });
  const TRADE_TYPE_LABELS = Object.freeze({
    stock: '一般股票（證交稅 0.3%）',
    day_trade: '現股當沖（證交稅 0.15%）',
    etf: '股票型 ETF（證交稅 0.1%）',
    bond_etf: '債券 ETF（免證交稅）',
  });
  const STRESS_STREAKS = Object.freeze([3, 5, 8, 10]);

  const num = (v, d) => {
    const x = typeof v === 'string' ? Number(v.replace(/,/g, '').trim()) : Number(v);
    return Number.isFinite(x) ? x : d;
  };

  /** 單筆手續費（元）：金額 × 0.1425% × 折扣，無條件捨去；有成交且低於最低手續費時以最低手續費計。 */
  function feeOf(amount, discount, minFee) {
    if (!(amount > 0)) return 0;
    const raw = Math.floor(amount * FEE_RATE * discount);
    return Math.max(raw, Math.max(0, minFee));
  }

  /** 賣出證交稅（元）：金額 × 稅率，無條件捨去。 */
  function taxOf(amount, taxRate) {
    if (!(amount > 0) || !(taxRate > 0)) return 0;
    return Math.floor(amount * taxRate);
  }

  /** 一筆完整買賣（已知股數）的成本明細。 */
  function roundTripCosts(shares, entry, exit, opts) {
    const buyAmt = shares * entry;
    const sellAmt = shares * exit;
    const buyFee = feeOf(buyAmt, opts.discount, opts.minFee);
    const sellFee = feeOf(sellAmt, opts.discount, opts.minFee);
    const tax = taxOf(sellAmt, opts.taxRate);
    const total = buyFee + sellFee + tax;
    return {
      shares, buyAmount: buyAmt, sellAmount: sellAmt, buyFee, sellFee, tax, total,
      pnl: sellAmt - buyAmt - total,
      costPctOfBuy: buyAmt > 0 ? (total / buyAmt) * 100 : 0,
    };
  }

  function validate(i) {
    const errs = [];
    if (!(i.capital > 0)) errs.push('資金要大於 0');
    if (!(i.entry > 0)) errs.push('進場價要大於 0');
    if (!(i.riskExit > 0)) errs.push('風險出場價要大於 0');
    if (i.entry > 0 && i.riskExit > 0 && i.riskExit >= i.entry) errs.push('風險出場價要低於進場價（本計算器只算做多現股）');
    if (i.entry > 0 && i.profitExit > 0 && i.profitExit <= i.entry) errs.push('獲利出場價要高於進場價');
    if (!(i.profitExit > 0)) errs.push('獲利出場價要大於 0');
    if (!(i.winRatePct > 0 && i.winRatePct < 100)) errs.push('勝率要介於 0 到 100 之間（不含）');
    return errs;
  }

  /**
   * 主函式。input 欄位：
   *   capital 資金（元）、entry 進場價、riskExit 風險出場價（你自己填）、profitExit 獲利出場價、
   *   winRatePct 勝率（%）、feeDiscount 手續費折扣（0.6 = 六折，1 = 不打折）、
   *   tradeType 交易型態（stock／day_trade／etf／bond_etf）、riskPerTradePct 每筆風險比例（%）、
   *   minFee 最低手續費（元，預設 20）、lotSize 一張股數（預設 1000）
   */
  function computeRiskPlan(input) {
    const i = {
      capital: Math.max(0, num(input.capital, 0)),
      entry: Math.max(0, num(input.entry, 0)),
      riskExit: Math.max(0, num(input.riskExit, 0)),
      profitExit: Math.max(0, num(input.profitExit, 0)),
      winRatePct: num(input.winRatePct, 50),
      feeDiscount: Math.min(1, Math.max(0, num(input.feeDiscount, 1))),
      tradeType: Object.prototype.hasOwnProperty.call(TAX_RATES, input.tradeType) ? input.tradeType : 'stock',
      riskPerTradePct: Math.min(100, Math.max(0, num(input.riskPerTradePct, 1))),
      minFee: Math.max(0, num(input.minFee, 20)),
      lotSize: Math.max(1, Math.floor(num(input.lotSize, 1000))),
    };
    const taxRate = TAX_RATES[i.tradeType];
    const opts = { discount: i.feeDiscount, minFee: i.minFee, taxRate };
    const errors = validate(i);
    const out = {
      ok: errors.length === 0, errors, input: i, taxRate,
      tradeTypeLabel: TRADE_TYPE_LABELS[i.tradeType],
      feeRatePct: FEE_RATE * 100 * i.feeDiscount,
    };
    if (!out.ok) return out;

    // 每股（比例口徑，不含最低手續費與捨去）：用來算賠率、損平勝率與凱利
    const fr = FEE_RATE * i.feeDiscount;
    const buyCost = i.entry * fr;
    const winGross = i.profitExit - i.entry;
    const lossGross = i.entry - i.riskExit;
    const winNet = winGross - buyCost - i.profitExit * fr - i.profitExit * taxRate;
    const lossNet = lossGross + buyCost + i.riskExit * fr + i.riskExit * taxRate;
    const p = i.winRatePct / 100;
    const q = 1 - p;
    const rawR = winGross / lossGross;
    const netR = winNet > 0 ? winNet / lossNet : 0;

    out.perShare = { winGross, lossGross, winNet, lossNet, buyCost };
    out.rewardRiskRaw = rawR;
    out.rewardRiskNet = netR;
    out.breakEvenRawPct = (1 / (1 + rawR)) * 100;
    out.breakEvenNetPct = winNet > 0 ? (lossNet / (winNet + lossNet)) * 100 : 100;
    out.expectancyR = netR > 0 ? p * netR - q : -q;
    const kelly = netR > 0 ? p - q / netR : -1;
    out.kellyPct = Math.max(0, kelly * 100);
    out.kellyRawPct = kelly * 100;
    out.halfKellyPct = out.kellyPct / 2;
    out.negativeEdge = !(kelly > 0);

    // 股數：每筆風險金額 ÷ 每股淨虧損，再受資金（含買進手續費）上限約束
    const riskBudget = (i.capital * i.riskPerTradePct) / 100;
    const sharesByRisk = lossNet > 0 ? Math.floor(riskBudget / lossNet) : 0;
    const sharesByCash = Math.floor(i.capital / (i.entry * (1 + fr)));
    const shares = Math.max(0, Math.min(sharesByRisk, sharesByCash));
    const wholeLots = Math.floor(shares / i.lotSize);
    const lotShares = wholeLots * i.lotSize;
    const oddShares = shares - lotShares;
    out.sizing = {
      riskBudget, sharesByRisk, sharesByCash, shares, cappedByCash: sharesByCash < sharesByRisk,
      wholeLots, lotShares, oddShares, positionAmount: shares * i.entry,
      positionPctOfCapital: i.capital > 0 ? ((shares * i.entry) / i.capital) * 100 : 0,
    };
    // 成本明細：用實際股數（含最低手續費與捨去）分別算「獲利出場」與「風險出場」兩種情境
    const detailShares = lotShares > 0 ? lotShares : shares;
    out.costDetail = {
      basisShares: detailShares,
      // 同一行不放兩個樣板字串插值：頁面合規掃描會把兩個錢字號之間當成 LaTeX
      basisLabel: lotShares > 0 ? '整張 ' + wholeLots + ' 張（' + lotShares + ' 股）' : '零股 ' + shares + ' 股',
      atProfitExit: detailShares > 0 ? roundTripCosts(detailShares, i.entry, i.profitExit, opts) : null,
      atRiskExit: detailShares > 0 ? roundTripCosts(detailShares, i.entry, i.riskExit, opts) : null,
    };
    // 連續觸發風險出場後剩餘資金（照每筆風險比例複利扣減）
    const r = i.riskPerTradePct / 100;
    out.stress = STRESS_STREAKS.map((n) => {
      const remain = Math.pow(1 - r, n) * 100;
      return { streak: n, remainingPct: remain, recoveryNeededPct: remain > 0 ? (100 / remain - 1) * 100 : null };
    });
    return out;
  }

  return Object.freeze({ FEE_RATE, TAX_RATES, TRADE_TYPE_LABELS, feeOf, taxOf, roundTripCosts, computeRiskPlan });
});
