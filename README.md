# Mailbox — AI Voice Cockpit for Email

Mailbox turns an inbox into a signal-aware, voice-first cockpit for email triage. It provides locale-locked English (`en-IN`) and Hindi (`hi-IN`) briefings, selectable narration vibes, and interactive per-email checkpoints so you choose whether to hear the full message, move on, repeat, draft a reply, or stop. Mailbox also offers `URGENT`, `CHECK_MANUALLY`, `FYI`, and `NOISE` triage, a Skip Noise control, yellow-black and white themes, and guarded reply drafting.

**Live guest app:** [https://mailbox-rho.vercel.app](https://mailbox-rho.vercel.app) · **Backend API:** [https://mailbox-p352.onrender.com](https://mailbox-p352.onrender.com) · **API docs:** [https://mailbox-p352.onrender.com/docs](https://mailbox-p352.onrender.com/docs)

> **Hackathon track (confirm one before submission):** [ ] Open Initiative &nbsp; [ ] Resolution &nbsp; [ ] Beta Testers

## Hackathon Submission Links

- **GitHub repository:** `[ADD_GITHUB_REPOSITORY_URL]`
- **Demo video (~2 minutes):** `[ADD_DEMO_VIDEO_URL]`

Replace both placeholders and select the confirmed track before submitting.

## What Mailbox Does

- **Guest-first testing:** Visit the live app with no login or Google OAuth required. Each browser gets an isolated guest session and a small sample inbox; the app also provides a private forwarding address for real inbound email.
- **Interactive briefings:** Mailbox summarizes one email at a time and pauses at a command checkpoint instead of automatically advancing. Use voice/dictation or the on-screen controls to read the full email, go to the next email, repeat, draft a reply, or stop.
- **Locale and vibe controls:** Keep a briefing in English or Hindi and choose a narration vibe (`executive`, `warm`, `hinglish`, or `bidu`).
- **Signal-aware triage:** Surface urgent and uncertain messages, keep routine updates visible, and skip promotional noise when desired.
- **Two themes:** Switch between the yellow-black and white visual themes.
- **Reply guardrails:** The assistant confirms the reply before saving it as an unsent draft; Undo is available for 10 seconds.

## Architecture and Sarvam AI Stack

```text
Email → session-scoped inbox → sanitize and classify → summarize/translate
     → locale-locked briefing → per-email command checkpoint → guarded reply draft
```

- **Sarvam Bulbul TTS (`bulbul:v4-flash`):** Synthesizes briefings, full-email reads, prompts, and spoken replies. English and Hindi use the configured canonical speaker; the frontend routes assistant playback through a single shared audio player to prevent overlapping or fallback voices.
- **Sarvam Saaras STT (`saaras:v4`):** Transcribes uploaded voice-command/reply audio.
- **Sarvam Voice Agent / command orchestration (`sarvam-105b`):** Interprets transcript and session-scoped email context into validated actions such as next, read full, repeat, draft, confirm, and stop. Exact low-risk commands also have deterministic recovery handling.
- **Other Sarvam models:** Prism classifies email signals; `sarvam-105b` also summarizes and drafts replies; Mayura translates localized content.
- **Frontend:** React with the Next.js App Router, deployed on Vercel. This repository uses Next.js, not Vite.
- **Backend:** FastAPI on Render at [https://mailbox-p352.onrender.com](https://mailbox-p352.onrender.com); API reference at `/docs`.
- **Data and inbound email:** MongoDB Atlas stores session-scoped inbox and rate-limit data. Resend inbound email uses Svix signature verification.
- **Guest-session flow:** The frontend creates an isolated guest session through the backend; no account or login is needed for the live sample-inbox test.

## Local Setup and Verification

Requirements: Python 3.14 or newer, Node.js 20.9 or newer, and npm. Commands below use PowerShell from the repository root. Start the backend and frontend in separate terminals.

### 1. Prepare local environment files

```powershell
Copy-Item backend\.env.example backend\.env
Copy-Item frontend\.env.local.example frontend\.env.local
```

Fill in only the values you need in the local files. `SARVAM_API_KEY` enables Sarvam AI features; configure `MONGO_URI` for persistent database-backed inbox data. Resend credentials and the webhook secret are for inbound email integration. The frontend template points to the local API at `http://127.0.0.1:8000`.

### 2. Install and start the backend

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --reload
```

The API is available at `http://127.0.0.1:8000`; interactive API documentation is at `http://127.0.0.1:8000/docs`.

### 3. Install and start the frontend

In a second terminal at the repository root:

```powershell
Set-Location frontend
npm ci
npm run dev
```

Open `http://localhost:3000`. To verify the deployed guest flow without local setup, visit [https://mailbox-rho.vercel.app](https://mailbox-rho.vercel.app); no login is required.

## Security and Repository Hygiene

- **No secrets in Git:** Do not commit API keys, access tokens, webhook secrets, database credentials, or passwords. The repository's tracked environment files are templates with empty values; put real credentials only in your ignored local `.env` files or deployment secret settings.
- **Ignore rules:** `.env` and `.env.*` are ignored, with explicit exceptions for `backend/.env.example` and `frontend/.env.local.example`. Python environments/caches, `frontend/node_modules`, and `frontend/.next` are also ignored.
- **Pre-submission check:** Keep local environment files and build artifacts untracked; review `git status` before publishing. Replace the repository and demo placeholders above, and confirm the selected hackathon track.