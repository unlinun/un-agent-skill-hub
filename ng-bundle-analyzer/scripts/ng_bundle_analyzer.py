#!/usr/bin/env python3
import argparse
import json
import re
import subprocess
from pathlib import Path


DEFAULT_OUTPUT_DIR = Path("dist/package-analysis")


def human_size(size):
    units = ["B", "KB", "MB"]
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024


def percent_range(size, baseline, low_factor, high_factor, cap_high=None):
    if baseline <= 0 or size <= 0:
        return None
    low = max(0.0, (size * low_factor / baseline) * 100)
    high = max(low, (size * high_factor / baseline) * 100)
    if cap_high is not None:
        high = min(high, cap_high)
        low = min(low, high)
    return (round(low, 1), round(high, 1))


def format_percent_range(value):
    if not value:
        return "需實測"
    low, high = value
    if low == high:
        return f"{low:.1f}%"
    return f"{low:.1f}% - {high:.1f}%"


def add_estimate(text, estimate):
    return f"{text} 預估可讓 initial bundle 減少：{format_percent_range(estimate)}。"


def initial_bundle_inputs(outputs):
    """
    Return a merged inputs dict containing only files that contribute to entry
    outputs (those with entryPoint set). This prevents false positives from
    packages that only appear in lazy-loaded chunks.
    """
    merged = {}
    for path, meta in outputs.items():
        if not meta.get("entryPoint"):
            continue
        if not (path.endswith(".js") or path.endswith(".css")):
            continue
        for inp, inp_meta in meta.get("inputs", {}).items():
            merged.setdefault(inp, {"bytes": 0})
            merged[inp]["bytes"] += int(inp_meta.get("bytesInOutput", inp_meta.get("bytes", 0)))
    return merged


def group_input(path):
    if path.startswith("node_modules/"):
        parts = path.split("/")
        if len(parts) > 2 and parts[1].startswith("@"):
            return "/".join(parts[1:3])
        return parts[1]
    if path.startswith("src/scss") or path.startswith("src/styles"):
        return "src styles"
    if path.startswith("src/app/"):
        return "src app"
    if path.startswith("angular:"):
        return "angular virtual"
    if path.startswith("css-inline-fonts:"):
        return "css inline fonts"
    return "src other"


def sum_groups(inputs):
    groups = {}
    for path, meta in inputs.items():
        group = group_input(path)
        groups[group] = groups.get(group, 0) + int(meta.get("bytes", 0))
    return sorted(groups.items(), key=lambda item: item[1], reverse=True)


def top_inputs(inputs, prefix=None, limit=10):
    rows = []
    for path, meta in inputs.items():
        if prefix and not path.startswith(prefix):
            continue
        rows.append((path, int(meta.get("bytes", 0))))
    return sorted(rows, key=lambda item: item[1], reverse=True)[:limit]


def entry_output_size(outputs):
    total = 0
    for path, meta in outputs.items():
        if not meta.get("entryPoint"):
            continue
        if path.endswith(".js") or path.endswith(".css"):
            total += int(meta.get("bytes", 0))
    return total


def read_text(path):
    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return ""


def find_text(project_root, patterns):
    """Scan source files for patterns that cannot be detected via stats.json (e.g. CDN URLs)."""
    matches = {}
    src_dir = project_root / "src"
    if not src_dir.exists():
        return matches
    for path in src_dir.rglob("*"):
        if path.suffix not in [".ts", ".scss", ".css", ".html"]:
            continue
        text = read_text(path)
        for label, pattern in patterns.items():
            if pattern in text:
                matches.setdefault(label, []).append(path.relative_to(project_root).as_posix())
    return matches


# More specific entries must come before their prefixes so the inner loop
# matches the narrower package name first.
_WATCH_PACKAGES = [
    "@frontend-common/ng-form-builder",
    "@frontend-common/ng-widget",
    "@angular/material",
    "@codemirror",
    "@lezer",
    "@ngx-translate",
    "sweetalert2",
    "lodash-es",
    "lodash",
    "codemirror",
    "chart.js",
    "ng2-charts",
    "sortablejs",
    "short-unique-id",
    "moment",
    "luxon",
    "@frontend-common",
]


def find_initial_packages(initial_inputs):
    """
    Return a dict mapping watched package names to a list of their input paths
    found in the initial bundle. Only examines node_modules entries.
    """
    found = {}
    for path in initial_inputs:
        if not path.startswith("node_modules/"):
            continue
        parts = path.split("/")
        if len(parts) > 2 and parts[1].startswith("@"):
            pkg_name = "/".join(parts[1:3])
        else:
            pkg_name = parts[1] if len(parts) > 1 else ""
        for watch in _WATCH_PACKAGES:
            if pkg_name == watch or pkg_name.startswith(watch + "/"):
                found.setdefault(watch, []).append(path)
                break
    return found


def route_summary(project_root):
    route_files = []
    for path in (project_root / "src").rglob("*.ts"):
        if path.name.endswith(".spec.ts"):
            continue
        text = read_text(path)
        if "Routes" in text or "provideRouter" in text or "RouterModule.forRoot" in text:
            route_files.append((path, text))

    # Negative lookbehind avoids matching loadComponent as an eager component ref.
    eager_pattern = re.compile(r"(?<![Ll]oad)component\s*:")
    lazy_pattern = re.compile(r"load(?:Component|Children)\s*:")

    component_refs = 0
    lazy_refs = 0
    files = []
    for path, text in route_files:
        component_refs += len(eager_pattern.findall(text))
        lazy_refs += len(lazy_pattern.findall(text))
        files.append(path.relative_to(project_root).as_posix())

    return {
        "component_refs": component_refs,
        "lazy_refs": lazy_refs,
        "files": files,
    }


def build_stats(project_root, stats_path, output_dir, production):
    output_dir.mkdir(parents=True, exist_ok=True)
    command = ["npm", "run", "build", "--", "--stats-json", f"--output-path={output_dir.as_posix()}"]
    if production:
        command.append("--configuration=production")
    subprocess.run(command, cwd=project_root, check=True)
    if not stats_path.exists():
        raise FileNotFoundError(f"Angular build 已完成，但找不到 stats.json： {stats_path}")


def recommendation_lines(project_root, init_inputs, all_inputs, baseline_size):
    groups = sum_groups(init_inputs)
    all_groups = sum_groups(all_inputs)
    packages = find_initial_packages(init_inputs)

    # Only Google Fonts detection still needs source file scanning (it's a CDN URL, not in stats).
    url_imports = find_text(project_root, {"google_fonts": "fonts.googleapis.com"})

    routes = route_summary(project_root)

    lines = []
    estimates = []
    item = 1

    # 1. Route-level lazy loading — only suggest when eager refs outnumber lazy refs.
    if routes["component_refs"] > 0 and routes["lazy_refs"] < routes["component_refs"]:
        files_hint = ", ".join(f"`{path}`" for path in routes["files"][:3]) or "路由檔案"
        src_app_size = next((size for group, size in groups if group == "src app"), 0)
        estimate = percent_range(src_app_size, baseline_size, 0.35, 0.65, 35.0)
        estimates.append(("route-level lazy loading", estimate))
        remaining = routes["component_refs"] - routes["lazy_refs"]
        lines += [
            f"{item}. 將 route-level 程式碼改成 `loadComponent` 或 `loadChildren` 分割。",
            "   " + add_estimate(
                f"在 {files_hint} 找到 {routes['component_refs']} 個 eager `component:` route 參照"
                f"，已有 {routes['lazy_refs']} 個 lazy；預計還有約 {remaining} 個可轉換。"
                f"優先轉換低頻頁面，讓它們離開 initial chunk。",
                estimate,
            ),
            "",
        ]
        item += 1

    # 2. @frontend-common heavy packages
    for pkg in ["@frontend-common/ng-form-builder", "@frontend-common/ng-widget"]:
        size = next((s for g, s in groups if g == pkg), 0)
        if not size:
            continue
        hit_count = len(packages.get(pkg, []))
        hint = f"（{hit_count} 個 input 在 initial bundle 中）" if hit_count else ""
        estimate = percent_range(size, baseline_size, 0.25, 0.55, 30.0)
        estimates.append((pkg, estimate))
        lines += [
            f"{item}. 將 `{pkg}` 隔離到 feature routes 後面。",
            "   " + add_estimate(
                f"它在 initial bundle 中佔 {human_size(size)}{hint}。"
                f"讓 dashboard/list routes 不直接引用此 package，只有進入表單或 widget-heavy 畫面時才載入。",
                estimate,
            ),
            "",
        ]
        item += 1

    # 3. Global SCSS
    styles_size = next((s for g, s in groups if g == "src styles"), 0)
    if styles_size:
        estimate = percent_range(styles_size, baseline_size, 0.20, 0.45, 12.0)
        estimates.append(("global SCSS", estimate))
        lines += [
            f"{item}. 縮減 global SCSS。",
            "   " + add_estimate(
                f"global styles 在 initial bundle 中佔 {human_size(styles_size)}。"
                f"將 feature-specific styles 移到 component styles，移除重複的 shared-library imports，"
                f"並修正可能影響 minification 的 CSS warnings。",
                estimate,
            ),
            "",
        ]
        item += 1

    # 4. Fonts
    font_size = next((s for g, s in groups if g == "css inline fonts"), 0)
    if font_size or "google_fonts" in url_imports:
        estimate = percent_range(max(font_size, 120000), baseline_size, 0.20, 0.55, 4.0)
        estimates.append(("global fonts", estimate))
        lines += [
            f"{item}. 精簡全域字型載入。",
            "   " + add_estimate(
                "只保留設計系統實際使用的 font family 與 weight，"
                "並移除 global SCSS 與 `src/index.html` 之間重複的 font 宣告。",
                estimate,
            ),
            "",
        ]
        item += 1

    # 5. Chart.js
    if "ng2-charts" in packages or "chart.js" in packages:
        chart_size = next((s for g, s in groups if g in ("chart.js", "ng2-charts")), 0)
        estimate = percent_range(chart_size, baseline_size, 0.30, 0.70, 8.0)
        estimates.append(("Chart.js", estimate))
        lines += [
            f"{item}. 避免全域註冊 Chart.js default registerables。",
            "   " + add_estimate(
                f"`withDefaultRegisterables()` 會把大量 Chart.js 支援拉進 initial bundle"
                f"（目前在 initial bundle 中佔 {human_size(chart_size)}）。"
                f"只註冊實際需要的 controllers/elements/scales，或將 charts provider 放到 lazy report/dashboard routes。",
                estimate,
            ),
            "",
        ]
        item += 1

    # 6. CodeMirror
    if "@codemirror" in packages or "codemirror" in packages:
        codemirror_size = sum(s for g, s in groups if g.startswith("@codemirror") or g.startswith("@lezer") or g == "codemirror")
        hit_count = len(packages.get("@codemirror", [])) + len(packages.get("codemirror", []))
        estimate = percent_range(codemirror_size, baseline_size, 0.25, 0.60, 12.0)
        estimates.append(("CodeMirror", estimate))
        lines += [
            f"{item}. Lazy-load CodeMirror。",
            "   " + add_estimate(
                f"CodeMirror 在 initial bundle 中佔 {human_size(codemirror_size)}（{hit_count} 個 inputs）。"
                f"如果首屏不需要 editor，改成開啟 editor 時 dynamic import CodeMirror，或 lazy-load 包含此功能的 feature。",
                estimate,
            ),
            "",
        ]
        item += 1

    # 7. moment / luxon — nearly impossible to tree-shake
    for pkg, label in [("moment", "moment.js"), ("luxon", "luxon")]:
        if pkg not in packages:
            continue
        pkg_size = next((s for g, s in groups if g == pkg), 0)
        estimate = percent_range(pkg_size, baseline_size, 0.40, 0.80, 15.0)
        estimates.append((label, estimate))
        lines += [
            f"{item}. 替換或精簡 {label}。",
            "   " + add_estimate(
                f"`{pkg}` 在 initial bundle 中佔 {human_size(pkg_size)}，且幾乎無法 tree-shake。"
                f"考慮改用 `date-fns`（逐函式 tree-shaking）或原生 `Temporal` API，"
                f"或至少只在 lazy route 後面載入。",
                estimate,
            ),
            "",
        ]
        item += 1

    # 8. Lodash
    if "lodash" in packages or "lodash-es" in packages:
        lodash_size = sum(s for g, s in groups if g in ("lodash", "lodash-es"))
        estimate = percent_range(lodash_size, baseline_size, 0.15, 0.35, 8.0)
        estimates.append(("lodash", estimate))
        lines += [
            f"{item}. 替換過大的 lodash/CommonJS imports。",
            "   " + add_estimate(
                f"lodash 在 initial bundle 中佔 {human_size(lodash_size)}。"
                f"優先使用 native APIs（`Array.isArray`、`Object.entries` 等），"
                f"或改用 `lodash-es` single-function imports。"
                f"同時檢查是否有 shared packages 把 `lodash` 或 `ajv` 帶進 initial chunk。",
                estimate,
            ),
            "",
        ]
        item += 1

    # 9. SweetAlert2
    if "sweetalert2" in packages:
        sweetalert_size = next((s for g, s in groups if g == "sweetalert2"), 0)
        paths_str = ", ".join(f"`{p}`" for p in packages["sweetalert2"][:2])
        estimate = percent_range(sweetalert_size, baseline_size, 0.35, 0.80, 4.5)
        estimates.append(("SweetAlert2", estimate))
        lines += [
            f"{item}. Lazy-load SweetAlert2。",
            "   " + add_estimate(
                f"SweetAlert2 在 initial bundle 中佔 {human_size(sweetalert_size)}（{paths_str}）。"
                f"將 popup methods 改成 `await import('sweetalert2')`，讓 dialog code 只有在使用時才載入。",
                estimate,
            ),
            "",
        ]
        item += 1

    # 10. short-unique-id
    if "short-unique-id" in packages:
        uid_size = next((s for g, s in groups if g == "short-unique-id"), 0)
        estimate = percent_range(uid_size, baseline_size, 0.60, 0.95, 2.0)
        estimates.append(("short-unique-id", estimate))
        lines += [
            f"{item}. 如果用法單純，替換 `short-unique-id`。",
            "   " + add_estimate(
                f"`short-unique-id` 在 initial bundle 中佔 {human_size(uid_size)}。"
                f"如果 ID 只需要本地唯一性，使用 `crypto.randomUUID()` 或小型本地 helper，"
                f"避免 CommonJS optimization bailout。",
                estimate,
            ),
            "",
        ]
        item += 1

    # 11. SortableJS
    if "sortablejs" in packages:
        sortable_size = next((s for g, s in groups if g == "sortablejs"), 0)
        paths_str = ", ".join(f"`{p}`" for p in packages["sortablejs"][:2])
        estimate = percent_range(sortable_size, baseline_size, 0.35, 0.80, 3.0)
        estimates.append(("SortableJS", estimate))
        lines += [
            f"{item}. 只在 drag/drop 編輯畫面載入 SortableJS。",
            "   " + add_estimate(
                f"SortableJS 在 initial bundle 中佔 {human_size(sortable_size)}（{paths_str}）。"
                f"lazy-load 這些 routes/components，或在初始化拖曳行為時 dynamic import Sortable。",
                estimate,
            ),
            "",
        ]
        item += 1

    # 12. @angular/material — only flag when it's a meaningful portion of the initial bundle
    material_size = next((s for g, s in groups if g == "@angular/material"), 0)
    if material_size > 100000 and baseline_size > 0 and material_size / baseline_size > 0.05:
        all_material_size = next((s for g, s in all_groups if g == "@angular/material"), 0)
        estimate = percent_range(material_size, baseline_size, 0.10, 0.30, 15.0)
        estimates.append(("@angular/material", estimate))
        lines += [
            f"{item}. 減少 initial bundle 中 `@angular/material` 的體積。",
            "   " + add_estimate(
                f"`@angular/material` 在 initial bundle 中佔 {human_size(material_size)}"
                f"（全部 chunks 合計 {human_size(all_material_size)}）。"
                f"確認只有首屏真正需要的 Material modules 被 eager import，其餘移至 lazy routes。",
                estimate,
            ),
            "",
        ]
        item += 1

    if not lines:
        lines = [
            "未偵測到高信心的自動建議。",
            "請檢查下方最大的 package/source inputs，並評估 lazy loading、替換過大的 imports，或將 feature-only code 移出 initial route。",
            "",
        ]

    return lines, estimates


def combined_estimate(estimates):
    ranges = [value for _, value in estimates if value]
    if not ranges:
        return None
    # Recommendations overlap heavily. Apply a conservative overlap discount
    # instead of summing every item directly.
    low = min(sum(value[0] for value in ranges) * 0.55, 55.0)
    high = min(sum(value[1] for value in ranges) * 0.65, 70.0)
    return (round(low, 1), round(max(low, high), 1))


def write_report(project_root, stats_path, output_path):
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    all_inputs = stats.get("inputs", {})
    outputs = stats.get("outputs", {})
    if not all_inputs:
        raise ValueError(f"stats 檔案中找不到 esbuild inputs： {stats_path}")

    init_inputs = initial_bundle_inputs(outputs)
    # Fallback for older Angular builders that don't embed per-chunk inputs in outputs.
    if not init_inputs:
        init_inputs = all_inputs

    groups = sum_groups(init_inputs)
    baseline_size = entry_output_size(outputs)
    lazy_only_count = len(all_inputs) - len(init_inputs)

    lines = [
        "# Angular Package 分析建議",
        "",
        "## 估算摘要",
        "",
        f"- **initial entry bundle 基準**：`{human_size(baseline_size)}`",
        f"- **initial bundle 檔案數**：涵蓋 `{len(init_inputs)}` 個 input 檔案（另有 `{lazy_only_count}` 個只在 lazy chunks）",
        "",
        "> [!NOTE]",
        "> 下方百分比為 heuristic 估算，根據 Angular stats 的 input/output 大小推導；實際結果需修改後重新 build 驗證。",
        "> lazy loading 類建議主要降低首屏 initial bundle，不代表整體下載總量永久消失。",
        "",
        "## 目前 Initial Bundle 體積熱點",
        "",
        "| 模組 / 目錄 / 套件 | 佔用體積 |",
        "| :--- | :--- |",
    ]

    for group, size in groups[:12]:
        lines.append(f"| `{group}` | {human_size(size)} |")

    lines += [
        "",
        "## 建議修改項目",
        "",
    ]
    recommendation_text, estimates = recommendation_lines(project_root, init_inputs, all_inputs, baseline_size)
    lines += recommendation_text

    combined = combined_estimate(estimates)
    lines += [
        "## 總體減少幅度預估",
        "",
        f"- 若優先處理前幾項高影響建議，initial bundle 有機會減少：**{format_percent_range(combined)}**。",
        "- 此總體估算已用重疊折扣處理，避免把 route lazy loading、package isolation、dynamic import 的效果重複相加。",
        "",
        "## 最大的 Source Files（Initial Bundle）",
        "",
        "| 檔案路徑 | 佔用體積 |",
        "| :--- | :--- |",
    ]
    for path, size in top_inputs(init_inputs, "src/app/", 12):
        lines.append(f"| `{path}` | {human_size(size)} |")

    lines += [
        "",
        "## 最大的 Package Inputs（Initial Bundle）",
        "",
        "| 套件內檔案路徑 | 佔用體積 |",
        "| :--- | :--- |",
    ]
    for path, size in top_inputs(init_inputs, "node_modules/", 15):
        lines.append(f"| `{path}` | {human_size(size)} |")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="產生 Angular bundle/package 體積建議報告。")
    parser.add_argument("--project-root", default=".", help="Angular 專案根目錄，預設為目前目錄。")
    parser.add_argument("--stats", help="要分析的既有 Angular stats.json；未指定時會執行 build。")
    parser.add_argument("--output", help="Markdown 報告輸出路徑，預設為 dist/package-analysis/package-suggestions.md。")
    parser.add_argument("--skip-build", action="store_true", help="不要執行 build；要求 --stats 指定的檔案必須已存在。")
    parser.add_argument(
        "--production",
        action="store_true",
        help="Build 時加上 --configuration=production（建議用於準確的 bundle size 分析）。",
    )
    args = parser.parse_args()

    project_root = Path(args.project_root).resolve()
    output_dir = project_root / DEFAULT_OUTPUT_DIR
    stats_path = Path(args.stats).resolve() if args.stats else output_dir / "stats.json"
    output_path = Path(args.output).resolve() if args.output else output_dir / "package-suggestions.md"

    if not stats_path.exists():
        if args.skip_build:
            raise FileNotFoundError(f"已設定 --skip-build，但 stats 檔案不存在： {stats_path}")
        build_stats(project_root, stats_path, output_dir, production=args.production)

    write_report(project_root, stats_path, output_path)
    print(f"已寫入建議報告： {output_path}")


if __name__ == "__main__":
    main()
