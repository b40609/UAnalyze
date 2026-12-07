/* 結構化交易計畫審計純確定性引擎（瀏覽器 window.UAPlanAudit 與 Node 單測共用）。
 * 規則先行、確定性 8 因子計分 ＋ 含成本損平勝率門檻 ＋ 條列反駁盲點。
 * 純算術與基本面條件檢核，絕無投資推介或買賣指示。
 * 注意：同一行勿出現兩個美元符號以免誤觸 LaTeX 靜態掃描。 */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) {
    module.exports = factory(require('./risk_math.js'));
  } else {
    root.UAPlanAudit = factory(root.UARiskMath);
  }
}(typeof globalThis !== 'undefined' ? globalThis : this, function (RiskMath) {
  'use strict';

  function isFiniteNum(v) {
    return typeof v === 'number' && isFinite(v);
  }

  function toNum(v) {
    if (v === null || v === undefined || v === '') return null;
    var n = Number(v);
    return isFinite(n) ? n : null;
  }

  function roundTo(v, d) {
    var k = Math.pow(10, d || 0);
    return Math.round(v * k) / k;
  }

  /**
   * 確定性 8 因子交易計畫審計：
   * @param {object} plan - { capital, entry, riskExit, profitExit, winRatePct, feeDiscount, minFee, tradeType, riskPerTradePct, thesis, horizonDays }
   * @param {object|null} stock - 單股本機快照 { c, n, p, cy, gm, gmy, om, omy, roic, pur, nop, cyc, fs, fsm, pe, ig, f20, nh, pledgePct, nearEvent }
   */
  function auditTradePlan(plan, stock) {
    plan = plan || {};
    if (!RiskMath || typeof RiskMath.computeRiskPlan !== 'function') {
      return { ok: false, errors: ['風險算術模組未載入'] };
    }
    var r = RiskMath.computeRiskPlan(plan);
    if (!r.ok) {
      return { ok: false, errors: r.errors };
    }

    var factors = [];
    var blindSpots = [];
    var entry = r.input.entry;
    var riskExit = r.input.riskExit;
    var profitExit = r.input.profitExit;
    var winRatePct = r.input.winRatePct;
    var riskPct = r.input.riskPerTradePct;
    var stopDistPct = roundTo((entry - riskExit) / entry * 100, 2);
    var targetDistPct = roundTo((profitExit - entry) / entry * 100, 2);
    var beMarginPp = roundTo(winRatePct - r.breakEvenNetPct, 1);

    function pushFactor(id, name, score, maxScore, status, actual, benchmark, detail) {
      factors.push({
        id: id,
        name: name,
        score: score,
        maxScore: maxScore,
        status: status, // pass | warn | fail | na
        actual: actual,
        benchmark: benchmark,
        detail: detail,
      });
    }

    // 1. 含成本風險報酬比與損平勝率邊際（滿分 20）
    var f1Score = 0;
    var f1St = 'fail';
    if (r.rewardRiskNet >= 2.0 && beMarginPp >= 5) {
      f1Score = 20; f1St = 'pass';
    } else if (r.rewardRiskNet >= 1.5 && beMarginPp >= 0) {
      f1Score = 15; f1St = 'pass';
    } else if (r.rewardRiskNet >= 1.0 && beMarginPp >= -3) {
      f1Score = 9; f1St = 'warn';
    } else {
      f1Score = 3; f1St = 'fail';
    }
    pushFactor(
      'rr_breakeven',
      '含成本淨賠率與損平勝率邊際',
      f1Score, 20, f1St,
      'R:R ' + r.rewardRiskNet.toFixed(2) + '｜損平勝率 ' + r.breakEvenNetPct.toFixed(1) + '%',
      'R:R >= 1.5 且估計勝率高於損平',
      '估計勝率 ' + winRatePct.toFixed(1) + '% 相對含成本損平勝率邊際為 ' + (beMarginPp >= 0 ? '+' : '') + beMarginPp.toFixed(1) + ' 百分點'
    );
    if (r.negativeEdge) {
      blindSpots.push({
        severity: 'high',
        category: '算術期望值',
        text: '依填寫價位與勝率，扣台股手續費與證交稅後每筆期望值為 ' + r.expectancyR.toFixed(3) + ' R（<= 0），長期重複執行在數學上不具正期望。',
      });
    } else if (r.rewardRiskNet < 1.5) {
      blindSpots.push({
        severity: 'medium',
        category: '賠率空間',
        text: '含費稅淨風險報酬比僅 ' + r.rewardRiskNet.toFixed(2) + '，需要至少 ' + r.breakEvenNetPct.toFixed(1) + '% 勝率才能打平成本，容錯緩衝偏窄。',
      });
    }

    // 2. 單筆風險比例與資金紀律（滿分 15）
    var f2Score = 15;
    var f2St = 'pass';
    var f2Det = '單筆風險佔資金 ' + riskPct.toFixed(2) + '%，換算部位佔資金 ' + r.sizing.positionPctOfCapital.toFixed(1) + '%';
    if (riskPct > 3.0) {
      f2Score = 4; f2St = 'fail';
      blindSpots.push({
        severity: 'high',
        category: '單筆風險集中',
        text: '每筆風險比例設定為 ' + riskPct.toFixed(1) + '%（超過 3% 警戒線）；若連續 5 次觸及風險出場價，剩餘資金將降至 ' + (r.stress[1] ? r.stress[1].remainingPct.toFixed(1) : '—') + '%。',
      });
    } else if (riskPct > 2.0 || r.sizing.cappedByCash) {
      f2Score = 10; f2St = 'warn';
      if (r.sizing.cappedByCash) {
        blindSpots.push({
          severity: 'medium',
          category: '資金上限受限',
          text: '風險出場距離過窄（-' + stopDistPct.toFixed(1) + '%），風險換算股數超過總資金上限，單一標的將佔用接近滿額現金。',
        });
      }
    }
    pushFactor(
      'risk_discipline',
      '單筆風險與部位集中度',
      f2Score, 15, f2St,
      '每筆 ' + riskPct.toFixed(1) + '%｜部位 ' + r.sizing.positionPctOfCapital.toFixed(1) + '%',
      '每筆風險 <= 2.0% 且未觸資金上限',
      f2Det
    );

    // 3. 風險出場距離與現價偏離檢核（滿分 10）
    var f3Score = 10;
    var f3St = 'pass';
    var pxDiffTxt = '';
    var curPx = stock ? toNum(stock.p) : null;
    if (isFiniteNum(curPx) && curPx > 0) {
      var devPct = roundTo((entry / curPx - 1) * 100, 1);
      pxDiffTxt = '（相對現價 ' + curPx + ' 偏離 ' + (devPct >= 0 ? '+' : '') + devPct + '%）';
      if (Math.abs(devPct) > 15) {
        blindSpots.push({
          severity: 'medium',
          category: '進場價偏離現價',
          text: '設定進場價 ' + entry + ' 與最新收盤 ' + curPx + ' 差距達 ' + Math.abs(devPct).toFixed(1) + '%，需留意假設條件在觸價前是否已因財報或景氣改變。',
        });
      }
    }
    if (stopDistPct < 3.0) {
      f3Score = 4; f3St = 'warn';
      blindSpots.push({
        severity: 'medium',
        category: '風險出場過緊',
        text: '風險出場距離僅 -' + stopDistPct.toFixed(1) + '%，低於台股單日正常波動雜訊區間，容易因盤中震盪提早出局。',
      });
    } else if (stopDistPct > 20.0) {
      f3Score = 5; f3St = 'warn';
      blindSpots.push({
        severity: 'medium',
        category: '風險出場過寬',
        text: '風險出場距離達 -' + stopDistPct.toFixed(1) + '%，結構失效確認過晚，且會大幅壓縮可配置部位效率。',
      });
    }
    pushFactor(
      'stop_geometry',
      '風險出場距離與價位結構',
      f3Score, 10, f3St,
      '-' + stopDistPct.toFixed(1) + '% / +' + targetDistPct.toFixed(1) + '%',
      '風險出場距離 3% ～ 20%',
      '進場價 ' + entry + pxDiffTxt + '，至風險出場價 -' + stopDistPct.toFixed(1) + '%、至獲利出場價 +' + targetDistPct.toFixed(1) + '%'
    );

    // 4. 論點與證偽紀律（滿分 10）
    var thesisTxt = String(plan.thesis || '').trim();
    var f4Score = thesisTxt.length >= 12 ? 10 : (thesisTxt.length >= 4 ? 6 : 2);
    var f4St = thesisTxt.length >= 12 ? 'pass' : 'warn';
    if (thesisTxt.length < 12) {
      blindSpots.push({
        severity: 'medium',
        category: '論點紀錄不完整',
        text: '核心論點與證偽條件未寫完整（目前 ' + thesisTxt.length + ' 字），事後覆盤將無法區分結果來自研究判斷或市場雜訊。',
      });
    }
    pushFactor(
      'thesis_clarity',
      '核心論點與證偽明確度',
      f4Score, 10, f4St,
      thesisTxt.length ? thesisTxt.length + ' 字' : '未填寫',
      '>= 12 字明確假設',
      thesisTxt.length >= 12 ? '已寫明事前假設，可於事後逐季對帳驗證' : '宜補寫明確的營收、毛利或訂單驗證條件'
    );

    // 以下 4 項需搭配個股基本面快照（若未帶入標的則標為 na，不計入分母）
    if (stock) {
      // 5. 營收動能（滿分 10）
      var cy = toNum(stock.cy);
      if (isFiniteNum(cy)) {
        var f5Score = cy >= 20 ? 10 : (cy >= 5 ? 7 : (cy >= 0 ? 4 : 1));
        var f5St = cy >= 15 ? 'pass' : (cy >= 0 ? 'warn' : 'fail');
        pushFactor(
          'rev_momentum',
          '累計月營收動能',
          f5Score, 10, f5St,
          (cy > 0 ? '+' : '') + cy.toFixed(1) + '%' + (stock.nh === 1 ? '（近月新高）' : ''),
          '累計年增 >= 15%',
          '月營收期別 ' + (stock.rm || '—') + '，單月年增 ' + (isFiniteNum(toNum(stock.my)) ? (toNum(stock.my) > 0 ? '+' : '') + toNum(stock.my).toFixed(1) + '%' : '—')
        );
        if (cy < 0) {
          blindSpots.push({
            severity: 'high',
            category: '營收衰退逆風',
            text: stock.c + ' ' + stock.n + ' 累計月營收年減 ' + cy.toFixed(1) + '%，基本面營收動能仍處收縮，需確認轉折證據而非僅憑預期。',
          });
        }
      } else {
        pushFactor('rev_momentum', '累計月營收動能', null, 10, 'na', '缺資料', '累計年增 >= 15%', '本機尚無累計月營收年增資料');
      }

      // 6. 獲利擴張與資本效率（滿分 15）
      var gmy = toNum(stock.gmy);
      var omy = toNum(stock.omy);
      var roic = toNum(stock.roic);
      if (isFiniteNum(gmy) || isFiniteNum(roic)) {
        var pts6 = 0;
        if (isFiniteNum(gmy) && gmy > 0) pts6 += 5;
        else if (isFiniteNum(gmy) && gmy >= -1) pts6 += 2;
        if (isFiniteNum(omy) && omy > 0) pts6 += 5;
        else if (isFiniteNum(omy) && omy >= -1) pts6 += 2;
        if (isFiniteNum(roic) && roic >= 15) pts6 += 5;
        else if (isFiniteNum(roic) && roic >= 8) pts6 += 3;
        var f6St = pts6 >= 12 ? 'pass' : (pts6 >= 7 ? 'warn' : 'fail');
        pushFactor(
          'profit_quality',
          '三率變動與 ROIC 資本效率',
          pts6, 15, f6St,
          '毛利YoY ' + (isFiniteNum(gmy) ? (gmy > 0 ? '+' : '') + gmy.toFixed(1) : '—') + '｜ROIC ' + (isFiniteNum(roic) ? roic.toFixed(1) + '%' : '—'),
          '毛利／營益年增 > 0 且 ROIC >= 15%',
          '季報 ' + (stock.q || '—') + '：毛利率 ' + (isFiniteNum(toNum(stock.gm)) ? toNum(stock.gm).toFixed(1) + '%' : '—') + '、營益率 ' + (isFiniteNum(toNum(stock.om)) ? toNum(stock.om).toFixed(1) + '%' : '—')
        );
        if (isFiniteNum(gmy) && gmy <= -2) {
          blindSpots.push({
            severity: 'high',
            category: '毛利率承壓',
            text: stock.c + ' 單季毛利率較去年同季下滑 ' + Math.abs(gmy).toFixed(1) + ' 百分點，須釐清屬擴產折舊過渡期或產品定價權弱化。',
          });
        }
      } else {
        pushFactor('profit_quality', '三率變動與 ROIC 資本效率', null, 15, 'na', '缺資料', '毛利／營益年增 > 0 且 ROIC >= 15%', '本機尚無完整季報三率與 ROIC');
      }

      // 7. 會計排雷與週期陷阱（滿分 10）
      var nop = Number(stock.nop || 0);
      var cyc = Number(stock.cyc || 0);
      var pur = toNum(stock.pur);
      var fs = toNum(stock.fs);
      var fsm = toNum(stock.fsm) || 7;
      var pts7 = 10;
      if (nop === 1) pts7 -= 5;
      if (cyc === 1) pts7 -= 4;
      if (isFiniteNum(fs) && fs <= 3) pts7 -= 3;
      pts7 = Math.max(0, pts7);
      var f7St = pts7 >= 8 ? 'pass' : (pts7 >= 5 ? 'warn' : 'fail');
      pushFactor(
        'forensic_guard',
        '會計純度與循環高峰防雷',
        pts7, 10, f7St,
        '純度 ' + (isFiniteNum(pur) ? pur.toFixed(0) + '%' : '—') + '｜F-Score ' + (isFiniteNum(fs) ? fs + '/' + fsm : '—'),
        '無業外灌水、無循環低PE高峰、F-Score >= 4',
        (nop ? '偵測業外佔比偏高；' : '') + (cyc ? '屬景氣循環低 PE 高峰警戒區；' : '') + (!nop && !cyc ? '未觸發業外灌水與循環低 PE 警訊' : '')
      );
      if (nop === 1) {
        blindSpots.push({
          severity: 'high',
          category: '業外灌水風險',
          text: stock.c + ' 本業獲利純度僅 ' + (isFiniteNum(pur) ? pur.toFixed(1) + '%' : '偏低') + '，表觀本益比受一次性業外收益拉低，估值參考易失真。',
        });
      }
      if (cyc === 1) {
        blindSpots.push({
          severity: 'high',
          category: '循環高峰低 PE 陷阱',
          text: stock.c + ' 被商業模式本體論歸類為景氣循環高獲利低 PE 狀態（PE ' + (stock.pe || '—') + ' 倍），歷史上常見於週期頂部區間。',
        });
      }

      // 8. 估值預期差與籌碼／治理風險（滿分 10）
      var ig = toNum(stock.ig);
      var f20 = toNum(stock.f20);
      var pledge = toNum(stock.pledgePct);
      var pts8 = 6;
      if (isFiniteNum(ig)) {
        if (ig >= 30) pts8 -= 3;
        else if (isFiniteNum(cy) && ig <= Math.max(15, cy * 0.7)) pts8 += 2;
      }
      if (isFiniteNum(f20)) {
        if (f20 >= 500) pts8 += 2;
        else if (f20 <= -1500) pts8 -= 2;
      }
      if (isFiniteNum(pledge) && pledge >= 50) pts8 -= 2;
      pts8 = Math.max(0, Math.min(10, pts8));
      var f8St = pts8 >= 7 ? 'pass' : (pts8 >= 4 ? 'warn' : 'fail');
      pushFactor(
        'valuation_chip',
        '反推隱含成長與籌碼治理',
        pts8, 10, f8St,
        '隱含5Y ' + (isFiniteNum(ig) ? ig.toFixed(1) + '%' : '—') + '｜外資20日 ' + (isFiniteNum(f20) ? Math.round(f20).toLocaleString() : '—'),
        '隱含成長 < 30% 且籌碼質押無異常',
        '質押最高比例 ' + (isFiniteNum(pledge) ? pledge.toFixed(1) + '%' : '無異常') + (stock.nearEvent ? '｜近期事件：' + stock.nearEvent : '')
      );
      if (isFiniteNum(ig) && ig >= 28) {
        blindSpots.push({
          severity: 'medium',
          category: '高預期定價門檻',
          text: '現價已反推未來 5 年年化成長 ' + ig.toFixed(1) + '%，未來若單季成長僅符合而非大幅超出預期，仍可能面臨倍數壓縮。',
        });
      }
      if (isFiniteNum(f20) && f20 <= -1500) {
        blindSpots.push({
          severity: 'medium',
          category: '外資籌碼流出',
          text: '外資近 20 個交易日累計賣超 ' + Math.round(f20).toLocaleString() + ' 張，籌碼供給壓力尚未消化。',
        });
      }
      if (isFiniteNum(pledge) && pledge >= 50) {
        blindSpots.push({
          severity: 'high',
          category: '董監高質押警戒',
          text: '公司主要內部人設質比例最高達 ' + pledge.toFixed(1) + '%，市場急跌時具斷頭追繳連鎖風險。',
        });
      }
    } else {
      pushFactor('rev_momentum', '累計月營收動能', null, 10, 'na', '未指定標的', '累計年增 >= 15%', '填入台股 4 碼代號後自動帶入');
      pushFactor('profit_quality', '三率變動與 ROIC 資本效率', null, 15, 'na', '未指定標的', '毛利／營益年增 > 0 且 ROIC >= 15%', '填入台股 4 碼代號後自動帶入');
      pushFactor('forensic_guard', '會計純度與循環高峰防雷', null, 10, 'na', '未指定標的', '無業外灌水與循環低 PE 警訊', '填入台股 4 碼代號後自動帶入');
      pushFactor('valuation_chip', '反推隱含成長與籌碼治理', null, 10, 'na', '未指定標的', '隱含成長 < 30% 且籌碼無異常', '填入台股 4 碼代號後自動帶入');
    }

    if (!blindSpots.length) {
      blindSpots.push({
        severity: 'low',
        category: '常態壓力提醒',
        text: '目前各項規則未亮紅燈；仍應檢視大盤體制切換、大客戶資本支出延後與匯率急升等外部總體風險。',
      });
    }

    var earned = 0;
    var availMax = 0;
    var scoredCount = 0;
    for (var i = 0; i < factors.length; i++) {
      if (isFiniteNum(factors[i].score)) {
        earned += factors[i].score;
        availMax += factors[i].maxScore;
        scoredCount += 1;
      }
    }
    var normalizedScore = availMax > 0 ? Math.round(earned / availMax * 100) : 0;
    var grade = normalizedScore >= 80 ? 'A' : (normalizedScore >= 65 ? 'B' : (normalizedScore >= 50 ? 'C' : 'D'));
    var gradeLabel = grade === 'A' ? 'A 結構完整' : (grade === 'B' ? 'B 具補強空間' : (grade === 'C' ? 'C 多項風險未解' : 'D 結構失衡'));

    return {
      ok: true,
      score: normalizedScore,
      rawEarned: earned,
      rawMax: availMax,
      scoredCount: scoredCount,
      totalFactors: factors.length,
      grade: grade,
      gradeLabel: gradeLabel,
      riskPlan: r,
      stopDistPct: stopDistPct,
      targetDistPct: targetDistPct,
      breakEvenMarginPp: beMarginPp,
      factors: factors,
      blindSpots: blindSpots,
      disclaimer: '本審計為純確定性算術與公開財報規則檢核，僅呈現結構完整度與潛在盲點，不構成任何投資推介或操作指示。',
    };
  }

  return {
    auditTradePlan: auditTradePlan,
  };
}));
