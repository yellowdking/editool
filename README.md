# EdiTool

> **本地离线 PDF 转 Word 工作台 (`v1.1.0`)** — 面向 Windows 的单文件免安装、高保真、100% 离线 PDF 转 `.docx` 桌面应用与命令行工具

EdiTool 专为中文公文、双栏学术论文、复杂跨页财务报表与倾斜扫描件打造，提供完全离线、子进程隔离容错、单文件双击即用的 PDF 转 Word (`.docx`) 体验。所有文档解析、复杂表格重建与离线 OCR 均在本机完成，**绝不上传文档，绝不落盘打开密码或正文内容**。

---

## 核心特性

- **单文件免安装直用 & 随身便携双模式（V1.1 全新升级）**
  - **单文件 `.exe`（~75 MB）**：无需解压、无需安装 Python 或管理员权限，双击即用；支持将 PDF 文件或文件夹直接拖拽至图标入队，单实例运行时自动唤醒置顶追加任务。
  - **随身 U 盘便携模式（`portable.flag`）**：在「设置」页一键切换或在 EXE 同级创建 `portable.flag`，配置与历史自动存入同级 `EdiTool_Data\`，随拷随走零残留。
- **双模式高保真转换引擎**
  - **可编辑流式文档（Flowing，默认推荐）**：精准还原中文公文红头居中、全角首行缩进、两端对齐（Justify）、多级悬挂编号列表、方正/华文公文字体映射（`w:eastAsia`）、分离字形上下标、荧光高亮、删除线、超链接、目录内链书签与双栏阅读序（LIS = 1.0）。
  - **精准保留版面（Exact）**：生成符合 Word 2016/2021 与 WPS 规范的 `<mc:AlternateContent>`（DrawingML + 轻 VML 回退），精准还原原始视觉坐标与防粘连折行。
- **复杂表格保真与跨页续表合并**
  - 融合有框线（Lattice）与列投影（Stream）策略，准确区分**经典学术三线表**、**现代纯横线报表**与**无框线斑马纹底色表**，恢复合并单元格（`gridSpan` / `vMerge`）、多行复合表头重复（`w:tblHeader`）与单元格红/绿字色。
- **智能图片压缩与 Windows 原生 WinRT 离线 OCR**
  - 240 DPI 内容感知缩放编码（图表保真 PNG / 实拍与扫描大图高质 JPEG，扫描兜底体积下降 70%+）；纯 `Pillow + NumPy` 向量化倾斜纠偏与网格检测配合系统内置 `Windows.Media.Ocr` 重建无假空格中文段落，零外置模型体积。
- **子进程隔离、≤ 2 秒安全取消与 Win32 Job Object 内核级零残留**
  - 全部转换在零 Qt 开销的独立 Worker 子进程中执行（`--onefile` 下秒级共享主进程解压目录），配合 Win32 Job Object 内核级进程托管，关窗或异常强杀均零僵尸进程、零 `%TEMP%\_MEI*` 残留。
- **双主题极简工作台与全键盘效率流**
  - 56px 极窄图标导航轨、主题化队列右键菜单、转换完成后自动打开 Word/目录、一键复制质量体检摘要、可视化选页与 `Ctrl+滚轮` 平滑缩放。

---

## 快速下载（单文件免安装版 / 随身便携版）

推荐 Windows 10/11 (64-bit) 用户前往 [GitHub Releases](https://github.com/yellowdking/editool/releases/latest) 直接下载：

1. **直接即开即用（推荐）**：下载 **`EdiTool-windows-x64.exe`**，直接双击即可运行（亦可将 PDF 文件/文件夹拖拽到 `.exe` 图标上直接打开）。
2. **随身 U 盘便携包（可选）**：下载 **`EdiTool-windows-x64.zip`**（内含 `EdiTool.exe` 与 `便携模式说明.txt`）。在软件「设置 -> 数据目录与关于」中开启便携模式，或在 `EdiTool.exe` 同级新建空文件 `portable.flag`，所有配置与历史即保存在同级 `EdiTool_Data\` 目录。
3. **完整性校验（可选）**：下载 **`SHA256SUMS.txt`** 并在 PowerShell 中核对：
   ```powershell
   Get-FileHash .\EdiTool-windows-x64.exe -Algorithm SHA256
   ```
   > 若首次启动遇到 Windows Defender SmartScreen 提示“Windows 已保护你的电脑”，因开源软件未购买商业代码签名证书，点击 **「更多信息」→「仍要运行」** 即可。

默认标准模式下，程序自身所在目录保持只读零写入，用户数据统一保存于 `%LOCALAPPDATA%\EdiTool\`（便携模式下保存于 `<EXE同级>\EdiTool_Data\`）：

```text
EdiTool 数据目录/
├── config.json
├── history.db
├── worker.log
└── crash.log
```

---

## 桌面效率快捷键

| 快捷键 | 功能说明 |
|---|---|
| `Ctrl + O` / `Ctrl + Shift + O` | 添加 PDF 文件 / 添加整个文件夹递归入队 |
| `Ctrl + Return` | 立即开始转换（在预览/体检页选完页也可直接触发） |
| `Esc` | 安全停止当前正在运行的转换队列 |
| `Delete` / `Backspace` | 从队列中移除当前选中项 |
| `Return` / `Enter` | 触发队列选中项默认动作（已完成打开 Word / 已加密弹解锁 / 就绪跳预览） |
| `Alt + Up` / `Alt + Down` | 上下微调队列任务转换顺序 |
| `Left` / `Right` / `PgUp` / `PgDn` | 预览画布上一页 / 下一页翻页 |
| `Ctrl + +` / `Ctrl + -` / `Ctrl + 0` / `Ctrl + 滚轮` | 预览画布放大 / 缩小 / 适应窗口 / 平滑滚轮缩放 |
| `Ctrl + F` | 在历史记录页面快速聚焦关键词搜索框 |

---

## 命令行使用（CLI）

无论是开发环境（`editool` / 兼容别名 `inkflow` / `python -m inkflow_pdf`）还是单文件版（`EdiTool.exe` / `EdiTool-windows-x64.exe`），均支持零 Qt 冷启动的终端直敲与管道批量转换：

```powershell
# 查看版本
.\EdiTool-windows-x64.exe --version

# 单个或批量转换
.\EdiTool-windows-x64.exe convert "报告.pdf" -o "D:\Output" --mode flowing --preset general
.\EdiTool-windows-x64.exe convert "D:\PDFs\*.pdf" -o "D:\Output" --preset table --json-report report.json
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

## 开发与构建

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

# 无头冒烟测试（验证工作台/历史/设置页面构建与零控件裁切）
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m inkflow_pdf --smoke-test

# 导出浅/深双主题 × 6 场景共 12 张 1200×760 视觉回归截图
.\.venv\Scripts\python.exe -m inkflow_pdf --capture-dir artifacts\captures
```

### 3. 本地一键构建单文件发行三件套

运行构建脚本自动生成 7 尺寸高清 `.ico` 图标与 PE `VSVersionInfo`、打包 `--onefile` 单文件 EXE、审计 CArchive 无膨胀依赖、验证 `--check-engine` 零 `%TEMP%\_MEI*` 残留并校验体积 `<= 100 MiB`：

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File packaging\build.ps1
```

产物输出在 `dist/`：
- `dist\EdiTool-windows-x64.exe`（单文件免安装直用程序，~75 MB，≤ 100 MiB）
- `dist\EdiTool-windows-x64.zip`（含 `EdiTool.exe` + `便携模式说明.txt`，≤ 100 MiB）
- `dist\SHA256SUMS.txt`（UTF-8 无 BOM 小写 SHA-256 校验清单）

### 4. 运行自动化测试

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest tests/unit -v
.\.venv\Scripts\python.exe -m pytest tests/benchmark -v
.\.venv\Scripts\python.exe -m pytest tests/e2e -v
```

---

## 隐私与开源组件

- **100% 本地离线**：零网络请求，零遥测上报。
- **凭据最小化**：加密 PDF 打开密码仅在当次运行驻留内存，移除任务或关闭窗口立即擦除，绝不写入 `config.json`、`history.db` 或任何日志。
- **主要运行时开源组件**：PySide6-Essentials、PyMuPDF、pypdfium2、pdfplumber、python-docx、lxml、Pillow、NumPy、PyWinRT。
