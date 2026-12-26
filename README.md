# Mailbox

**A calmer, voice-first inbox powered by 6 Sarvam AI products.**

[Live App](https://mailbox-rho.vercel.app) · [API Docs](https://mailbox-p352.onrender.com/docs)

**60-second demo:** _Coming soon — video link to be added._

## Problem & Solution

Important messages get buried in inbox overload. Mailbox turns email into a priority-ranked audio triage queue, with hands-free voice commands and regional-language support so you can catch up without reading every message.

## Sarvam AI Integrations

| Product | What it does |
| --- | --- |
| Sarvam Prism | Classifies email into `URGENT`, `UNCERTAIN`, `FYI`, or `NOISE`. |
| Sarvam 105B | Creates concise summaries with action items and deadlines. |
| Saaras | Converts voice playback commands to text: next, previous, repeat, flag, skip, summarize, and stop. |
| Bulbul | Reads email summaries aloud with text-to-speech. |
| Mayura / Sarvam Translate | Translates summaries into regional languages before text-to-speech playback. |
| Dictate | Turns spoken replies into clean text for the reply composer. |

## Architecture

**Next.js App Router frontend (Vercel) → FastAPI backend (Render) → MongoDB Atlas + Sarvam AI APIs.**

The lightweight `GET /health` endpoint returns process status without contacting MongoDB or Sarvam, making it suitable for keep-alive checks.

## Local Setup

Prerequisites: Python, Node.js/npm, a MongoDB connection, and a Sarvam API key for AI and voice features. Keep credentials in local environment files; never add real secrets to the repository.

### Backend

From the repository root, use the existing root `.venv` or create it if needed. Copy the example only when `backend/.env` does not already exist, then add your local MongoDB URI and Sarvam key to that file.

```powershell
if (-not (Test-Path .venv)) { python -m venv .venv }
.\.venv\Scripts\Activate.ps1
python -m pip install -r backend\requirements.txt
if (-not (Test-Path backend\.env)) { Copy-Item backend\.env.example backend\.env }
python -m uvicorn backend.app.main:app --reload
```

The API is available at `http://127.0.0.1:8000`; interactive docs are at `http://127.0.0.1:8000/docs`. `backend/.env.example` lists the expected settings. The demo inbox and speech features need a working MongoDB connection and a valid `SARVAM_API_KEY`.

### Frontend

In a second terminal, from the repository root:

```powershell
cd frontend
if (-not (Test-Path .env.local)) { Copy-Item .env.local.example .env.local }
npm install
npm run dev
```

Open `http://localhost:3000`. The frontend API URL is set by `NEXT_PUBLIC_API_BASE_URL` in `frontend/.env.local`, with the local default provided by `.env.local.example`.

## Key API Endpoints

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Lightweight health check. |
| `POST` | `/inbox/demo` | Classify and load the bundled demo emails. |
| `GET` | `/inbox/queue` | Fetch the ranked, bucketed inbox queue. |
| `POST` | `/inbox/{email_id}/translate` | Translate an email summary and action item. |
| `POST` | `/voice/command` | Transcribe a voice command and update playback state. |
| `POST` | `/voice/dictate` | Convert a spoken reply into clean text. |
| `GET` | `/dictate/{email_id}` | Generate Bulbul audio for an email summary. |