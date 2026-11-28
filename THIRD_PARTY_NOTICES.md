# Third-Party Notices and Licenses

UAnalyze includes or adapts components from the following open-source projects.
All original copyright notices and license texts are preserved below in accordance with their respective licenses.

---

## 1. mars-tw/anti-gambling-trader-tw (MIT License)

- **Source**: https://github.com/mars-tw/anti-gambling-trader-tw
- **Pinned Commit**: `fc6d6f4b52b91e11f7606c1567b0f26b9fe76103`
- **Adapted in**:
  - `uanalyze-mcp/holdings/stat_guard.py` (statistical significance testing, centered bootstrap, temporal holdout decay check, R7 Monte Carlo path risk, exact DP streak probability)
  - `uanalyze-mcp/holdings/win_security.py` (pure `ctypes` `advapi32` Windows Credential Manager wrapper and secret-leak substring guard)
  - `uanalyze-mcp/holdings/debate.py` (same-clause bidirectional negation window for compliance keyword matching)

```text
MIT License

Copyright (c) 2026 反詐投資王 (Anti-Gambling Trader) contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 2. mars-tw/jev-trading-command-center (MIT License)

- **Source**: https://github.com/mars-tw/jev-trading-command-center
- **Pinned Commit**: `2c0029415c7c3e7761c874fa4cf301a51b0ccf74`
- **Adapted in**:
  - `uanalyze-mcp/holdings/win_security.py` (pure `ctypes` `advapi32` `SE_DACL_PROTECTED` owner + `LOCAL_SYSTEM` file ACL enforcement and readback verification)
  - `uanalyze-mcp/holdings/stat_guard.py` & `uanalyze-mcp/holdings/paper_runner.py` (unvarnished negative-expectancy warning banner contract)
  - `uanalyze-mcp/test_option_c_guards.py` (automated mobile WebKit CSS contract assertions)

```text
MIT License

Copyright (c) 2026 mars-tw and contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 3. Bundled Offline Charting Libraries (Apache License 2.0)

- **Apache ECharts**: bundled tree-shaken offline build in `uanalyze-mcp/holdings/vendor/echarts-charts.min.js` (Apache License 2.0).
- **TradingView Lightweight Charts**: standalone build in `uanalyze-mcp/holdings/vendor/lightweight-charts.standalone.min.js` (Apache License 2.0).

---

## 4. dgunning/edgartools (MIT License)

- **Source**: https://github.com/dgunning/edgartools
- **Used in**:
  - `uanalyze-mcp/holdings/us_supply_chain.py` (optional SEC EDGAR XBRL Presentation Linkbase and business-segment revenue extraction; graceful fallback to official SEC `companyfacts` JSON when offline or uninstalled)

```text
MIT License

Copyright (c) 2022-present Dwight Gunning <dgunning@gmail.com>

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 5. Clean-Room Methodology References (No Code Copied)

The following open-source projects served strictly as architectural and mathematical references for clean-room implementations in UAnalyze:
- **skfolio/skfolio** (BSD-3-Clause): Hierarchical Risk Parity (HRP) with CVaR tail-risk allocation and Ledoit-Wolf covariance shrinkage concepts, re-implemented from scratch in `uanalyze-mcp/holdings/portfolio_hrp.py`.
- **Blave-TW/blave-agent** (Apache-2.0): Fixed-position forward-return Monte Carlo Permutation Test (preserving exact turnover fee drag across permutations with mandatory fee parameter) 2D 3x3 neighborhood-mean parameter plateau boundary inspection, and walk-forward efficiency (neighborhood-mean parameter selection with the chosen cell's own in-sample score as the denominator, non-zeroed parameter-switch seams, and weak in-sample denominator skipping) concepts, re-implemented from scratch using only the Python standard library in `uanalyze-mcp/holdings/stat_guard.py`; execution-delay robustness re-runs (`lib/runner.py`), trial iteration counting (`lib/iterate.py`, re-implemented as a hash-chained append-only ledger in `uanalyze-mcp/holdings/trial_ledger.py`), and three-light report-card gate checks (re-implemented in `uanalyze-mcp/holdings/sim_engine.py`).
- **TauricResearch/TradingAgents** (Apache-2.0): EvidenceStore `[e#]` citation ID binding design, re-implemented in `uanalyze-mcp/holdings/debate.py` and `uanalyze-mcp/holdings/research_lab.py`.
- **virattt/ai-hedge-fund** (MIT): Analyst / factor Spearman Rank IC scorecard concept, re-implemented in `uanalyze-mcp/holdings/research_lab.py`.
