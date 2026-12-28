# mailbox — A Calmer, Voice-First Inbox

**Live app:** [https://mailbox-rho.vercel.app](https://mailbox-rho.vercel.app) · [API docs](https://mailbox-p352.onrender.com/docs)

Mailbox turns any email inbox into a calm, voice-first audio queue powered by the Sarvam AI stack.
Get started without Google OAuth: each browser receives an isolated guest token and a small pre-seeded sandbox inbox, then can forward real emails to its private address.

## Architecture / How It Works

```text
Gmail / Any Email
  → Resend Inbound Webhook (POST /webhooks/inbound, Svix-verified)
  → Session-isolated MongoDB Atlas
  → HTML Sanitizer
  → Sarvam Prism (Urgent / Uncertain / FYI / Noise classification)
  → Sarvam 105B (summarization)
  → Mayura (translation)
  → Bulbul (text-to-speech playback)
  → Saaras / Dictate (voice commands: next, previous, repeat, flag, skip, summarize, stop)
```

The Next.js App Router frontend runs on Vercel, while the FastAPI backend runs on Render. Opaque guest tokens bind each browser to an owner-scoped inbox; MongoDB stores token digests, inbox ownership, and shared per-user rate-limit windows. The lightweight `GET /health` endpoint supports keep-alive checks without calling MongoDB or Sarvam.

## Key Features

- **Zero-OAuth onboarding:** Each browser gets a private forwarding alias, `inbox-<session_id>@yiacaliesi.resend.app`. An in-app Gmail forwarding verification banner helps complete setup.
- **Guest sandbox:** New visitors start with a small, isolated, clearly marked sample inbox; real inbound messages remain scoped to that guest identity.
- **Listen and navigate:** A sticky bottom voice player offers Play/Pause, Previous/Next, playback speed (`1x` / `1.25x` / `1.5x`), and active-card highlighting.
- **Stay current:** Silent 15-second background polling while the tab is visible, with a live status indicator.
- **Webhook safety:** Resend inbound requests are verified with Svix signatures; unknown forwarding aliases are ignored, and inbox reads require an owner-bound bearer token.
- **Voice cost controls:** `/voice/dictate`, `/voice/command`, and Bulbul TTS are rate-limited per user; voice-provider latency is logged.
- **Draft safety:** Voice confirmation reads back the recipient and subject; confirmation saves an unsent draft with a 10-second undo action.
- **Sarvam AI stack:** Prism prioritizes messages; 105B summarizes; Mayura translates; Bulbul reads aloud; Saaras recognizes playback commands; Dictate cleans up spoken replies.

## Tech Stack

- **Frontend:** Next.js App Router on Vercel
- **Backend:** FastAPI on Render
- **Database:** MongoDB Atlas with per-user/session email isolation, expiring guest tokens, and rate-limit counters
- **Inbound email:** Resend Inbound with Svix webhook signature verification
- **AI and voice:** Sarvam Prism, 105B, Mayura, Bulbul, Saaras, and Dictate

## Quick Test

1. Visit the [live app](https://mailbox-rho.vercel.app) and explore the isolated sample inbox.
2. Copy your private forwarding address shown in the inbox.
3. Forward any email to that address; once it arrives, play it to hear its summary read aloud.