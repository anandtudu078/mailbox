# Mailbox

Mailbox is a voice-first email triage demo with a FastAPI backend and a Next.js dashboard.

## Run locally

1. Start MongoDB locally and configure `backend/.env` with `MONGO_URI`, `MONGO_DB_NAME`, and a valid `SARVAM_API_KEY`. Speech endpoints return `503` until a key is configured; provider errors return `502`.
2. From the project root, activate the existing virtual environment, install backend requirements if needed, and start the API:

   ```powershell
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r backend\requirements.txt
   python -m uvicorn backend.app.main:app --reload
   ```

   The API health check is at `http://127.0.0.1:8000/health`.
3. In a second terminal, prepare and start the frontend:

   ```powershell
   cd frontend
   Copy-Item .env.local.example .env.local
   npm install
   npm run dev
   ```

   Open `http://localhost:3000`. The frontend reads the backend URL from `NEXT_PUBLIC_API_BASE_URL` in `frontend/.env.local`.

Use the **Load Demo Inbox** button to create the sample queue. Audio playback and voice commands require the Sarvam API key and a working MongoDB connection.