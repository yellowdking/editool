# EdiTool

> **本地离线 PDF 转 Word 工作台** — 面向 Windows 的高保真、100% 离线 PDF 转 `.docx` 桌面应用与命令行工具

EdiTool 专为中文公文、双栏学术论文、复杂跨页报表与倾斜扫描件打造，提供完全离线、子进程隔离容错、开箱即用的 PDF 转 Word (`.docx`) 体验。所有文档解析、复杂表格重建与离线 OCR 均在本机完成，**绝不上传文档，绝不落盘打开密码或正文内容**。

---

## 核心特性

- **双模式高保真转换引擎**
  - **可编辑流式文档（Flowing，默认推荐）**：保留标题层级、段落重排、中文字体映射（`w:eastAsia`）、超链接、目录大纲与图文混排，支持严格双栏阅读序还原（LIS = 1.0）。
  - **精准保留版面（Exact）**：生成符合 Word 2016/2021 与 WPS 规范的 `<mc:AlternateContent>`（DrawingML + 轻 VML 回退），精准还原原始视觉坐标。
- **复杂表格增强与跨页续表合并**
  - 融合有框线（Lattice）与列投影（Stream）策略，准确恢复合并单元格（`gridSpan` / `vMerge`）、三线表与多行表头，自动规避 Word 63 列硬限并支持跨页表自动合并与表头重复（`w:tblHeader`）。
- **Windows 原生 WinRT 离线 OCR**
  - 智能预检自动区分原生文字页、纯图扫描页、隐形层混合页与缺 `/ToUnicode` 乱码页；自动纠偏倾斜扫描图并调用本机 Windows `Windows.Media.Ocr` 重建无假空格中文段落，零外置模型体积。
- **非破坏性去水印与 OOXML 零容忍安检**
  - 精准剥离斜向/平铺浅色水印与原生页眉页脚；每份输出 `.docx` 均经 `ooxml_sanitizer` 完成 OPC/XML 结构、合法页面尺寸（≤ 22 英寸）、唯一 `docPr/@id` 与色彩空间校验，杜绝 Word 打开报错。
- **子进程隔离与 ≤ 2 秒安全取消**
  - 全部转换在零 Qt 开销的独立 Worker 子进程中执行，损坏/崩溃文件自动隔离自愈；取消任务即时清理 `~inkflow_*.tmp` 临时文件，无僵尸进程残留。
- **双主题极简工作台（Paper Monochrome / Obsidian Graphite）**
  - 56px 极窄图标导航轨、虚拟化批量队列、可视化缩略图选页双向同步、转换质量体检报告与一键「强制 OCR 重转」，同步 Windows 11 原生深浅色标题栏。

---

## 快速下载（Windows 绿色便携版）

推荐普通 Windows 10/11 (64-bit) 用户直接下载绿色便携包，**无需安装 Python 或管理员权限**：

1. 前往 [GitHub Releases](https://github.com/yellowdking/editool/releases/latest) 下载最新版本的 **`EdiTool-win64-portable.zip`** 与校验文件 **`SHA256SUMS.txt`**。
2. （可选）在 PowerShell 中校验压缩包完整性：
   ```powershell
   Get-FileHash .\EdiTool-win64-portable.zip -Algorithm SHA256
   ```
3. 解压至任意目录，双击 **`EdiTool\EdiTool.exe`** 即可使用。
   > 若首次启动遇到 Windows Defender SmartScreen 提示“Windows 已保护你的电脑”，因开源软件未购买商业代码签名证书，点击 **「更多信息」→「仍要运行」** 即可。

程序目录保持只读清洁，全部用户配置、历史记录（滚动保留最近 500 条）与日志统一保存于：

```text
%LOCALAPPDATA%\EdiTool\
├── config.json
├── history.db
├── worker.log
└── crash.log
```

---

## 命令行使用（CLI）

无论是开发环境（`editool` / 兼容别名 `inkflow` / `python -m inkflow_pdf`）还是绿色便携版（`EdiTool.exe`），均支持零 Qt 冷启动的命令行批量转换：

```powershell
# 查看版本
editool --version
.\EdiTool.exe --version

# 单个或批量转换
editool convert "报告.pdf" -o "D:\Output" --mode flowing --preset general
.\EdiTool.exe convert "D:\PDFs\*.pdf" -o "D:\Output" --preset table --json-report report.json
```

常用参数：

| 参数 | 说明 |
|---|---|
| `-o, --output <dir>` | 指定输出目录（默认保存到源 PDF 同目录） |
| `--mode flowing\|exact` | 转换模式：可编辑流式（默认）或精准保留版面 |
| `--preset general\|academic\|table\|scan` | 场景预设：通用文档 / 学术论文 / 财务表格 / 扫描件 OCR |
| `--pages "1-5, 8, 12-15"` | 仅转换指定页码范围（支持中英文逗号与波浪/连字符） |
| `--ocr auto\|force\|off` | Windows WinRT 离线 OCR 策略 |
| `--hf native\|ignore\|keep_body` | 页眉页脚处理策略 |
| `--conflict auto_rename\|overwrite\|skip` | 重名文件处理策略（默认自动追加序号，绝不误覆盖） |
| `--password <pw>` | 加密 PDF 打开密码（仅驻留当次内存，绝不落盘） |
| `--json-report <file>` | 导出结构化 JSON 转换结果与质量指标报告 |
| `-q, --quiet` | 静默模式，仅输出错误信息 |

退出码约定：`0` 全部成功 / `1` 部分或全部失败 / `2` 参数或页码范围语法错误。

---

## 开发与测试

### 1. 环境准备

- 操作系统：Windows 10 / 11 (64-bit)
- Python：3.12 – 3.15

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt -r requirements-dev.txt
.\.venv\Scripts\pip.exe install --no-deps -e .
```

### 2. 启动 GUI 与视觉自检

```powershell
# 启动桌面工作台
.\.venv\Scripts\python.exe -m inkflow_pdf

# 启动并直接载入指定 PDF
.\.venv\Scripts\python.exe -m inkflow_pdf "D:\Docs\报告.pdf"

# 无头冒烟测试（验证工作台/历史/设置页面构建与零控件裁切）
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m inkflow_pdf --smoke-test

# 导出浅/深双主题 × 6 场景共 12 张 1200×760 视觉回归截图
.\.venv\Scripts\python.exe -m inkflow_pdf --capture-dir artifacts\captures
```

### 3. 本地构建便携版

使用仓库脚本一键打包 `--onedir` 便携目录、校验必含/禁用 DLL、验证冻结引擎导入并生成 `SHA256SUMS.txt`（严格 ≤ 120 MiB 门禁）：

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File packaging\build.ps1
```

产物输出在 `dist/`：
- `dist\EdiTool\EdiTool.exe`
- `dist\EdiTool-win64-portable.zip`（≤ 120 MiB）
- `dist\SHA256SUMS.txt`

### 4. 运行自动化测试

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest tests/unit -v
.\.venv\Scripts\python.exe -m pytest tests/benchmark -v
.\.venv\Scripts\python.exe -m pytest tests/e2e -v
```

---

## 项目架构

为保持零破坏性演进与稳定依赖边界，内部 Python 包名保持为 `inkflow_pdf`，对外品牌、CLI 命令与发行产物统一为 **EdiTool**：

```text
editool/
├── src/inkflow_pdf/
│   ├── main.py                # 统一入口（冷启动先分流 --worker / convert / --version，零 Qt 污染）
│   ├── cli.py                 # editool / inkflow 命令行工具
│   ├── worker_entry.py        # 零 Qt 隔离转换子进程入口
│   ├── core/                  # 数据模型、场景预设、页码解析、配置/历史持久化与文件系统工具
│   ├── ipc/                   # 帧协议与 WorkerManager（崩溃自愈、2s 强制取消、内存阈值回收）
│   ├── engine/                # 预检、预处理、表格增强、Flowing/Exact 转换、CJK 排版、OOXML 安检与 WinRT OCR
│   └── ui/                    # PySide6 双主题设计系统、纯 QPainter 矢量图标、工作台/历史/设置页面
├── packaging/
│   ├── inkflow.spec           # PyInstaller --onedir 瘦身打包规格（兼容 Python 3.12–3.15）
│   └── build.ps1              # 一键构建、DLL 审计、引擎自检与 ≤120 MiB 体积门禁脚本
├── tests/
│   ├── unit/                  # 核心/IPC、预处理/OCR、表格/版面、UI 壳层单元测试
│   ├── benchmark/             # T01–T12 离线合成基准集与 Layer 1–4 自动化质量验收
│   └── e2e/                   # GUI 冒烟、12 图视觉回归、单实例互斥与便携包隔离解包实跑验证
└── .github/workflows/         # Windows CI 全量测试、便携包构建与自动 Release 工作流
```

---

## 性能与质量基准

基于离线合成基准集（T01–T12，涵盖中文公文与生僻字、双栏学术论文、复杂跨页合并表、多色彩空间图文、混合横竖/裁剪页、斜向平铺水印、倾斜扫描/缺 `/ToUnicode` 乱码页、表单批注目录与 120 页长文档压测）的实测表现：

| 评测维度 | 门禁指标 | 实测结果 | 状态 |
|---|---|---|---|
| Layer 1 OPC / OOXML 静态安检 | 0 错误（Word 零打开报错） | 100% 通过（Flowing & Exact 双模式） | PASS |
| 中文文本还原度（1 - CER） | ≥ 96%（原生）/ ≥ 90%（扫描 OCR） | 98.5% – 100.0%（原生）/ 95.9%（OCR） | PASS |
| 双栏阅读序一致性（LIS） | ≥ 0.95 | 1.000（零跨栏串行） | PASS |
| 水印剥离与裁剪区防泄露 | 残留 = 0 | 4 类水印残留 0 / 裁剪区外泄露 0 | PASS |
| 原生页中位转换耗时 | ≤ 0.50 s/页 | **0.068 s/页** | PASS |
| 120 页长文档总耗时（T12） | ≤ 60.0 s | **3.75 s** | PASS |
| 120 页 Worker 峰值内存（RSS） | ≤ 600 MB（后 60 页净增 < 100 MB） | **135.48 MB**（后 60 页净增 15.34 MB） | PASS |
| 中途取消响应与临时文件清理 | ≤ 2.0 s，零残留/零僵尸进程 | **0.003 s**，残留 0，僵尸 PID 0 | PASS |
| 绿色便携压缩包体积 | ≤ 120 MiB | **109.52 MiB**（含 Qt + PyMuPDF + PDFium + WinRT） | PASS |

---

## 隐私与开源协议

- **100% 本地离线**：零网络请求，零遥测上报。
- **凭据最小化**：加密 PDF 打开密码仅在当次运行驻留内存，窗口关闭即清除，绝不写入 `config.json`、`history.db` 或任何日志。
- **主要开源组件**：PySide6-Essentials、PyMuPDF、pypdfium2、pdf2docx、pdfplumber、python-docx、lxml、Pillow、OpenCV-Headless、PyWinRT。
