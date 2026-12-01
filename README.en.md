<div align="center">

# Answer Autopilot

**A Production-Grade, 24/7 Unattended AI English Tutoring Engine for WeCom Desktop**

*Treating the WeCom window like a single-core CPU — FreeRTOS-style cooperative scheduling × zero-intrusive background Win32 vision × red-ink separation & close-up grading × multi-model anti-hallucination verification × native Rust backend*

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Rust](https://img.shields.io/badge/Backend-Rust%202024-orange.svg)](rust/)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](helpdesk/autopilot/)
[![Platform](https://img.shields.io/badge/Platform-Windows-0078D6.svg)](#quick-start)
[![WeCom](https://img.shields.io/badge/Automation-Zero--Intrusive%20Win32-2ea44f.svg)](#1-zero-intrusive-background-win32-vision-engine)

<p align="center">
  <a href="README.md">简体中文</a> ·
  <b>English</b> ·
  <a href="README.es.md">Español</a> ·
  <a href="README.fr.md">Français</a> ·
  <a href="README.ru.md">Русский</a> ·
  <a href="README.ar.md">العربية</a>
</p>

</div>

---

> **This is not a weekend API-wrapper chatbot demo — it is a battle-tested, unattended production system forged in high-volume real-world tutoring groups.**
>
> It does not hook proprietary protocols, steal foreground focus, or touch your clipboard. It reads photos of heavily annotated worksheets, opens forwarded chat-record cards, parses student `.docx`/`.pdf` essays, aligns questions against original exam papers, runs blind semantic reviews and 3-vote verdicts before replying — and ships with **LAN mobile remote takeover**, **self-healing service watchdogs**, **privacy-redacted incident emails**, and **off-duty Git archiving of student pain points**.
>
> If you care about **zero-intrusive Windows desktop automation**, **multimodal CV for messy exam photos**, **production LLM anti-hallucination & cost engineering**, or **shadow-verified Python → Rust migrations**, drop a **⭐ Star** to bookmark this repo!

---

## Architecture at a Glance

```mermaid
flowchart LR
    subgraph W["① Zero-Intrusive Window Layer (Win32 PrintWindow + PostMessage)"]
        A["4s Background Scan<br/>Unread Badge Interrupts"] --> B["FreeRTOS-Style Scheduler<br/>Multi-Group I/O & Aging"]
        B --> C["Dynamic Layout & Read Cursor<br/>Quotes / Recalls / Forwarded Cards / Docs"]
    end

    subgraph V["② Vision & Evidence Layer (OpenCV + U2-Flash + Paper Bank)"]
        C --> D["HD Cache Image Matching<br/>Auto-Rotate & Two-Column Split"]
        D --> E["Hysteresis Ink Separation<br/>Inpaint Cleanup + Mark Close-Ups"]
        E --> F["Tiered Exam Retrieval<br/>FTS5 Bank → Search → De-Handwriting"]
    end

    subgraph M["③ Multi-Model Planning & Verification (Ollama + DeepSeek)"]
        F --> G["Local Ollama 9-Class Intent<br/>Strict JSON Schema"]
        G --> H["DeepSeek Question Routing<br/>ANSWER Course Skills"]
        H --> I["Anti-Hallucination Loop<br/>Options / Genre / Blind Review / 3-Vote Verdict"]
    end

    subgraph O["④ Humanized Delivery & Ops Layer"]
        I --> J["Round-Robin Segmented Delivery<br/>Humanize + Mid-Send Interrupt & Re-Answer"]
        J --> K["Zero-Dep Web Workbench<br/>Mobile Takeover / Mail Alerts / Git Archive"]
    end
```

---

## 8 Highlights That Make It Worth a Star

### 1. Zero-Intrusive Background Win32 Vision Engine
- **Zero disruption to your desktop**: Powered by Win32 `PrintWindow` background capture and `PostMessage` input/clicks/scrolling. **Never steals foreground focus, never hijacks mouse/keyboard, never touches the clipboard**, and uses no DLL injection or protocol hooks.
- **No hardcoded coordinates**: Dynamically detects headers, sidebars, chat regions, background colors, and input boxes on every frame — adapting seamlessly to arbitrary window sizes and mixed multi-monitor DPI scaling.
- **Hard safety invariants**: Always verifies the active group title before sending (never sends to the wrong group), and reads back chat history after any interruption (never duplicates or drops trailing segments).

### 2. FreeRTOS-Style Cooperative Window Scheduler
A desktop WeCom window behaves like a **single-core CPU** (only one chat can be operated at a time), while LLM inference runs concurrently in worker pools:
- **Priority task scheduling**: Each group gets independent `read` (periodic) and `send` (event-driven) tasks, plus a global `context` task that scrolls up to recover missing prompts.
- **Unread badges as hardware interrupts**: Background frame scans every 4 seconds detect red unread badges and muted `[N messages]` previews, immediately waking high-priority reads.
- **Anti-starvation aging & fault isolation**: Waiting tasks are promoted after aging thresholds; read or delivery failures back off locally per group/ticket without stalling the rest of the system.
- **Battle-hardened chat stream engine**: Scrolls to latest with lazy-load waits, guards against stale date mismatches, tolerates OCR jitter, handles recalled messages, resolves quoted replies, **double-clicks and parses forwarded chat-record windows**, and **extracts text from student `.docx` / `.pdf` / `.txt` attachments**.

### 3. Reading Worksheets Like Human Eyes: Ink Separation & Mark Close-Ups
Feeding a raw photo of a graded worksheet straight into a VLM causes it to confuse crossed-out student handwriting with teacher corrections — or "auto-correct" the student's mistakes. Answer Autopilot solves this with classic CV + targeted VLM calls:
- **Hysteresis color separation & inpainting**: Extracts red/green/purple/blue grading ink while filtering bleed-through and edge clutter (pens, desks, book covers). Uses `cv2.inpaint` to reconstruct a clean **student sheet**, and generates a faded **red-ink sheet** with numbered blue bounding boxes (`R1, R2...`) for parallel half-page inspection.
- **Per-mark close-ups & skewed cloze-table alignment**: Crops individual marks for dedicated check/cross/text verification, and aligns skewed cloze option tables row-by-row using printed item numbers and column anchors.
- **Real-world benchmark gains**:

| Benchmark | Naive Baseline | Answer Autopilot | Improvement |
|---|---|---|---|
| **Worksheet grading** (37 blanks, human-labeled) | Raw image to VLM: 21/37 correct, 5 false errors | Ink separation + IDs + close-ups: **32/37 correct, 0–1 false error** | **56% → 86%+** accuracy |
| **Grammar cloze under handwriting** (72 blanks) | Photo OCR only: 76% (de-handwritten only: 64%) | Photo OCR + de-handwriting + U2 blank-context table + page continuity | **76% → 97%** (70/72) |
| **Prompt cache efficiency** (re-planning) | New messages first (system prompt hit only) | Stable material catalog first, new prompt last; 3-vote cache warm-up | **89%** cache hit rate |

- **Never blame the student when human eyes can read it**: If the answering model flags an unreadable blank, the system first invokes the vision model on a close-up crop. It only asks the student to re-shoot when the printed text is physically unreadable (covered, smudged, blurred, or cropped out).

### 4. Multi-Model Pipeline & Course Skill Engine
- **Local gatekeeper (Ollama, e.g. `qwen3.5:9b`)**: Constrained via strict JSON Schema enums to classify 9 intents in ~1.5s (new question, follow-up, supplement, dispute, pure thanks, manual teacher acknowledgment, etc.). Pure "thank you" messages never trigger a false "Received" reply; manual teacher replies gracefully yield control.
- **DeepSeek routing & multi-turn teaching**: Routes reading comprehension, 7-choose-5, cloze, grammar filling, continuation writing, practical writing, listening, and study-method queries into dedicated course skills (such as [rockpunkgod/ANSWER](https://github.com/rockpunkgod/ANSWER)), maintaining 24-hour continuous multi-turn context per student.
- **Batch follow-ups & missed-essay recovery**: Handles "explain all remaining blanks" across multi-page photo catalogs, and automatically catches unmentioned handwritten essays attached alongside objective-question photos.

### 5. Tiered Exam Retrieval, Local Paper Bank & Anti-Hallucination Loop
- **4-tier evidence pipeline**: Local SQLite FTS5 paper bank (with answer reliability tiers) → original-image exam search (with silent-degradation canary probes) → Youdao de-handwriting / local VLM print transcription → layered text assembly.
- **Closed-loop verification**:
  - **Option verification**: Ensures every letter + option text in the summary exists under the exact same letter on the photo; mismatches trigger close-up re-reading and re-answering.
  - **Genre verification**: Extracts the required practical-writing genre (email, article, speech, notice, etc.) from the prompt to prevent genre hallucination.
  - **Independent blind semantic review**: A local model blind-solves reading/cloze/7-choose-5 items; disagreements trigger shuffled-option re-checks before escalating.
  - **3-vote majority verdict**: When explanations conflict with teacher red-ink corrections or verified exam keys, a high-reasoning model (e.g. `deepseek-v4-pro`) runs 3-vote majority adjudication (with first-vote prompt-cache warm-up) so correct answers are never flipped wrong.

### 6. Humanized Delivery & Seamless Mid-Send Recovery
- **Natural pacing**: Waits for the student to finish sending before acknowledging "Received", then delivers explanations paragraph-by-paragraph after a configurable delay, keeping model essays intact with internal line breaks and stripping internal `【Summary】` blocks.
- **De-robotized tone (`humanize`)**: Rewrites robotic phrasing mentioning "OCR", "program", or "de-handwriting" into natural teacher language.
- **Mid-send supplement interruption**: If a student sends missing materials while an "incomplete" explanation is still being delivered, the scheduler pauses between segments, merges the new material, and re-answers seamlessly from where it left off without repeating already-sent paragraphs.

### 7. Native Rust Backend, Zero-Dep Workbench & Mobile Takeover
- **Python prototype × Native Rust (Edition 2024) backend**: Includes both the full Python implementation and a shadow-verified **260+ file native Rust backend** (`rust/`, built with `answer-vision`, `rusqlite`, `windows-sys`, `tiny_http`) for lower memory footprint and rock-solid uptime.
- **Zero-dependency Web Workbench**: Pure HTML/CSS/JS with a live **9-step processing pipeline diagram**, **RTOS-style scheduler task table**, 24-hour DeepSeek/U2/Youdao token & balance dashboard (paired with a Chrome/Edge quota-sync extension), and per-ticket inspection & manual override controls.
- **LAN Mobile Remote Takeover (PWA)**: Pair your phone on the same Wi-Fi via a 6-digit one-time code (HttpOnly hashed session cookies + sensitive-API isolation) to inspect the workbench, stream live background frames of WeCom, and hit **Takeover** to pause automation and click/type/scroll remotely — automatically handing control back on idle, lock screen, or timeout.

### 8. Production Unattended Ops Infrastructure
- **Two-tier self-healing watchdogs**: Supervisor restarts the worker on exit or 10-minute heartbeat loss; external service keeper checks Ollama and local search every 30s and resurrects crashed or hung processes.
- **Privacy-redacted incident ticket emails**: Captures WARN/ERROR events, redacts student names, quotes, and long numbers, attaches diagnosis steps, stack traces, and direct workbench links, and sends via any SMTP-compatible mailbox.
- **Off-duty Git knowledge archiving**: Automatically deduplicates answered questions by OCR fingerprint, summarizes recurring student pain points into daily Markdown indexes + `pain-points.csv`, and pushes to your private Git repo.

---

## Repository Structure

```text
AnswerAutopilot/
├── rust/                      # Native Rust (Edition 2024) backend & vision crate (260+ .rs files)
│   ├── src/                   # Scheduler kernel, read cursor, LLM pipeline, API router, keeper & remote
│   ├── vision/                # Native vision & OCR (ink separation, cloze tables, margin marks)
│   ├── examples/              # Historical replay & boundary contract harnesses
│   └── tests/                 # Shadow parity & regression verification scripts
├── helpdesk/autopilot/        # Full Python implementation & Web Workbench
│   ├── ui/                    # Zero-dep Web Workbench + mobile pairing PWA
│   ├── scheduler.py           # FreeRTOS-style cooperative window scheduler
│   ├── vision.py / wecom.py   # Zero-intrusive Win32 capture, input & dynamic layout parser
│   ├── grading.py             # Hysteresis ink separation, inpainting & U2-Flash close-up grading
│   ├── brain.py / pipeline.py # Multi-model intent, planning, Skill routing & verification pipeline
│   ├── paper_bank.py          # SQLite FTS5 local exam bank & reliability ranking
│   ├── remote.py              # LAN mobile remote takeover server
│   ├── keeper.py / notify.py  # Self-healing service watchdog & redacted incident mail alerts
│   └── archive.py             # Off-duty deduplicated archiving & pain-point aggregation
├── tools/
│   ├── u2-quota-sync/         # Chrome / Edge browser quota-sync extension
│   └── build_autopilot.py     # Windows standalone packaging & installer script
├── docs/                      # Architecture specs, read-cursor evolution & real-ticket replay audits
├── tests/                     # 50+ automated test suites
├── AGENTS.md                  # Full maintenance handbook & troubleshooting guide for humans & AI agents
└── LICENSE                    # MIT License
```

---

## Quick Start

### Prerequisites
- **OS**: Windows 10 / 11 with WeCom desktop signed in
- **Runtime**: Python 3.11+ (for source run / packaging); Rust 1.85+ (Edition 2024) to compile the native Rust backend
- **Credentials**: DeepSeek API key (required). U2-Flash, Youdao de-handwriting, local Ollama (recommended: `qwen3.5:9b`), and local exam search are all optional and configurable in the Web Workbench.

### 1. Run from Source (Python)

```powershell
git clone https://github.com/rockpunkgod/answer-agent.git
cd answer-agent

# Install dependencies
pip install -r requirements.txt

# Launch background service & open the Web Workbench (http://127.0.0.1:8770/)
python -m helpdesk.autopilot
```

Useful CLI commands:

```powershell
python -m helpdesk.autopilot status     # Check service & group status
python -m helpdesk.autopilot peek       # Read-only inspection of current WeCom frame
python -m helpdesk.autopilot pause      # Pause automated answering & delivery
python -m helpdesk.autopilot resume     # Resume operation
python tools/build_autopilot.py         # Build & install standalone Windows executable
```

### 2. Build the Native Rust Backend

```powershell
cd rust
cargo build --release --features native-ocr
```

### 3. Configure Everything in the Workbench (Hot-Reload, No Restart)

Open `http://127.0.0.1:8770/`:
1. **Settings**: Add your DeepSeek API key (with one-click connection test), duty hours, settle/delay timings, course skill path, optional Ollama/U2/Youdao keys, mail alerts, and LAN mobile access.
2. **Groups**: Add target WeCom group names (including emojis). Enable **Test Mode** first to verify end-to-end behavior in a dedicated test group.
3. **Overview & Questions**: Monitor the live pipeline graph, scheduler task table, original photos, verification logs, and per-segment delivery status.

---

## Optional Add-Ons

<details>
<summary><b>1. Browser Quota-Sync Extension (Live U2-Flash & Youdao Balances)</b></summary>

Located in [`tools/u2-quota-sync`](tools/u2-quota-sync). Load it as an unpacked extension in Chrome or Edge while logged into the provider consoles to sync remaining credits/balances to the workbench every minute.

</details>

<details>
<summary><b>2. Local Exam Image Search Service (Objective Question Alignment)</b></summary>

Supports integrating with the standalone [zyb-search-api](https://github.com/frs0n/zyb-search-api) local service:

```powershell
python -m zyb_search_api --host 127.0.0.1 --port 8080
```

Deduplicates by image content hash; reference answers and explanations are never leaked to the answering model and are used strictly for prompt alignment and final verdict verification.

</details>

<details>
<summary><b>3. Maintenance Handbook & Real-World Replay Audits</b></summary>

- Read [`AGENTS.md`](AGENTS.md) before contributing or customizing — it documents the complete architecture, state machines, Windows pitfalls, and troubleshooting playbooks.
- See [`docs/`](docs/) for production replay audits, read-cursor revisions, and multi-essay design docs.

</details>

---

## Acknowledgements

- Course methodology & tutoring skills powered by [rockpunkgod/ANSWER](https://github.com/rockpunkgod/ANSWER)
- Optional local image search integration via [zyb-search-api](https://github.com/frs0n/zyb-search-api)

---

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 **rockpunkgod**.

---

<div align="center">

**Found this unattended architecture, ink-separation CV pipeline, or Rust/Python engineering inspiring?**

**Leave a ⭐ Star to support the project — Issues and PRs are always welcome!**

</div>
