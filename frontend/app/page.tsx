"use client";

import { useCallback, useEffect, useRef, useState } from "react";

const BUCKETS = ["URGENT", "UNCERTAIN", "FYI", "NOISE"] as const;
type Bucket = (typeof BUCKETS)[number];

interface EmailRecord {
  id: string;
  sender: string;
  subject: string;
  summary: string;
  bucket: Bucket;
  confidence: number;
  action_item: string | null;
  deadline: string | null;
  queue_rank: number;
  flagged: boolean;
}

interface QueueResponse {
  groups: Record<Bucket, EmailRecord[]>;
  cursor: { cursor_index: number; current_email_id: string | null };
}

interface VoiceResponse {
  transcript: string;
  intent: string;
  spoken_reply: string;
}

const API_BASE = (process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:8000").replace(/\/$/, "");
const SESSION_ID = "mailbox-web";
const EMPTY_COUNTS: Record<Bucket, number> = {
  URGENT: 0,
  UNCERTAIN: 0,
  FYI: 0,
  NOISE: 0,
};

async function responseError(response: Response): Promise<string> {
  const body: unknown = await response.json().catch(() => null);
  if (body && typeof body === "object" && "detail" in body) {
    return String(body.detail);
  }
  return `Request failed (${response.status})`;
}

function audioExtension(mimeType: string): string {
  if (mimeType.includes("webm")) return "webm";
  if (mimeType.includes("ogg")) return "ogg";
  if (mimeType.includes("mp4")) return "m4a";
  if (mimeType.includes("wav")) return "wav";
  return "webm";
}

export default function InboxPage() {
  const [emails, setEmails] = useState<EmailRecord[]>([]);
  const [counts, setCounts] = useState(EMPTY_COUNTS);
  const [currentEmailId, setCurrentEmailId] = useState<string | null>(null);
  const [queueLoading, setQueueLoading] = useState(true);
  const [demoLoading, setDemoLoading] = useState(false);
  const [voiceBusy, setVoiceBusy] = useState(false);
  const [recording, setRecording] = useState(false);
  const [error, setError] = useState("");
  const [voiceResult, setVoiceResult] = useState<VoiceResponse | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const audioUrlRef = useRef<string | null>(null);

  const refreshQueue = useCallback(async () => {
    setQueueLoading(true);
    try {
      const response = await fetch(
        `${API_BASE}/inbox/queue?session_id=${encodeURIComponent(SESSION_ID)}`,
        { cache: "no-store" },
      );
      if (!response.ok) throw new Error(await responseError(response));
      const payload = (await response.json()) as QueueResponse;
      const grouped = Object.fromEntries(
        BUCKETS.map((bucket) => [bucket, payload.groups?.[bucket] ?? []]),
      ) as Record<Bucket, EmailRecord[]>;
      setEmails(BUCKETS.flatMap((bucket) => grouped[bucket]));
      setCounts(
        Object.fromEntries(BUCKETS.map((bucket) => [bucket, grouped[bucket].length])) as Record<Bucket, number>,
      );
      setCurrentEmailId(payload.cursor?.current_email_id ?? null);
      setError("");
    } finally {
      setQueueLoading(false);
    }
  }, []);

  useEffect(() => {
    void refreshQueue().catch((loadError: unknown) => {
      setError(loadError instanceof Error ? loadError.message : "Could not connect to the mailbox API.");
    });
    return () => {
      audioRef.current?.pause();
      streamRef.current?.getTracks().forEach((track) => track.stop());
      if (audioUrlRef.current) URL.revokeObjectURL(audioUrlRef.current);
    };
  }, [refreshQueue]);

  async function loadDemoInbox() {
    setDemoLoading(true);
    setError("");
    try {
      const response = await fetch(`${API_BASE}/inbox/demo`, { method: "POST" });
      if (!response.ok) throw new Error(await responseError(response));
      await refreshQueue();
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : "Could not load the demo inbox.");
    } finally {
      setDemoLoading(false);
    }
  }

  async function playEmail(email: EmailRecord) {
    setError("");
    audioRef.current?.pause();
    if (audioUrlRef.current) URL.revokeObjectURL(audioUrlRef.current);
    try {
      const response = await fetch(`${API_BASE}/dictate/${encodeURIComponent(email.id)}?lang=hi-IN`);
      if (!response.ok) throw new Error(await responseError(response));
      const audioUrl = URL.createObjectURL(await response.blob());
      audioUrlRef.current = audioUrl;
      const player = new Audio(audioUrl);
      audioRef.current = player;
      player.onended = () => {
        URL.revokeObjectURL(audioUrl);
        if (audioUrlRef.current === audioUrl) audioUrlRef.current = null;
      };
      await player.play();
    } catch (playError) {
      setError(playError instanceof Error ? playError.message : "Could not play this email.");
    }
  }

  async function uploadVoiceCommand(blob: Blob) {
    setVoiceBusy(true);
    setError("");
    try {
      const extension = audioExtension(blob.type);
      const audioFile = new File([blob], `voice-command.${extension}`, {
        type: blob.type || "audio/webm",
      });
      const form = new FormData();
      form.append("audio", audioFile);
      form.append("session_id", SESSION_ID);
      const response = await fetch(`${API_BASE}/voice/command`, { method: "POST", body: form });
      if (!response.ok) throw new Error(await responseError(response));
      setVoiceResult((await response.json()) as VoiceResponse);
      await refreshQueue();
    } catch (voiceError) {
      setError(voiceError instanceof Error ? voiceError.message : "Could not process the voice command.");
    } finally {
      setVoiceBusy(false);
    }
  }

  async function recordOrUploadCommand() {
    if (recorderRef.current?.state === "recording") {
      recorderRef.current.stop();
      setRecording(false);
      return;
    }
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
      setError("Audio recording is not supported by this browser.");
      return;
    }
    setError("");
    setVoiceResult(null);
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      streamRef.current = stream;
      chunksRef.current = [];
      const mimeType = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"]
        .find((candidate) => MediaRecorder.isTypeSupported(candidate));
      const recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
      recorderRef.current = recorder;
      recorder.ondataavailable = (event: BlobEvent) => {
        if (event.data.size > 0) chunksRef.current.push(event.data);
      };
      recorder.onstop = () => {
        stream.getTracks().forEach((track) => track.stop());
        streamRef.current = null;
        const recordingBlob = new Blob(chunksRef.current, {
          type: recorder.mimeType || "audio/webm",
        });
        if (recordingBlob.size > 0) void uploadVoiceCommand(recordingBlob);
        else setError("No audio was recorded. Try again.");
      };
      recorder.start();
      setRecording(true);
    } catch (recordError) {
      streamRef.current?.getTracks().forEach((track) => track.stop());
      streamRef.current = null;
      setError(recordError instanceof Error ? recordError.message : "Microphone permission was denied.");
    }
  }

  return (
    <main className="min-h-screen px-4 py-6 sm:px-8 sm:py-10">
      <div className="mx-auto max-w-6xl">
        <header className="mb-10 flex flex-col gap-6 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex items-center gap-3">
            <div className="flex h-12 w-12 items-center justify-center rounded-2xl bg-[#176f50] text-xl font-bold text-white shadow-lg shadow-emerald-900/15">
              m
            </div>
            <div>
              <p className="text-xl font-bold tracking-tight">mailbox</p>
              <p className="text-sm text-[#718078]">A calmer, voice-first inbox</p>
            </div>
          </div>
          <div className="flex flex-wrap gap-3">
            <button
              className="rounded-xl border border-[#dce4dc] bg-white px-4 py-3 text-sm font-semibold text-[#33423a] transition hover:border-[#9db6a6] disabled:cursor-wait disabled:opacity-60"
              disabled={queueLoading}
              onClick={() => void refreshQueue().catch((refreshError: unknown) => setError(String(refreshError)))}
              type="button"
            >
              {queueLoading ? "Refreshing…" : "Refresh inbox"}
            </button>
            <button
              className="rounded-xl bg-[#176f50] px-5 py-3 text-sm font-semibold text-white shadow-md shadow-emerald-900/15 transition hover:bg-[#10593f] disabled:cursor-wait disabled:opacity-60"
              disabled={demoLoading}
              onClick={() => void loadDemoInbox()}
              type="button"
            >
              {demoLoading ? "Loading demo…" : "Load Demo Inbox"}
            </button>
          </div>
        </header>

        <section className="mb-8 grid gap-4 sm:grid-cols-2 lg:grid-cols-4" aria-label="Inbox counts">
          {BUCKETS.map((bucket) => (
            <div key={bucket} className="rounded-2xl border border-[#e4e9e3] bg-white/85 p-5 shadow-sm">
              <div className="mb-4 flex items-center justify-between">
                <span className={`h-2.5 w-2.5 rounded-full ${bucket === "URGENT" ? "bg-rose-500" : bucket === "UNCERTAIN" ? "bg-amber-500" : bucket === "FYI" ? "bg-sky-500" : "bg-slate-400"}`} />
                <span className="text-xs font-medium text-[#87938c]">messages</span>
              </div>
              <p className="text-3xl font-semibold tracking-tight">{counts[bucket]}</p>
              <p className="mt-1 text-xs font-bold tracking-[0.14em] text-[#718078]">{bucket}</p>
            </div>
          ))}
        </section>

        {error && (
          <div className="mb-6 flex items-start justify-between gap-4 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800" role="alert">
            <span>{error}</span>
            <button aria-label="Dismiss error" className="font-bold" onClick={() => setError("")} type="button">×</button>
          </div>
        )}

        <section className="mb-8 rounded-2xl border border-[#dce4dc] bg-white/90 p-5 shadow-sm sm:flex sm:items-center sm:justify-between sm:gap-6">
          <div className="mb-4 sm:mb-0">
            <p className="font-semibold">Voice command</p>
            <p className="mt-1 text-sm text-[#718078]">Say next, previous, repeat, flag, skip, summarize, or stop.</p>
          </div>
          <button
            className={`flex w-full items-center justify-center gap-2 rounded-xl px-5 py-3 text-sm font-semibold text-white transition sm:w-auto ${recording ? "bg-rose-600 hover:bg-rose-700" : "bg-[#243b30] hover:bg-[#172a21]"} disabled:cursor-wait disabled:opacity-60`}
            disabled={voiceBusy}
            onClick={() => void recordOrUploadCommand()}
            type="button"
          >
            <span aria-hidden="true">{recording ? "■" : "●"}</span>
            {voiceBusy ? "Transcribing…" : recording ? "Stop & send recording" : "Record voice command"}
          </button>
          {voiceResult && (
            <div className="mt-4 rounded-xl bg-[#f2f7f3] p-4 text-sm sm:mt-0 sm:max-w-sm">
              <p className="font-semibold text-[#176f50]">Recognized: {voiceResult.transcript}</p>
              <p className="mt-1 text-[#53645a]">Intent: <span className="font-semibold">{voiceResult.intent}</span></p>
              <p className="mt-1 text-[#718078]">{voiceResult.spoken_reply}</p>
            </div>
          )}
        </section>

        <section>
          <div className="mb-4 flex items-end justify-between gap-4">
            <div>
              <p className="text-xs font-bold uppercase tracking-[0.18em] text-[#718078]">Your queue</p>
              <h1 className="mt-1 text-2xl font-semibold tracking-tight">Inbox overview</h1>
            </div>
            <p className="text-sm text-[#718078]">{emails.length} {emails.length === 1 ? "email" : "emails"}</p>
          </div>

          {emails.length === 0 && !queueLoading ? (
            <div className="rounded-2xl border border-dashed border-[#cbd7cd] bg-white/60 px-6 py-16 text-center">
              <p className="text-lg font-semibold">Your inbox is ready</p>
              <p className="mt-2 text-sm text-[#718078]">Load the demo inbox to see ranked emails and try voice playback.</p>
            </div>
          ) : (
            <div className="space-y-4">
              {emails.map((email, index) => (
                <article
                  key={email.id}
                  className={`rounded-2xl border bg-white p-5 shadow-sm transition sm:p-6 ${email.id === currentEmailId ? "border-[#73aa8d] ring-2 ring-[#d9efe1]" : "border-[#e4e9e3]"}`}
                >
                  <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
                    <div className="min-w-0 flex-1">
                      <div className="mb-3 flex flex-wrap items-center gap-2">
                        <span className="rounded-full bg-[#f1f5f1] px-2.5 py-1 text-xs font-bold text-[#53645a]">#{index + 1}</span>
                        <span className={`rounded-full px-2.5 py-1 text-[10px] font-bold tracking-[0.13em] ${email.bucket === "URGENT" ? "bg-rose-100 text-rose-800" : email.bucket === "UNCERTAIN" ? "bg-amber-100 text-amber-800" : email.bucket === "FYI" ? "bg-sky-100 text-sky-800" : "bg-slate-100 text-slate-700"}`}>
                          {email.bucket}
                        </span>
                        {email.id === currentEmailId && <span className="text-xs font-semibold text-[#176f50]">Current</span>}
                        {email.flagged && <span className="text-xs font-semibold text-amber-700">★ Flagged</span>}
                      </div>
                      <p className="truncate text-sm text-[#718078]">{email.sender}</p>
                      <h2 className="mt-1 text-lg font-semibold leading-snug">{email.subject}</h2>
                      <p className="mt-3 max-w-3xl text-sm leading-6 text-[#53645a]">{email.summary}</p>
                      <div className="mt-4 grid gap-3 text-sm sm:grid-cols-3">
                        <p><span className="font-semibold text-[#33423a]">Confidence</span><br /><span className="text-[#718078]">{Math.round(email.confidence * 100)}%</span></p>
                        <p><span className="font-semibold text-[#33423a]">Action item</span><br /><span className="text-[#718078]">{email.action_item || "None"}</span></p>
                        <p><span className="font-semibold text-[#33423a]">Deadline</span><br /><span className="text-[#718078]">{email.deadline || "None"}</span></p>
                      </div>
                    </div>
                    <button
                      className="flex shrink-0 items-center justify-center gap-2 rounded-xl border border-[#cfe0d4] bg-[#f5faf6] px-4 py-2.5 text-sm font-semibold text-[#176f50] transition hover:bg-[#eaf5ed]"
                      onClick={() => void playEmail(email)}
                      type="button"
                    >
                      <span aria-hidden="true">▶</span> Play audio
                    </button>
                  </div>
                </article>
              ))}
            </div>
          )}
        </section>
        <footer className="mt-10 border-t border-[#e1e7e1] pt-5 text-center text-xs text-[#87938c]">
          Mailbox · Voice-first triage for the messages that matter
        </footer>
      </div>
    </main>
  );
}