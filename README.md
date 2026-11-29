# EdiTool

面向 Windows 的免安装单文件 PDF 转 Word (`.docx`) 桌面应用与命令行工具（`v1.3.0`）。

---

## 主要功能

- **单文件免安装与便携模式**
  - 单文件 `.exe`（~67 MiB），双击即用，支持拖拽 PDF 或文件夹至图标直接入队。
  - 在「设置 -> 数据与关于」开启便携模式或同级创建 `portable.flag`，配置与历史记录自动保存在同级 `EdiTool_Data\` 目录。
- **双模式版面转换**
  - **流式文档（`flowing`）**：重排段落、标题层级、多栏阅读顺序、列表、超链接与目录书签，便于二次编辑。
  - **精准版面（`exact`）**：按原始页面坐标还原定版视觉布局。
- **表格还原与书籍专注正文**
  - 支持有框线表格、三线表与无框线报表的合并单元格及跨页续表合并。
  - 支持「专注正文」自动跳过封面、版权页、空白页等非正文页，并可保留点状制表位对齐的目录页。
- **灵活 OCR 引擎（`ocr-hub` + 本地离线兜底）**
  - 支持接入自建或本机 [`ocr-hub`](https://github.com/yellowdking/ocr-hub) 服务（免配置自动握手或密钥鉴权，可选 `accurate` / `fast` 档位）。
  - 默认 `auto` 模式优先连接在线 `ocr-hub`，未启动或离线时自动回退系统本地离线 OCR。

---

## 下载与运行

前往 [GitHub Releases](https://github.com/yellowdking/editool/releases/latest) 下载：

1. **`EdiTool-windows-x64.exe`**：单文件免安装版，直接双击运行。
2. **`EdiTool-windows-x64.zip`**：含 `EdiTool.exe` 与 `便携模式说明.txt`。
3. **`SHA256SUMS.txt`**：SHA-256 校验值清单：
   ```powershell
   Get-FileHash .\EdiTool-windows-x64.exe -Algorithm SHA256
   ```

默认数据目录为 `%LOCALAPPDATA%\EdiTool\`（便携模式为 `<EXE同级>\EdiTool_Data\`）：

```text
EdiTool 数据目录/
├── config.json
├── history.db
├── worker.log
└── crash.log
```

---

## 快捷键

| 快捷键 | 说明 |
|---|---|
| `Ctrl + O` / `Ctrl + Shift + O` | 选择文件 / 选择文件夹 |
| `Ctrl + Return` | 开始转换 |
| `Esc` | 停止转换 |
| `Delete` / `Backspace` | 移除选中项 |
| `Return` / `Enter` | 执行选中项默认操作 |
| `Alt + Up` / `Alt + Down` | 调整队列顺序 |
| `Left` / `Right` / `PgUp` / `PgDn` | 预览翻页 |
| `Ctrl + +` / `Ctrl + -` / `Ctrl + 0` / `Ctrl + 滚轮` | 预览缩放 / 适应窗口 |
| `Ctrl + F` | 历史记录搜索聚焦 |

---

## 命令行（CLI）

```powershell
# 查看版本
.\EdiTool-windows-x64.exe --version

# 常规转换
.\EdiTool-windows-x64.exe convert "报告.pdf" -o "D:\Output" --mode flowing --preset general

# 指定 ocr-hub 转换扫描书籍并专注正文
.\EdiTool-windows-x64.exe convert "扫描书.pdf" --preset scan --ocr-engine ocr_hub --ocr-hub-url 127.0.0.1:18620 --body-only --keep-toc-in-body
```

参数说明：

| 参数 | 说明 |
|---|---|
| `-o, --output <dir>` | 输出目录（默认与源文件同目录） |
| `--mode flowing\|exact` | 转换模式 |
| `--preset general\|academic\|table\|scan` | 场景预设 |
| `--pages "1-5, 8"` | 页码范围 |
| `--ocr auto\|force\|off` | OCR 触发策略 |
| `--ocr-engine auto\|ocr_hub\|local` | OCR 识别引擎 |
| `--ocr-hub-url <url>` | OCR Hub 服务地址（默认 `127.0.0.1:18620`） |
| `--ocr-hub-key <key>` | OCR Hub 访问密钥 |
| `--ocr-hub-model accurate\|fast` | OCR Hub 识别精度 |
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

环境要求：Windows 10 / 11 (64-bit)，Python 3.12 – 3.15。

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt -r requirements-dev.txt
.\.venv\Scripts\pip.exe install --no-deps -e .
```

测试与构建：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest tests/unit -v
.\.venv\Scripts\python.exe -m pytest tests/benchmark -v
pwsh -NoProfile -ExecutionPolicy Bypass -File packaging\build.ps1
.\.venv\Scripts\python.exe -m pytest tests/e2e -v
```
