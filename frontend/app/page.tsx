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
  inbound_email_domain?: string;
}

interface VoiceResponse {
  transcript: string;
  intent: string;
  spoken_reply: string;
}

interface TranslationResult {
  email_id: string;
  target_language_code: string;
  summary: string;
  action_item: string | null;
}

interface DictateResponse {
  text: string;
}

const TRANSLATION_LANGUAGES = [
  { code: "hi-IN", label: "Hindi" },
  { code: "bn-IN", label: "Bengali" },
  { code: "ta-IN", label: "Tamil" },
  { code: "te-IN", label: "Telugu" },
  { code: "mr-IN", label: "Marathi" },
  { code: "gu-IN", label: "Gujarati" },
  { code: "kn-IN", label: "Kannada" },
  { code: "ml-IN", label: "Malayalam" },
  { code: "pa-IN", label: "Punjabi" },
  { code: "or-IN", label: "Odia" },
  { code: "en-IN", label: "English" },
] as const;

const API_BASE = (process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:8000").replace(/\/$/, "");
const SESSION_STORAGE_KEY = "mailbox_session_id";
const DEFAULT_INBOUND_EMAIL_DOMAIN = "mail.yourdomain.com";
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

function getPersistentSessionId(): string {
  const savedSessionId = window.localStorage.getItem(SESSION_STORAGE_KEY);
  if (savedSessionId && /^[a-z0-9]{8}$/.test(savedSessionId)) return savedSessionId;

  const randomBytes = new Uint8Array(8);
  if (window.crypto?.getRandomValues) window.crypto.getRandomValues(randomBytes);
  else randomBytes.forEach((_, index) => { randomBytes[index] = Math.floor(Math.random() * 256); });
  const sessionId = Array.from(randomBytes, (byte) => (byte % 36).toString(36)).join("");
  window.localStorage.setItem(SESSION_STORAGE_KEY, sessionId);
  return sessionId;
}

export default function InboxPage() {
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [inboundEmailDomain, setInboundEmailDomain] = useState(DEFAULT_INBOUND_EMAIL_DOMAIN);
  const [addressCopied, setAddressCopied] = useState(false);
  const [emails, setEmails] = useState<EmailRecord[]>([]);
  const [counts, setCounts] = useState(EMPTY_COUNTS);
  const [currentEmailId, setCurrentEmailId] = useState<string | null>(null);
  const [queueLoading, setQueueLoading] = useState(true);
  const [demoLoading, setDemoLoading] = useState(false);
  const [wakingServer, setWakingServer] = useState(false);
  const [voiceBusy, setVoiceBusy] = useState(false);
  const [recording, setRecording] = useState(false);
  const [error, setError] = useState("");
  const [voiceResult, setVoiceResult] = useState<VoiceResponse | null>(null);
  const [translations, setTranslations] = useState<Record<string, TranslationResult>>({});
  const [targetLanguages, setTargetLanguages] = useState<Record<string, string>>({});
  const [translatingIds, setTranslatingIds] = useState<Record<string, boolean>>({});
  const [replyLanguages, setReplyLanguages] = useState<Record<string, string>>({});
  const [dictatingIds, setDictatingIds] = useState<Record<string, boolean>>({});
  const [replyTexts, setReplyTexts] = useState<Record<string, string>>({});
  const [replyRecordingId, setReplyRecordingId] = useState<string | null>(null);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const replyRecorderRef = useRef<MediaRecorder | null>(null);
  const replyStreamRef = useRef<MediaStream | null>(null);
  const replyChunksRef = useRef<Blob[]>([]);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const audioUrlRef = useRef<string | null>(null);
  const slowWakeupRequestsRef = useRef(0);

  const showWakeupStatusOnSlowRequest = useCallback(async <T,>(request: () => Promise<T>): Promise<T> => {
    let wakeupShown = false;
    const timeout = window.setTimeout(() => {
      wakeupShown = true;
      slowWakeupRequestsRef.current += 1;
      setWakingServer(true);
    }, 3000);
    try {
      return await request();
    } finally {
      window.clearTimeout(timeout);
      if (wakeupShown) {
        slowWakeupRequestsRef.current -= 1;
        setWakingServer(slowWakeupRequestsRef.current > 0);
      }
    }
  }, []);

  const refreshQueue = useCallback(async (showWakeupStatus = false) => {
    if (!sessionId) return;
    setQueueLoading(true);
    try {
      const loadQueue = async () => {
        const response = await fetch(
          `${API_BASE}/inbox/queue?session_id=${encodeURIComponent(sessionId)}`,
          { cache: "no-store" },
        );
        if (!response.ok) throw new Error(await responseError(response));
        const payload = (await response.json()) as QueueResponse;
        setInboundEmailDomain(payload.inbound_email_domain || DEFAULT_INBOUND_EMAIL_DOMAIN);
        const grouped = Object.fromEntries(
          BUCKETS.map((bucket) => [bucket, payload.groups?.[bucket] ?? []]),
        ) as Record<Bucket, EmailRecord[]>;
        setEmails(BUCKETS.flatMap((bucket) => grouped[bucket]));
        setCounts(
          Object.fromEntries(BUCKETS.map((bucket) => [bucket, grouped[bucket].length])) as Record<Bucket, number>,
        );
        setCurrentEmailId(payload.cursor?.current_email_id ?? null);
        setError("");
      };
      if (showWakeupStatus) await showWakeupStatusOnSlowRequest(loadQueue);
      else await loadQueue();
    } finally {
      setQueueLoading(false);
    }
  }, [sessionId, showWakeupStatusOnSlowRequest]);

  useEffect(() => {
    setSessionId(getPersistentSessionId());
  }, []);

  useEffect(() => {
    if (!sessionId) return;
    void refreshQueue(true).catch((loadError: unknown) => {
      setError(loadError instanceof Error ? loadError.message : "Could not connect to the mailbox API.");
    });
    return () => {
      audioRef.current?.pause();
      streamRef.current?.getTracks().forEach((track) => track.stop());
      replyStreamRef.current?.getTracks().forEach((track) => track.stop());
      if (replyRecorderRef.current?.state === "recording") {
        replyRecorderRef.current.onstop = null;
        replyRecorderRef.current.stop();
      }
      if (audioUrlRef.current) URL.revokeObjectURL(audioUrlRef.current);
    };
  }, [refreshQueue, sessionId]);

  async function copyForwardingAddress() {
    if (!sessionId) return;
    try {
      await navigator.clipboard.writeText(`inbox-${sessionId}@${inboundEmailDomain}`);
      setAddressCopied(true);
      window.setTimeout(() => setAddressCopied(false), 1800);
    } catch {
      setError("Could not copy the forwarding address. Please copy it manually.");
    }
  }

  async function loadDemoInbox() {
    if (!sessionId) return;
    setDemoLoading(true);
    setError("");
    try {
      await showWakeupStatusOnSlowRequest(async () => {
        const response = await fetch(
          `${API_BASE}/inbox/demo?session_id=${encodeURIComponent(sessionId)}`,
          { method: "POST" },
        );
        if (!response.ok) throw new Error(await responseError(response));
      });
      await refreshQueue();
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : "Could not load the demo inbox.");
    } finally {
      setDemoLoading(false);
    }
  }

  async function translateEmail(email: EmailRecord) {
    if (!sessionId) return;
    const targetLanguage = targetLanguages[email.id] ?? "hi-IN";
    setTranslatingIds((current) => ({ ...current, [email.id]: true }));
    setError("");
    try {
      const response = await fetch(
        `${API_BASE}/inbox/${encodeURIComponent(email.id)}/translate?session_id=${encodeURIComponent(sessionId)}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ target_language_code: targetLanguage }),
        },
      );
      if (!response.ok) throw new Error(await responseError(response));
      const result = (await response.json()) as TranslationResult;
      setTranslations((current) => ({ ...current, [email.id]: result }));
    } catch (translationError) {
      setError(translationError instanceof Error ? translationError.message : "Could not translate this email.");
    } finally {
      setTranslatingIds((current) => ({ ...current, [email.id]: false }));
    }
  }

  async function playEmail(email: EmailRecord) {
    if (!sessionId) return;
    setError("");
    audioRef.current?.pause();
    if (audioUrlRef.current) URL.revokeObjectURL(audioUrlRef.current);
    try {
      const translation = translations[email.id];
      const spokenSummary = translation?.summary ?? email.summary;
      const spokenAction = translation?.action_item ?? email.action_item;
      const spokenText = [
        spokenSummary,
        spokenAction ? `Action item: ${spokenAction}` : "",
        email.deadline ? `Deadline: ${email.deadline}` : "",
      ].filter(Boolean).join(" ");
      const language = translation?.target_language_code ?? "hi-IN";
      const speechLanguage = language === "or-IN" ? "od-IN" : language;
      const query = new URLSearchParams({
        lang: speechLanguage,
        text: spokenText,
        session_id: sessionId,
      });
      const response = await fetch(
        `${API_BASE}/dictate/${encodeURIComponent(email.id)}?${query.toString()}`,
      );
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

  async function uploadDictateReply(email: EmailRecord, recording: Blob | File) {
    if (!sessionId) return;
    setDictatingIds((current) => ({ ...current, [email.id]: true }));
    setError("");
    try {
      const file = recording instanceof File
        ? recording
        : new File([recording], `reply.${audioExtension(recording.type)}`, {
            type: recording.type || "audio/webm",
          });
      const form = new FormData();
      form.append("audio", file);
      form.append("language_code", replyLanguages[email.id] ?? "hi-IN");
      form.append("mode", "codemix");
      form.append("session_id", sessionId);
      const response = await fetch(`${API_BASE}/voice/dictate`, { method: "POST", body: form });
      if (!response.ok) throw new Error(await responseError(response));
      const result = (await response.json()) as DictateResponse;
      setReplyTexts((current) => ({ ...current, [email.id]: result.text }));
    } catch (dictateError) {
      setError(dictateError instanceof Error ? dictateError.message : "Could not clean this reply recording.");
    } finally {
      setDictatingIds((current) => ({ ...current, [email.id]: false }));
    }
  }

  async function recordReply(email: EmailRecord) {
    if (replyRecorderRef.current?.state === "recording") {
      if (replyRecordingId === email.id) {
        replyRecorderRef.current.stop();
        setReplyRecordingId(null);
      }
      return;
    }
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
      setError("Audio recording is not supported by this browser.");
      return;
    }
    setError("");
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      replyStreamRef.current = stream;
      replyChunksRef.current = [];
      const mimeType = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"]
        .find((candidate) => MediaRecorder.isTypeSupported(candidate));
      const recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
      replyRecorderRef.current = recorder;
      recorder.ondataavailable = (event: BlobEvent) => {
        if (event.data.size > 0) replyChunksRef.current.push(event.data);
      };
      recorder.onstop = () => {
        stream.getTracks().forEach((track) => track.stop());
        replyStreamRef.current = null;
        setReplyRecordingId(null);
        const recording = new Blob(replyChunksRef.current, { type: recorder.mimeType || "audio/webm" });
        if (recording.size > 0) void uploadDictateReply(email, recording);
        else setError("No reply audio was recorded. Try again.");
      };
      recorder.start();
      setReplyRecordingId(email.id);
    } catch (recordError) {
      replyStreamRef.current?.getTracks().forEach((track) => track.stop());
      replyStreamRef.current = null;
      setError(recordError instanceof Error ? recordError.message : "Microphone permission was denied.");
    }
  }

  async function uploadVoiceCommand(blob: Blob) {
    if (!sessionId) return;
    setVoiceBusy(true);
    setError("");
    try {
      const extension = audioExtension(blob.type);
      const audioFile = new File([blob], `voice-command.${extension}`, {
        type: blob.type || "audio/webm",
      });
      const form = new FormData();
      form.append("audio", audioFile);
      form.append("session_id", sessionId);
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
              disabled={queueLoading || !sessionId}
              onClick={() => void refreshQueue().catch((refreshError: unknown) => setError(String(refreshError)))}
              type="button"
            >
              {queueLoading ? "Refreshing…" : "Refresh inbox"}
            </button>
          </div>
        </header>

        {wakingServer && (
          <div className="mb-6 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900" role="status" aria-live="polite">
            Waking up server… (first load on Render free tier takes ~30–45s)
          </div>
        )}

        <section className="mb-8 grid gap-4 sm:grid-cols-[minmax(0,1fr)_auto]" aria-label="Private forwarding address">
          <div className="flex flex-col gap-4 rounded-2xl border border-[#dce4dc] bg-white/90 p-5 shadow-sm sm:flex-row sm:items-center sm:justify-between">
            <div className="min-w-0">
              <p className="text-xs font-bold uppercase tracking-[0.15em] text-[#718078]">Your Private Forwarding Address</p>
              <p className="mt-2 break-all font-mono text-lg font-semibold text-[#243b30]">
                {sessionId ? `inbox-${sessionId}@${inboundEmailDomain}` : "Preparing your private address…"}
              </p>
              <p className="mt-2 max-w-3xl text-sm leading-6 text-[#718078]">
                Forward any email here — or add it in Gmail Settings → Forwarding and POP/IMAP — and it appears in your queue in seconds.
              </p>
            </div>
            <button
              className="shrink-0 rounded-xl border border-[#cfe0d4] bg-[#f5faf6] px-4 py-2.5 text-sm font-semibold text-[#176f50] transition hover:bg-[#eaf5ed] disabled:cursor-wait disabled:opacity-60"
              disabled={!sessionId}
              onClick={() => void copyForwardingAddress()}
              type="button"
            >
              {addressCopied ? "Copied!" : "Copy"}
            </button>
          </div>
          <button
            className="rounded-xl bg-[#176f50] px-6 py-4 text-sm font-semibold text-white shadow-md shadow-emerald-900/15 transition hover:bg-[#10593f] disabled:cursor-wait disabled:opacity-60 sm:min-w-48"
            disabled={demoLoading || !sessionId}
            onClick={() => void loadDemoInbox()}
            type="button"
          >
            {demoLoading ? "Loading demo…" : "Load Demo Inbox"}
          </button>
        </section>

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
                      <p className="mt-3 max-w-3xl text-sm leading-6 text-[#53645a]">
                        {translations[email.id]?.summary ?? email.summary}
                      </p>
                      {translations[email.id] && (
                        <p className="mt-1 text-xs font-medium text-[#176f50]">
                          Translated · {TRANSLATION_LANGUAGES.find(
                            (language) => language.code === translations[email.id].target_language_code,
                          )?.label ?? translations[email.id].target_language_code}
                        </p>
                      )}
                      <div className="mt-4 grid gap-3 text-sm sm:grid-cols-3">
                        <p><span className="font-semibold text-[#33423a]">Confidence</span><br /><span className="text-[#718078]">{Math.round(email.confidence * 100)}%</span></p>
                        <p><span className="font-semibold text-[#33423a]">Action item</span><br /><span className="text-[#718078]">{translations[email.id]?.action_item ?? email.action_item ?? "None"}</span></p>
                        <p><span className="font-semibold text-[#33423a]">Deadline</span><br /><span className="text-[#718078]">{email.deadline || "None"}</span></p>
                      </div>
                      <div className="mt-4 flex flex-wrap items-center gap-2">
                        <label className="sr-only" htmlFor={`translate-language-${index}`}>Translate to</label>
                        <select
                          className="rounded-lg border border-[#dce4dc] bg-white px-2.5 py-2 text-sm text-[#33423a]"
                          disabled={Boolean(translatingIds[email.id])}
                          id={`translate-language-${index}`}
                          onChange={(event) => setTargetLanguages((current) => ({
                            ...current,
                            [email.id]: event.target.value,
                          }))}
                          value={targetLanguages[email.id] ?? "hi-IN"}
                        >
                          {TRANSLATION_LANGUAGES.map((language) => (
                            <option key={language.code} value={language.code}>{language.label}</option>
                          ))}
                        </select>
                        <button
                          className="rounded-lg border border-[#cfe0d4] bg-[#f5faf6] px-3 py-2 text-sm font-semibold text-[#176f50] transition hover:bg-[#eaf5ed] disabled:cursor-wait disabled:opacity-60"
                          disabled={Boolean(translatingIds[email.id])}
                          onClick={() => void translateEmail(email)}
                          type="button"
                        >
                          {translatingIds[email.id] ? "Translating…" : "Translate"}
                        </button>
                        <label className="sr-only" htmlFor={`reply-language-${index}`}>Reply audio language</label>
                        <select
                          className="rounded-lg border border-[#dce4dc] bg-white px-2.5 py-2 text-sm text-[#33423a]"
                          disabled={Boolean(dictatingIds[email.id]) || replyRecordingId === email.id}
                          id={`reply-language-${index}`}
                          onChange={(event) => setReplyLanguages((current) => ({
                            ...current,
                            [email.id]: event.target.value,
                          }))}
                          value={replyLanguages[email.id] ?? "hi-IN"}
                        >
                          <option value="hi-IN">Hindi audio</option>
                          <option value="en-IN">English audio</option>
                        </select>
                        <button
                          className={`rounded-lg px-3 py-2 text-sm font-semibold text-white transition disabled:cursor-wait disabled:opacity-60 ${replyRecordingId === email.id ? "bg-rose-600 hover:bg-rose-700" : "bg-[#243b30] hover:bg-[#172a21]"}`}
                          disabled={Boolean(dictatingIds[email.id]) || (replyRecordingId !== null && replyRecordingId !== email.id) || recording}
                          onClick={() => void recordReply(email)}
                          type="button"
                        >
                          {dictatingIds[email.id]
                            ? "Cleaning reply…"
                            : replyRecordingId === email.id
                              ? "Stop dictation"
                              : "Dictate Reply"}
                        </button>
                        <label className={`cursor-pointer rounded-lg border border-[#dce4dc] bg-white px-3 py-2 text-sm font-semibold text-[#53645a] hover:bg-[#f5f7f3] ${(dictatingIds[email.id] || replyRecordingId !== null || recording) ? "pointer-events-none opacity-50" : ""}`}>
                          Upload audio
                          <input
                            accept="audio/*"
                            className="sr-only"
                            disabled={Boolean(dictatingIds[email.id]) || replyRecordingId !== null || recording}
                            onChange={(event) => {
                              const file = event.target.files?.[0];
                              if (file) void uploadDictateReply(email, file);
                              event.currentTarget.value = "";
                            }}
                            type="file"
                          />
                        </label>
                      </div>
                      <label className="mt-4 block text-sm font-semibold text-[#33423a]" htmlFor={`reply-text-${index}`}>
                        Reply draft
                      </label>
                      <textarea
                        className="mt-1 min-h-24 w-full resize-y rounded-xl border border-[#dce4dc] bg-[#fcfdfb] px-3 py-2 text-sm leading-6 text-[#33423a] outline-none focus:border-[#73aa8d] focus:ring-2 focus:ring-[#d9efe1]"
                        id={`reply-text-${index}`}
                        onChange={(event) => setReplyTexts((current) => ({
                          ...current,
                          [email.id]: event.target.value,
                        }))}
                        placeholder="Use Dictate Reply or upload a voice note to start a reply draft."
                        value={replyTexts[email.id] ?? ""}
                      />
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