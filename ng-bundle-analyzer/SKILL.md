---
name: ng-bundle-analyzer
description: 分析 Angular application 的 initial bundle 體積，並產生依優先順序排列的修改建議報告。當使用者或任一支援 SKILL.md 的 agent/model 需要檢查 Angular build 過大、解釋 bundle 為何超過 budget、找出大型 npm package/source file，或根據 Angular stats.json 產生可執行的 bundle 縮減建議時使用。
---

# NG Bundle Analyzer

## 使用流程

此 skill 不綁定特定模型、產品或執行器；任何支援 `SKILL.md` 與本機腳本執行的 agent/model 都可以使用相同流程。

優先使用 skill 內建腳本。它會根據 Angular `stats.json` 與原始碼模式檢查，產生 Markdown 格式的修改建議報告。

在 Angular 專案根目錄執行，並將 `<skill-dir>` 替換成此 skill 的實際目錄：

```bash
python3 <skill-dir>/scripts/ng_bundle_analyzer.py --project-root . --production
```

建議加上 `--production`：沒有這個 flag 時，build 結果是開發模式，體積會偏大且 tree-shaking 不完整，百分比估算會失真。

預設輸出：

- `dist/package-analysis/stats.json`
- `dist/package-analysis/package-suggestions.md`

如果已經有新的 `stats.json`，可以重用它，避免重新 build：

```bash
python3 <skill-dir>/scripts/ng_bundle_analyzer.py \
  --project-root . \
  --stats dist/package-analysis/stats.json
```

## 報告完成後

腳本執行完畢後，**必須主動提醒使用者**：

> 報告已產出至 `dist/package-analysis/package-suggestions.md`，請執行以下指令或直接開啟檔案查看：
>
> ```bash
> cat dist/package-analysis/package-suggestions.md
> ```

提醒語氣要直接、簡短，不需要重複說明報告內容。

---

## 回報重點

回覆時要以 `package-suggestions.md` 中最高影響力的修改項目為主，不要只列體積表格。
報告中的百分比是 heuristic 估算，用來判斷優先順序；回覆時要明確說明實際減少幅度需修改後重新 build 驗證。

建議依照以下順序判斷優先級：

1. 主要頁面 component 是否被 eager import；若是，優先建議 route-level lazy loading。
2. 大型 feature package 是否能隔離到 lazy route 後面。
3. global styles 與 fonts 是否被放進 initial bundle。
4. 是否有全域註冊或 eager import 的大型 library，例如 Chart.js、CodeMirror、SweetAlert2、SortableJS、lodash、moment/luxon，或 CommonJS-only helper。
5. `@angular/material` 是否在 initial bundle 中佔比過高。
6. source file 是否大到值得拆 feature/component。

回報結果時，要包含具體檔案路徑，並說明每個修改為什麼能降低 initial bundle 體積。
如果報告包含「總體減少幅度預估」，要以區間描述，不要承諾固定比例。

報告中的所有體積數字與建議均已過濾到 **initial bundle** 範圍（esbuild entry outputs 的 inputs），
不包含只在 lazy chunk 裡的 package，避免誤報已 lazy 的套件。

## 腳本說明

此腳本刻意不依賴 `esbuild-visualizer` 或 `source-map-explorer`。對 package/source 修改建議報告來說，Angular `--stats-json` 已足夠。

腳本會從 `stats.json` 的 `outputs[path].inputs` 提取 initial bundle 實際包含的 inputs，
而不是使用頂層 `inputs`（包含全部 chunks）。這樣可以確保：

- 推薦的套件真的在 initial bundle 裡，不是已 lazy 的 chunk
- 體積熱點表格只反映首屏載入的內容
- route eager/lazy 比較不會把 lazy 路由的路由定義算成 eager route

未指定 `--stats` 時，腳本會使用以下 build 指令（加 `--production` 時附加 `--configuration=production`）：

```bash
npm run build -- --stats-json --output-path=dist/package-analysis [--configuration=production]
```

只有在指定的 `--stats` 檔案已存在時，才略過 build 步驟。
