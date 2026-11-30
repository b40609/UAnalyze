// 五合一風險與凱利計算器純函式測試（node:test）。由 test_os_ui_phase1.py 以 `node --test` 執行並登記在 run_tests.py。
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const M = require('../holdings/os_ui/risk_math.js');

const close = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) <= eps, `${a} 與 ${b} 差距超過 ${eps}`);

const BASE = {
  capital: 1000000, entry: 100, riskExit: 92, profitExit: 120, winRatePct: 45,
  feeDiscount: 1, tradeType: 'stock', riskPerTradePct: 1, minFee: 20,
};

test('一般股票：含成本賠率、損平勝率、凱利與半凱利', () => {
  const r = M.computeRiskPlan(BASE);
  assert.equal(r.ok, true);
  // 每股淨獲利 = 20 - 100×0.1425% - 120×(0.1425% + 0.3%) = 19.3265
  close(r.perShare.winNet, 19.3265);
  // 每股淨虧損 = 8 + 100×0.1425% + 92×(0.1425% + 0.3%) = 8.5496
  close(r.perShare.lossNet, 8.5496);
  close(r.rewardRiskRaw, 2.5);
  close(r.rewardRiskNet, 19.3265 / 8.5496);
  close(r.breakEvenRawPct, 100 / 3.5);
  close(r.breakEvenNetPct, (8.5496 / (19.3265 + 8.5496)) * 100);
  const kelly = 0.45 - 0.55 / (19.3265 / 8.5496);
  close(r.kellyPct, kelly * 100);
  close(r.halfKellyPct, (kelly * 100) / 2);
  assert.equal(r.negativeEdge, false);
  assert.ok(r.breakEvenNetPct > r.breakEvenRawPct, '含成本的損平勝率要高於不含成本');
});

test('股數換算：每筆風險 1% → 1169 股＝整張 1 張＋零股 169 股', () => {
  const r = M.computeRiskPlan(BASE);
  close(r.sizing.riskBudget, 10000);
  assert.equal(r.sizing.sharesByRisk, Math.floor(10000 / 8.5496)); // 1169
  assert.equal(r.sizing.shares, 1169);
  assert.equal(r.sizing.wholeLots, 1);
  assert.equal(r.sizing.lotShares, 1000);
  assert.equal(r.sizing.oddShares, 169);
  assert.equal(r.sizing.cappedByCash, false);
});

test('成本明細：手續費捨去到元、證交稅 0.3%、淨損益', () => {
  const r = M.computeRiskPlan(BASE);
  const win = r.costDetail.atProfitExit;
  assert.equal(r.costDetail.basisShares, 1000);
  assert.equal(win.buyFee, 142);   // 100,000 × 0.1425% = 142.5 → 142
  assert.equal(win.sellFee, 171);  // 120,000 × 0.1425% = 171
  assert.equal(win.tax, 360);      // 120,000 × 0.3%
  assert.equal(win.total, 673);
  assert.equal(win.pnl, 19327);
  const loss = r.costDetail.atRiskExit;
  assert.equal(loss.sellFee, 131); // 92,000 × 0.1425% = 131.1 → 131
  assert.equal(loss.tax, 276);
  assert.equal(loss.pnl, -8549);
});

test('交易型態稅率：當沖 0.15%、股票型 ETF 0.1%、債券 ETF 免稅；未知型態退回一般股票', () => {
  assert.equal(M.computeRiskPlan({ ...BASE, tradeType: 'day_trade' }).taxRate, 0.0015);
  assert.equal(M.computeRiskPlan({ ...BASE, tradeType: 'etf' }).taxRate, 0.001);
  assert.equal(M.computeRiskPlan({ ...BASE, tradeType: 'bond_etf' }).taxRate, 0);
  assert.equal(M.computeRiskPlan({ ...BASE, tradeType: '亂填' }).taxRate, 0.003);
  const dt = M.computeRiskPlan({ ...BASE, tradeType: 'day_trade' });
  assert.equal(dt.costDetail.atProfitExit.tax, 180); // 120,000 × 0.15%
  assert.ok(dt.breakEvenNetPct < M.computeRiskPlan(BASE).breakEvenNetPct, '稅率較低時損平勝率要較低');
});

test('手續費折扣與最低手續費', () => {
  assert.equal(M.feeOf(100000, 0.28, 20), 39);  // 142.5 × 0.28 = 39.9 → 39
  assert.equal(M.feeOf(1000, 1, 20), 20);       // 1.425 元低於最低 20 元
  assert.equal(M.feeOf(0, 1, 20), 0);           // 沒有成交就沒有手續費
  const r = M.computeRiskPlan({ ...BASE, feeDiscount: 0.6 });
  close(r.feeRatePct, 0.1425 * 0.6);
});

test('負期望值：凱利比例以 0 表示並標記', () => {
  const r = M.computeRiskPlan({ ...BASE, winRatePct: 20 });
  assert.equal(r.kellyPct, 0);
  assert.equal(r.halfKellyPct, 0);
  assert.equal(r.negativeEdge, true);
  assert.ok(r.expectancyR < 0);
});

test('資金上限：風險預算可買的股數超過資金時，以資金為上限', () => {
  const r = M.computeRiskPlan({ ...BASE, capital: 50000, riskPerTradePct: 50 });
  assert.equal(r.sizing.cappedByCash, true);
  assert.equal(r.sizing.shares, Math.floor(50000 / (100 * 1.001425)));
});

test('輸入檢查：風險出場價不得高於進場價、勝率要在 0 到 100 之間', () => {
  assert.equal(M.computeRiskPlan({ ...BASE, riskExit: 101 }).ok, false);
  assert.equal(M.computeRiskPlan({ ...BASE, profitExit: 99 }).ok, false);
  assert.equal(M.computeRiskPlan({ ...BASE, winRatePct: 100 }).ok, false);
  assert.equal(M.computeRiskPlan({ ...BASE, capital: 0 }).ok, false);
  assert.equal(M.computeRiskPlan({ ...BASE, entry: '1,000', riskExit: '920', profitExit: '1,200' }).ok, true);
});

test('連續碰到風險出場價的剩餘資金（每筆 1%）', () => {
  const r = M.computeRiskPlan(BASE);
  assert.deepEqual(r.stress.map((s) => s.streak), [3, 5, 8, 10]);
  close(r.stress[0].remainingPct, Math.pow(0.99, 3) * 100);
  close(r.stress[3].recoveryNeededPct, (100 / (Math.pow(0.99, 10) * 100) - 1) * 100);
});
