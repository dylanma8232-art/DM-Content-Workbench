<div align="center">

# DM Content Workbench (`DM-Content-Workbench`)

**Turn scattered posts, reader comments, audio/video, and docs into quote-backed topics and approved drafts — combining multi-platform collection, evidence-based topic discovery, versioned review, one-click studio form filling, and unified daily account analytics in one local workbench**

<p>
  <a href="README.md"><img alt="简体中文" src="https://img.shields.io/badge/语言-简体中文-2b2927?style=flat-square"></a>
  <a href="README_EN.md"><img alt="English" src="https://img.shields.io/badge/Language-English-c8521b?style=flat-square"></a>
  <a href="https://github.com/dylanma8232-art/DM-Content-Workbench/releases/latest"><img alt="Release" src="https://img.shields.io/github/v/release/dylanma8232-art/DM-Content-Workbench?display_name=tag&style=flat-square"></a>
  <img alt="Python 3.12" src="https://img.shields.io/badge/Python-3.12-3776ab?style=flat-square">
  <img alt="Local SQLite" src="https://img.shields.io/badge/Storage-Local_SQLite-2e7d32?style=flat-square">
  <a href="LICENSE"><img alt="License: CC BY-NC-SA 4.0" src="https://img.shields.io/badge/License-CC_BY--NC--SA_4.0-b45309?style=flat-square"></a>
</p>

[Why DM Content Workbench](#why-dm-content-workbench) · [Core Capabilities](#core-capabilities) · [Workspaces](#workspaces) · [3-Step Quickstart](#3-step-quickstart) · [License](#license) · [Changelog](CHANGELOG.md)

</div>

---

## Why DM Content Workbench

Running content channels or producing research-backed posts typically runs into three daily bottlenecks:

- **Scattered source materials with lost citations**: saved posts, comment threads, interview recordings, and PDFs live in separate places, making it painful to trace where an exact quote came from.
- **Messy draft revisions and repetitive copy-pasting**: multiple edits obscure which draft was actually approved, followed by tedious copy-pasting across creator studios.
- **Switching across a dozen tabs for daily metrics**: tracking followers, views, and engagement across Xiaohongshu, Bilibili, Douyin, WeChat, and X takes endless logins, and missed daily reports easily slip through.

**`DM Content Workbench`** consolidates the entire loop into a **local SQLite-backed web app on your computer** — no mandatory cloud accounts required.

---

## Core Capabilities

<p align="center">
  <img src="assets/overview.png" alt="Account Overview — multi-platform metrics, missing-report reminders, and 7-day trends" width="100%">
  <br><sub><b>Unified Daily Account Analytics</b>: track followers, day-over-day growth, views, engagement, posts, and 7-day trends across platforms with automatic reminders for missing daily entries</sub>
</p>

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/evidence.png" alt="Quote-backed topic discovery" width="100%">
      <br>
      <b>Quote-Backed Topic Discovery</b>: collect competitor posts and reader comments via the companion browser extension, or import local docs/audio/video with local OCR & speech transcription. Every shortlisted topic links directly back to verbatim quotes and timestamps.
    </td>
    <td width="50%" valign="top">
      <img src="assets/draft-review.png" alt="Versioned draft review and publishing" width="100%">
      <br>
      <b>Versioned Review & One-Click Publishing Prep</b>: manage draft revisions, derive platform-specific variants, archive approved drafts to Notion (with one-click database provisioning) or Feishu Base, and pre-fill creator studio forms via the browser extension.
    </td>
  </tr>
</table>

---

## Workspaces

| Workspace | Purpose |
|---|---|
| **`Account Overview`** | Track multi-platform follower growth, views, engagement, and 7-day trends; spot and fill missing daily reports in one click |
| **`Content Workflow`** | Monitor 5-stage batch progress (`Collect → Clean → Analyze → Select Topic → Draft`) and jump straight into the daily shortlist |
| **`Collection`** | Capture posts & comments from Xiaohongshu, Bilibili, Douyin, X, Instagram, and TikTok, import single URLs, compare peer accounts, or sync Notion / Feishu |
| **`Library`** | Store imported files, PDFs, images, and audio/video with local OCR & speech-to-text extraction; combine items into topic batches |
| **`Topics`** | Review the daily top picks and full candidate pool with attached verbatim evidence before locking a topic |
| **`Drafts`** | Write, version, review, and adapt drafts per platform; export Markdown or sync approved drafts back to Notion / Feishu |
| **`Publishing`** | Run pre-publish checks on approved drafts and auto-fill titles and body text in target creator studios via the browser extension |
| **`Settings`** | Configure topic preferences, OpenAI-compatible or local Ollama models, per-stage assistants, Notion / Feishu connections, and storage paths |

---

## 3-Step Quickstart

Requires **Python 3.12** (UI is in Simplified Chinese; runs locally on SQLite):

```bash
git clone https://github.com/dylanma8232-art/DM-Content-Workbench.git
cd DM-Content-Workbench

python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python tools/start_local_workbench.py
```

- **macOS 1-Click Launcher**: Double-click [`启动工作台.command`](启动工作台.command) in the repository root.
- **Windows PowerShell**: Run `py -3.12 -m venv .venv`, then use `.\.venv\Scripts\python.exe` for `pip install` and `tools/start_local_workbench.py`.
- **Docker**: Run `docker compose up --build -d --wait`, then open `http://127.0.0.1:8765`.

See the full Chinese guide in [README.md](README.md) and version history in [CHANGELOG.md](CHANGELOG.md).

---

## License

Licensed under **[CC BY-NC-SA 4.0](LICENSE)** (Creative Commons Attribution-NonCommercial-ShareAlike 4.0 International) for personal and non-commercial use. Commercial use, paid redistribution, or bundled resale is strictly prohibited; adaptations must preserve attribution and use the same license. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

---

## Author

Built by **[dylanma8232-art](https://github.com/dylanma8232-art)** · **[Visit profile for more open-source projects →](https://github.com/dylanma8232-art)**
