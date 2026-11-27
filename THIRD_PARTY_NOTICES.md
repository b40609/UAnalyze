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
