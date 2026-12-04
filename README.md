# EdiTool

面向 Windows 与 macOS 的 PDF 转 Word (`.docx`) 桌面应用与命令行工具（`v2.0.0`）。

---

## 主要功能

- **跨平台即开即用**
  - **Windows 10 / 11 (64-bit)**：单文件免安装版 `.exe`（~66 MiB）及便携包 `.zip`；可在「设置 -> 数据与关于」开启便携模式或同级新建 `portable.flag`，配置与历史记录自动保存在同级 `EdiTool_Data\`。
  - **macOS 14.0+ (Apple Silicon `arm64` / Intel `x64`)**：独立 `.dmg` 安装镜像，拖入「应用程序」即可运行。
- **双模式版面转换**
  - **流式文档（`flowing`）**：重排段落、标题层级、多栏阅读顺序、列表、超链接与目录书签，便于二次编辑。
  - **精准版面（`exact`）**：按原始页面坐标还原定版视觉布局。
- **表格还原、专注正文与自定义区域**
  - 支持有框线表、三线表、无框线表及跨页续表合并。
  - 支持「专注正文」自动跳过封面、版权页、空白页等非正文页，并可选保留点状制表位对齐的目录页。
  - 预览区支持可视化拖拽调整正文、页眉、页脚识别范围，可应用至单页或全部页面。
- **多源 OCR 识别**
  - 默认内置官方在线 OCR 服务开箱即用，离线时自动回退系统本地识别（Windows 本地 OCR / macOS Vision），支持接入自建 [`ocr-hub`](https://github.com/yellowdking/ocr-hub) 服务及扫描页方向自动纠正。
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

# 指定自建 ocr-hub 转换扫描书籍并开启专注正文
.\EdiTool-windows-x64.exe convert "扫描书.pdf" --preset scan --ocr-hub-url 127.0.0.1:18620 --body-only --keep-toc-in-body
```

macOS 下可直接调用 `/Applications/EdiTool.app/Contents/MacOS/EdiTool`（参数一致）。

| 参数 | 说明 |
|---|---|
| `-o, --output <dir>` | 输出目录（默认与源文件同目录） |
| `--mode flowing\|exact` | 转换模式 |
| `--preset general\|academic\|table\|scan` | 场景预设 |
| `--pages "1-5, 8"` | 页码范围 |
| `--ocr auto\|force\|off` | OCR 触发策略 |
| `--ocr-engine auto\|official\|ocr_hub\|custom\|local` | OCR 识别引擎 |
| `--ocr-hub-url <url>` | 自定义 OCR 服务地址（如 `127.0.0.1:18620`） |
| `--ocr-hub-key <key>` | 自定义 OCR 访问密钥 |
| `--ocr-hub-model accurate\|fast` | 自定义 OCR 识别档位 |
| `--body-only` | 专注正文 |
| `--keep-toc-in-body` | 专注正文时保留目录页 |
| `--hf native\|ignore\|keep_body` | 页眉页脚处理 |
| `--conflict auto_rename\|overwrite\|skip` | 重名文件处理策略 |
| `--password <pw>` | 加密 PDF 打开密码 |
| `--json-report <file>` | 输出 JSON 报告路径 |
| `-q, --quiet` | 静默模式 |

退出码：`0` 全部成功 / `1` 部分或全部失败 / `2` 参数错误。

---

## 开发与构建

环境要求：Python 3.12 – 3.15（Windows 10/11 x64 或 macOS 14.0+）。

### Windows

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt -r requirements-dev.txt
.\.venv\Scripts\pip.exe install --no-deps -e .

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

QT_QPA_PLATFORM=offscreen .venv/bin/pytest tests/unit -v
QT_QPA_PLATFORM=offscreen .venv/bin/pytest tests/benchmark -v
bash packaging/build_macos.sh --arch arm64 --python .venv/bin/python --pyinstaller .venv/bin/pyinstaller
QT_QPA_PLATFORM=offscreen .venv/bin/pytest tests/e2e -v
```
