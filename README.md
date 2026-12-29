# Mailbox

Mailbox is a hands-free AI voice cockpit for email triage, with locale-locked English and Hindi briefings that replace inbox fatigue and robotic summaries. Single-voice playback pauses at each email for an interactive command checkpoint.

[![Live Demo | Open App](https://img.shields.io/badge/Live%20Demo-Open%20App-2ea44f?style=flat)](https://mailbox-rho.vercel.app) ![Frontend | React + Next.js](https://img.shields.io/badge/Frontend-React%20%2B%20Next.js-3776ab?style=flat) ![Backend | FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688?style=flat) ![TTS/STT | Sarvam AI](https://img.shields.io/badge/TTS%2FSTT-Sarvam%20AI-6f42c1?style=flat) ![Deploy | Vercel + Render](https://img.shields.io/badge/Deploy-Vercel%20%2B%20Render-black?style=flat)<br>
![Hackathon | Sarvam Year-End Hackathon](https://img.shields.io/badge/Hackathon-Sarvam%20Year--End%20Hackathon-orange?style=flat) ![Track | Open Initiative / Resolution / Beta Testers](https://img.shields.io/badge/Track-Open%20Initiative%20%2F%20Resolution%20%2F%20Beta%20Testers-blue?style=flat)

**Live demo:** [mailbox-rho.vercel.app](https://mailbox-rho.vercel.app) · **API:** [mailbox-p352.onrender.com](https://mailbox-p352.onrender.com) · **Repository:** `<repo-url>` · **Demo video:** `<video-url>`

## The problem—and how Mailbox fixes it

Manual inbox triage is tiring, and robotic summaries flatten what matters. Mailbox gives you hands-free, signal-aware email summaries tagged `URGENT`, `CHECK_MANUALLY`, `FYI`, or `NOISE`, then pauses at each message: `PLAYING_SUMMARY` → `AWAITING_COMMAND` → `READING_FULL` / `NEXT` / `DRAFT` / `STOP`.

## Sarvam AI Products Used

- **Bulbul TTS:** One canonical speaker per locale (`en-IN`, `hi-IN`) and a shared audio player for all assistant playback.
- **Speech-to-Text:** Transcribes voice input through `/voice/dictate`.
- **Voice Agent:** `/voice/command` uses strict JSON validation, deterministic recovery for clear commands, and localized fallbacks.

## Key Features & Guardrails

- Single-voice playback; selectable `Executive`, `Warm`, `Hinglish`, and `Bidu` narration vibes.
- Accurate currency and number handling, including `₹18,500`; `Skip Noise`; and `yellow-black` / `white` themes.
- `AbortController` timeouts, monotonic turn IDs, two-step send confirmation, and 10-second Undo Send.

## How to Run Locally

Copy the empty-value templates; keep real credentials in local, ignored env files only.

```powershell
Copy-Item backend\.env.example backend\.env
Copy-Item frontend\.env.local.example frontend\.env.local
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --reload
```

In a second terminal:

```powershell
Set-Location frontend
npm ci
npm run dev
```

## Testing & Guest Access

Opening the [live app](https://mailbox-rho.vercel.app) automatically starts an isolated Guest Session—no login required.

## Repo Hygiene

`.env` files are gitignored, and the tracked env files are templates with empty secret values. No live API keys, tokens, or passwords are committed; real credentials belong in ignored local env files or deployment secrets.