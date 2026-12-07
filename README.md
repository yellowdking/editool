# EdiTool

面向 Windows 与 macOS 的纯本地离线 PDF 转 Word (`.docx`) 桌面应用与命令行工具（`v3.2.0`）。

---

## 主要功能

- **跨平台即开即用**
  - **Windows 10 / 11 (64-bit)**：单文件免安装版 `.exe` 及便携包 `.zip`；可在「设置 -> 数据与关于」开启便携模式或同级新建 `portable.flag`，配置与历史记录自动保存在同级 `EdiTool_Data\`。
  - **macOS 14.0+ (Apple Silicon `arm64` / Intel `x64`)**：独立 `.dmg` 安装镜像，拖入「应用程序」即可运行。
- **双模式版面转换**
  - **流式文档（`flowing`）**：重排段落、标题层级、多栏阅读顺序、列表、超链接与目录书签，便于二次编辑。
  - **精准版面（`exact`）**：按原始页面坐标还原定版视觉布局。
- **表格还原、专注正文与自定义区域**
  - 支持有框线表、三线表、无框线表及跨页续表合并。
  - 支持「专注正文」自动跳过封面、版权页、空白页等非正文页，并可选保留点状制表位对齐的目录页。
  - 预览区支持可视化拖拽调整正文、页眉、页脚识别范围，可应用至单页或全部页面。
- **纯本地离线高精度 OCR**
  - 内置高精度与快速双档位本地离线识别模型，零云端依赖、无需联网即可开箱使用，支持扫描页四向（0°/90°/180°/270°）自动纠正，也可按需切换系统原生识别。
  - 自动识别并剥离扫描页中的页眉、页脚与页码（保留页底注释），转换为原生 Word 页眉页脚与动态页码。
- **浅色 / 深色 / 跟随系统主题**
  - 支持侧边栏或快捷键一键切换，窗口边框与界面内容同步平滑过渡。

---

## 下载与运行

前往 [GitHub Releases](https://github.com/yellowdking/editool/releases/latest) 下载对应系统安装包：

1. **`EdiTool-macos-arm64.dmg`**：macOS 14.0+ (Apple Silicon M1–M4) 安装镜像。
2. **`EdiTool-macos-x64.dmg`**：macOS 14.0+ (Intel) 安装镜像。
3. **`EdiTool-windows-x64.exe`**：Windows 10/11 (64-bit) 单文件免安装版，双击即用。
4. **`EdiTool-windows-x64.zip`**：Windows 便携包（含 `EdiTool.exe` 与 `便携模式说明.txt`）。
5. **`SHA256SUMS.txt`**：SHA-256 校验值清单：
   ```powershell
   # Windows PowerShell
   Get-FileHash .\EdiTool-windows-x64.exe -Algorithm SHA256
   ```
   ```bash
   # macOS 终端
   shasum -a 256 EdiTool-macos-arm64.dmg
   ```

> Windows 首次运行若遇 SmartScreen 提示，点击「更多信息」->「仍要运行」；macOS 首次打开若遇拦截，可在「系统设置 -> 隐私与安全性」中点击「仍要打开」，或在终端执行：`xattr -cr /Applications/EdiTool.app`

默认数据目录：
- **Windows**：`%LOCALAPPDATA%\EdiTool\`（便携模式为 `<EXE同级>\EdiTool_Data\`）
- **macOS**：`~/Library/Application Support/EdiTool/`

```text
EdiTool 数据目录/
├── config.json
├── history.db
├── worker.log
└── crash.log
```

---

## 快捷键

| Windows | macOS | 说明 |
|---|---|---|
| `Ctrl + 1 / 2 / 3` | `⌘ + 1 / 2 / 3` | 切换工作台 / 历史记录 / 设置 |
| `Ctrl + Shift + T` | `⌘ + Shift + T` | 切换浅色 / 深色主题 |
| `Ctrl + O` | `⌘ + O` | 选择 PDF 文件 |
| `Ctrl + Shift + O` | `⌘ + Shift + O` | 选择文件夹 |
| `Ctrl + Return` | `⌘ + Return` | 开始转换 |
| `Esc` | `Esc` | 停止转换 |
| `Delete` / `Backspace` | `Delete` / `Backspace` | 移除队列选中项 |
| `Return` / `Enter` | `Return` / `Enter` | 执行选中项默认操作 |
| `Alt + Up` / `Alt + Down` | `⌥ + Up` / `⌥ + Down` | 调整队列顺序 |
| `Left` / `Right` / `PgUp` / `PgDn` | `Left` / `Right` / `PgUp` / `PgDn` | 预览翻页 |
| `Ctrl + + / - / 0` / `Ctrl + 滚轮` | `⌘ + + / - / 0` / `⌘ + 滚轮` | 预览缩放 / 适应窗口 |
| `Ctrl + F` | `⌘ + F` | 历史记录搜索聚焦 |
| — | `⌘ + ,` | 打开设置 |

---

## 命令行（CLI）

```powershell
# 查看版本
.\EdiTool-windows-x64.exe --version

# 常规转换
.\EdiTool-windows-x64.exe convert "报告.pdf" -o "D:\Output" --mode flowing --preset general

# 本地离线高精度识别扫描书籍并开启专注正文
.\EdiTool-windows-x64.exe convert "扫描书.pdf" --preset scan --ocr-model accurate --body-only --keep-toc-in-body
```

macOS 下可直接调用 `/Applications/EdiTool.app/Contents/MacOS/EdiTool`（参数一致）。

| 参数 | 说明 |
|---|---|
| `-o, --output <dir>` | 输出目录（默认与源文件同目录） |
| `--mode flowing\|exact` | 转换模式 |
| `--preset general\|academic\|table\|scan` | 场景预设 |
| `--pages "1-5, 8"` | 页码范围 |
| `--ocr auto\|force\|off` | OCR 触发策略 |
| `--ocr-engine neural\|local` | 本地离线识别引擎 |
| `--ocr-model accurate\|fast` | 离线识别模型档位（默认 `accurate`） |
| `--body-only` | 专注正文 |
| `--keep-toc-in-body` | 专注正文时保留目录页 |
| `--hf native\|ignore\|keep_body` | 页眉页脚处理 |
| `--conflict auto_rename\|overwrite\|skip` | 重名文件处理策略 |
| `--password <pw>` | 加密 PDF 打开密码 |
| `--json-report <file>` | 输出 JSON 报告路径 |
| `-q, --quiet` | 静默模式 |

退出码：`0` 全部成功 / `1` 部分或全部失败 / `2` 参数错误。

---

## 模块化目录结构与扩展指引

代码按单一职责拆分为独立子模块（原有顶层入口文件均保留向后兼容门面），定位修复或新增功能时可直接定位对应目录：

| 目录 / 模块 | 职责范围 |
|---|---|
| `src/inkflow_pdf/engine/registry.py` | 插件化扩展注册中心（新增转换模式 `register_converter`、离线识别后端 `register_ocr_provider`、文档后处理钩子 `register_postprocessor`） |
| `src/inkflow_pdf/engine/preprocess/` | PDF 预处理：`watermarks.py`（去水印）、`cleaning.py`（裁切框与几何归一化）、`zones.py`（识别区域计算与自动建议）、`bands.py`（页眉页脚提取） |
| `src/inkflow_pdf/engine/flowing/` | 流式转换：`layout_xycut.py`（分栏与行合并）、`native_parser.py`（段落标题解析）、`media.py`（图片提取）、`ocr_adapter.py`（扫描页适配）、`docx_writer.py`（Word 写入） |
| `src/inkflow_pdf/engine/exact/` | 精准版面：`primitives.py`（坐标换算）、`shapes_media.py`（文本框与锚定图片）、`tables_text.py`（定版表格与样式）、`ocr_bands.py`（分区识别） |
| `src/inkflow_pdf/engine/tables/` | 表格识别：`cells_geometry.py`（网格与列宽约束）、`lattice_three_line.py`（有框线表与三线表）、`stream_shaded.py`（无框线与底纹表）、`merger.py`（跨页续表合并） |
| `src/inkflow_pdf/engine/ocr/` | 离线识别：`neural_runtime.py`（本地模型会话）、`neural_ops.py`（检测框与解码）、`neural_backend.py`（方向纠正与高低档联动）、`smart_hf_rules.py` / `smart_hf.py`（智能页眉页脚识别剥离）、`skew_grid.py` / `toc_margins.py` / `rebuilder.py`（版面重建） |
| `src/inkflow_pdf/engine/typography/` | 中文字体排印：`aliases.py`（字体映射）、`docx_runs.py`（伪空格清理与生僻字拆分）、`system_fonts.py`（系统字体检索） |
| `src/inkflow_pdf/engine/book/` | 书籍专注正文：`pre_ocr.py`（识别前封面/空白过滤）、`classifier.py`（页面角色分类）、`refiner.py`（跨页断句合并与注释标记） |
| `src/inkflow_pdf/engine/ooxml/` | Word 合规净化：`headers_bookmarks.py`（书签与页眉页脚）、`links_forms.py`（目录超链接与表单批注）、`opc_repair.py`（OOXML 结构修复） |
| `src/inkflow_pdf/ui/themes/` | 主题样式：`tokens.py`（浅色/深色色板与字体）、`stylesheet.py`（QSS 样式表）、`manager.py`（主题状态管理） |
| `src/inkflow_pdf/ui/queue/` | 队列组件：`model.py`（队列数据）、`delegate.py`（卡片绘制）、`view.py`（交互列表）、`quick_bar.py`（快捷页码与密码栏） |
| `src/inkflow_pdf/ui/preview/` | 预览与分区：`thumbs.py`（缩略图栏）、`zone_canvas.py`（正文/页眉/页脚拖拽画布）、`zone_report_mixin.py`（分区控制与预检报告）、`panel.py`（预览主面板） |
| `src/inkflow_pdf/ui/workbench/` | 工作台页面：`page.py`（主界面布局）、`actions_mixin.py`（队列动作与拖拽导入）、`capture_mixin.py`（自动化场景快照） |
| `src/inkflow_pdf/ui/shell/` | 主窗口外壳：`window.py`（导航栏与单实例唤醒）、`theme_mixin.py`（平滑主题过渡）、`worker_mixin.py`（后台子进程调度）、`dialogs_overlay.py`（弹窗与遮罩） |

打包配置 `packaging/inkflow.spec` 已启用 `collect_submodules("inkflow_pdf")` 且不限制安装包体积，后续在 `src/inkflow_pdf/` 下新增任何子模块均会自动纳入 Windows 与 macOS 安装包。

---

## 开发与构建

环境要求：Python 3.12 – 3.15（Windows 10/11 x64 或 macOS 14.0+）。

### Windows

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt -r requirements-dev.txt
.\.venv\Scripts\pip.exe install --no-deps -e .
.\.venv\Scripts\python.exe packaging\fetch_ocr_models.py

$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest tests/unit -v
.\.venv\Scripts\python.exe -m pytest tests/benchmark -v
pwsh -NoProfile -ExecutionPolicy Bypass -File packaging\build.ps1
.\.venv\Scripts\python.exe -m pytest tests/e2e -v
```

### macOS

```bash
python3 -m venv .venv
.venv/bin/pip install --prefer-binary -e ".[dev]"
.venv/bin/python packaging/fetch_ocr_models.py

QT_QPA_PLATFORM=offscreen .venv/bin/pytest tests/unit -v
QT_QPA_PLATFORM=offscreen .venv/bin/pytest tests/benchmark -v
bash packaging/build_macos.sh --arch arm64 --python .venv/bin/python --pyinstaller .venv/bin/pyinstaller
QT_QPA_PLATFORM=offscreen .venv/bin/pytest tests/e2e -v
```
