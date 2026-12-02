<div align="center">

# DM 内容工作台 (`DM-Content-Workbench`)

**把分散的帖子、读者评论、音视频与文档变成带原话出处的选题和定稿 —— 集多平台采集、证据选题、版本审稿发布与全账号日报看板于一体**

<p>
  <a href="README.md"><img alt="简体中文" src="https://img.shields.io/badge/语言-简体中文-c8521b?style=flat-square"></a>
  <a href="README_EN.md"><img alt="English" src="https://img.shields.io/badge/文档-English-2b2927?style=flat-square"></a>
  <a href="https://github.com/dylanma8232-art/DM-Content-Workbench/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/dylanma8232-art/DM-Content-Workbench?display_name=tag&style=flat-square"></a>
  <img alt="Python 3.12" src="https://img.shields.io/badge/Python-3.12-3776ab?style=flat-square">
  <img alt="纯本地 SQLite" src="https://img.shields.io/badge/数据存储-纯本地_SQLite-2e7d32?style=flat-square">
  <img alt="核心能力" src="https://img.shields.io/badge/核心能力-原话选题_%26_审稿发稿_%26_账号日报-ea580c?style=flat-square">
  <a href="LICENSE"><img alt="License: CC BY-NC-SA 4.0" src="https://img.shields.io/badge/License-CC_BY--NC--SA_4.0-b45309?style=flat-square"></a>
</p>

[核心亮点一览](#核心亮点一览) · [功能模块与工作流](#功能模块与工作流) · [3 步快速跑起来](#3-步快速跑起来) · [可选进阶配置](#可选进阶配置) · [使用许可](#使用许可) · [更新日志](CHANGELOG.md)

</div>

---

## 核心亮点一览

平时做内容创作、自媒体矩阵运营或深度调研时，最消耗精力的往往不是动笔写字，而是三件天天重复的琐事：
- **素材散落各处，写稿时找不到原话出处**：收藏的帖子、评论区痛点、采访录音和 PDF 报告存在不同地方，需要引用核对时翻半天找不到原文；
- **改稿好几版分不清哪版定稿，发稿还要挨个平台复制粘贴**：来回修改容易拿错旧版，审完还得逐个打开平台后台填标题和正文；
- **统计账号日报每天要切七八个后台**：手里管着小红书、B 站、抖音、公众号等多个账号，看涨粉和播放得挨个登录，漏记了也很难发现。

**`DM 内容工作台`** 把整套内容生产与账号数据管理收进**你电脑本地的一个网页工作台**里（默认 SQLite 本地存储，无需注册云账号）：

### 1. 全平台账号日报一屏看齐，漏填自动提醒

在一个看板里汇总小红书、B 站、抖音、公众号、视频号、X 等各平台账号的**粉丝数（自动计算较前日涨跌）、阅读/播放量、互动数、发布数与近 7 天趋势**。当天漏记日报的账号会自动列出提醒，点一下即可定位补填；配合随包浏览器扩展，还可从已登录的抖音创作者后台读取数据回填。

<p align="center">
  <img src="assets/overview.png" alt="账号运营总览 — 多平台粉丝、阅读播放、互动数据、漏填提醒与近七天趋势一屏看齐" width="100%">
  <br><sub><b>账号运营总览</b>：多平台粉丝、播放、互动与近 7 天走势同屏汇总，漏填账号自动提醒、一键补填</sub>
</p>

### 2. 从真实作品与读者评论里挑选题（带原话出处）+ 按版本审稿一键带去发布

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/evidence.png" alt="选题库与原话出处核对" width="100%">
      <br>
      <b>真实读者提问选题，每条结论都能跳回原文核对</b>：采集同赛道作品与评论区提问，或上传文档/音视频自动转写文字，提炼每日精选选题池。每条选题直接附带原始摘录、时间点与来源链接，点开即可核实原话出处。
    </td>
    <td width="50%" valign="top">
      <img src="assets/draft-review.png" alt="按版本改稿审稿与一键带稿去平台发布" width="100%">
      <br>
      <b>按版本留档审稿，定稿一键入库或带去平台填表</b>：每次改稿自动保存新版本并支持多平台衍生与发稿前预检；审核通过的定稿可一键同步至 Notion / 飞书多维表格，或联动浏览器扩展自动填入小红书、B 站等后台草稿框（最终发布由人工确认）。
    </td>
  </tr>
</table>

---

## 功能模块与工作流

通过导航栏（或快捷键 `⌘K` / `Ctrl+K` 全局快搜，支持浅色 / 深色外观一键切换）在核心模块间流转：

| 模块 | 主要用途 |
|---|---|
| **`账号总览`** | 同屏查看全部平台账号的粉丝涨跌、阅读/播放、互动数与近 7 天走势，管理应报账号并一键补填缺报数据 |
| **`内容工作流`** | 按「采集 → 清洗 → 分析 → 选题 → 成稿」五阶段查看推进进度，快速打开每日精选选题与批次快照 |
| **`采集管理`** | 用浏览器扩展采集小红书 / B 站 / 抖音 / X / Instagram / TikTok 作品与评论，支持单条链接快速入库、同赛道竞品账号对比及导入 Notion / 飞书资料库 |
| **`素材库`** | 集中管理采集记录与本地上传的文档、PDF、图片、音视频，自动提取图片文字（OCR）与语音转写内容，勾选即可合批生成选题 |
| **`选题库`** | 优先查看每日精选候选与完整候选池，核对读者痛点、推荐理由与原话出处后一键锁题进入写作 |
| **`成稿库`** | 在线写稿、按版本号对比审稿、同一选题衍生多平台稿件，支持导出 Markdown 或一键归档至 Notion / 飞书 |
| **`发布台`** | 选择已审核通过的定稿与目标账号，执行发稿前检查并联动浏览器扩展打开平台后台自动填入标题与正文 |
| **`配置`** | 在网页端可视化设置选题偏好规则、AI 模型与阶段助手分工、本地多媒体引擎、Notion / 飞书授权及数据存储目录 |

```mermaid
flowchart LR
    A["1. 采集与导入<br/>扩展抓作品评论 · 传文档音视频 · 读 Notion/飞书"] --> B["2. 素材库解析<br/>清洗去重 · 提取图片文字与语音内容"]
    B --> C["3. 证据选题<br/>竞品对比 · 每日精选 · 逐条核对原话出处"]
    C --> D["4. 版本审稿<br/>多版本留档 · 多平台衍生 · 审核定稿"]
    D --> E["5. 发布与复盘<br/>扩展自动填草稿框 · 归档资料库 · 统计账号日报"]
```

---

## 3 步快速跑起来

运行环境需安装 **Python 3.12**（全程在本地运行，无需注册任何云账号）：

### 第 1 步：克隆仓库

```bash
git clone https://github.com/dylanma8232-art/DM-Content-Workbench.git
cd DM-Content-Workbench
```

### 第 2 步：启动工作台（默认地址 `http://127.0.0.1:8765`）

- **macOS 双击一键启动（推荐）**：直接双击仓库根目录下的 [`启动工作台.command`](启动工作台.command)，自动检查环境并打开浏览器。
- **macOS / Linux 命令行启动**：
  ```bash
  python3.12 -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
  .venv/bin/python tools/start_local_workbench.py
  ```
- **Windows PowerShell 启动**：
  ```powershell
  py -3.12 -m venv .venv
  .\.venv\Scripts\python.exe -m pip install -r requirements.txt
  .\.venv\Scripts\python.exe tools/start_local_workbench.py
  ```

### 第 3 步：打开浏览器开始使用

浏览器访问 `http://127.0.0.1:8765`，首次进入填写项目名称、选择 **「先使用本机」** 即可开箱使用。

---

## 可选进阶配置

基础素材整理、手工选题、版本审稿与账号日报统计**开箱即用，无需配置任何密钥**。如需接入大模型、安装浏览器扩展或连接线上资料库，直接在页面 **「配置」** 中可视化开启即可：

### 1. 接入大模型与本机多模态解析

打开 **「配置 → AI 与内容处理 / 流程助手」**：
- **兼容主流与本地大模型**：支持接入 DeepSeek、通义千问、OpenAI、Kimi、硅基流动，或本机离线运行的 Ollama（`http://127.0.0.1:11434/v1`），内置 **「测试连接」** 即时校验连通性；支持为清洗、分析、选题、写稿分别指定不同模型或外部助手（详见 [阶段助手接入说明](documents/阶段助手接入.md)）。
- **本机图片识字与语音转写**：上传截图、扫描 PDF 或录音视频时，可一键启用本地 OCR 与语音转文字，无需调用付费外部语音接口。

### 2. 安装配套浏览器扩展（采集帖子评论 + 自动填发布页草稿 + 读抖音日报）

1. 打开 Chrome 或 Edge 浏览器，访问 `chrome://extensions` 并开启右上角 **「开发者模式」**；
2. 点击 **「加载已解压的扩展程序」**，选择本仓库下的 [`tools/publish-extension`](tools/publish-extension) 目录；
3. 采集和填稿均由你手动触发，最终发布按钮留给你本人确认；绑定抖音账号后支持读取创作者中心昨日数据回填日报。

### 3. 双向同步 Notion 与飞书多维表格

在 **「配置」** 或 **「采集管理」** 中绑定 Notion（支持 OAuth 授权及在指定页面下一键自动建库建表）或飞书多维表格，即可把线上素材一键拉入本地素材库，并在定稿审核通过后一键归档回写。

<details>
<summary><b>4. Docker 部署、数据备份与参考文档（点击展开）</b></summary>

- **修改数据目录**：默认所有数据保存在项目下的 `.dm-data` 目录，可在「配置 → 数据存储」中可视化迁移至任意本地文件夹。
- **整库备份与恢复**：
  ```bash
  python backup.py export workbench-backup.sqlite3
  python backup.py restore workbench-backup.sqlite3 --directory restored-workspace
  ```
- **Docker 一键启动**：在仓库根目录执行 `docker compose up --build -d --wait`，随后访问 `http://127.0.0.1:8765`。
- **运行自动化测试**：
  ```bash
  .venv/bin/python -m unittest discover -s tests -p "test_*.py"
  node --test tools/publish-extension/*.test.mjs
  ```
- **更多项目文档**：[选题工作台完整需求单](documents/选题工作台完整需求单.md) · [阶段助手接入说明](documents/阶段助手接入.md) · [更新日志](CHANGELOG.md)

</details>

---

## 使用许可

本项目采用 **[CC BY-NC-SA 4.0](LICENSE)**（知识共享 署名-非商业性使用-相同方式共享 4.0 国际）协议开源，仅供个人学习与非商业交流使用，**严禁任何形式的商业使用、付费社群分发或打包售卖**；修改与再分发需保留原作者署名并沿用相同协议。详见 [LICENSE](LICENSE) 与 [第三方声明](NOTICE)。

> 平台标志采用 Simple Icons 13.21.0 的图形（CC0），品牌商标归各自权利人所有。

---

## 关于作者

作者：**[dylanma8232-art](https://github.com/dylanma8232-art)** · **[返回个人主页查看更多开源项目 →](https://github.com/dylanma8232-art)**
