# web/static/vendor —— 本地内置（vendored）前端资源

> **为什么内置**：cpu75 与使用者的浏览器在**校园网内**，不能依赖外网 CDN；
> 仓库也**不引入 npm/Vite 构建步骤**（`web/` 下没有 `package.json`、没有 `node_modules`）。
> 浏览器只加载本目录下的文件，断网可用。

| 文件 | 版本 | 许可 | 来源（构建时一次性下载） | SHA-256 |
|---|---|---|---|---|
| `htmx.min.js` | 2.0.7 | BSD-2-Clause | `https://unpkg.com/htmx.org@2.0.7/dist/htmx.min.js` | `60231ae6ba9db3825eb15a261122d5f55921c4d53b66bf637dc18b4ee27c79f9` |
| `echarts.min.js` | 5.6.0 | Apache-2.0 | `https://unpkg.com/echarts@5.6.0/dist/echarts.min.js` | `bf4a223524e40b77c304bec67e1222cf551f14880cf42c69dc046558e11c07b1` |
| `codemirror6.bundle.js` | CodeMirror 6（codemirror@6.0.2 / @codemirror/* 6.x） | MIT | 见下方"CodeMirror bundle 构建记录" | `c6e6425ef390d099c6c62edc99701490ddaf81bb250f7b8fda9e8019de82ed02` |

校验方式（部署机可复核）：

```bash
cd trainlive/web/static/vendor
shasum -a 256 htmx.min.js echarts.min.js codemirror6.bundle.js
```

## CodeMirror bundle 构建记录

CodeMirror 6 是 ESM-only、按模块拆分的包，浏览器不能直接 `<script src>` 单个文件；
因此**在开发机一次性预构建**成 IIFE bundle 后提交，仓库本身不保留构建步骤。

包版本（构建时锁定）：

```
esbuild@0.25.10
codemirror@6.0.2
@codemirror/lang-yaml@6.1.2
@codemirror/lang-json@6.0.2
@codemirror/search@6.5.11
@codemirror/commands@6.9.0
```

入口（等价于仓库外的 `entry.js`，仅导出所需符号到 `window.TLCodeMirror`）：

```js
import { EditorState, Compartment } from "@codemirror/state";
import { EditorView, lineNumbers, highlightActiveLine, drawSelection,
         highlightSpecialChars, rectangularSelection, crosshairCursor, keymap, placeholder } from "@codemirror/view";
import { defaultKeymap, history, historyKeymap, indentWithTab } from "@codemirror/commands";
import { syntaxHighlighting, defaultHighlightStyle, bracketMatching, foldGutter,
         foldKeymap, indentOnInput, indentUnit } from "@codemirror/language";
import { searchKeymap, highlightSelectionMatches, search } from "@codemirror/search";
import { yaml } from "@codemirror/lang-yaml";
import { json } from "@codemirror/lang-json";
window.TLCodeMirror = { /* 上述全部符号 */ version: "6" };
```

构建命令：

```bash
esbuild entry.js --bundle --format=iife --minify --target=es2020 \
  --legal-comments=none --outfile=web/static/vendor/codemirror6.bundle.js
```

升级步骤：改版本 → 重新构建 → 更新本文件的版本与 SHA-256 → 跑 `pytest tests/web`（有体积/可服务性断言）。
