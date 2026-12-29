"use client";

import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";

const BUCKETS = ["URGENT", "UNCERTAIN", "FYI", "NOISE"] as const;
type Bucket = (typeof BUCKETS)[number];
const QUEUE_FILTERS = ["ALL", ...BUCKETS] as const;
type QueueFilter = (typeof QUEUE_FILTERS)[number];
const WAKE_VAD_DEBUG = process.env.NEXT_PUBLIC_WAKE_VAD_DEBUG === "true";
const VOICE_COMMANDS = ["next", "previous", "repeat", "flag", "summarize", "stop"] as const;
type VoiceCommand = (typeof VOICE_COMMANDS)[number];
type BriefingPosition = "first" | "middle" | "last";
const VOICE_VIBE_PRESETS = [
  { id: "executive", label: "Executive", description: "Crisp, neutral, and direct" },
  { id: "warm", label: "Warm", description: "Friendly, calm, and conversational" },
  { id: "bidu", label: "Bidu", description: "Casual buddy energy with light Mumbai flavor" },
  { id: "hinglish", label: "Hinglish", description: "Natural English-Hindi mix" },
] as const;
type VoiceVibe = (typeof VOICE_VIBE_PRESETS)[number]["id"];
type BulbulCueId = "acknowledgement" | "full-mail-prompt" | "next-mail-prompt" | "paused" | "skip-noise";
type QuickAction = { kind: "otp" | "amount" | "deadline"; label: string; value?: string };
type ForwardingGuide = "gmail" | "outlook";
type ForwardingConfirmationStatus = "confirmed" | "dismissed";
type WakeWordStatus = "idle" | "listening" | "acknowledging" | "transcribing" | "thinking" | "speaking";

interface EmailRecord {
  id: string;
  sender: string;
  subject: string;
  body_clean?: string;
  received_at?: string;
  is_new?: boolean;
  summary: string;
  bucket: Bucket;
  confidence: number;
  action_item: string | null;
  deadline: string | null;
  queue_rank: number;
  flagged: boolean;
  status?: "processing" | "ready" | "failed";
}

interface QueueResponse {
  groups: Record<Bucket, EmailRecord[]>;
  cursor: { cursor_index: number; current_email_id: string | null };
  inbound_email_domain?: string;
}

interface GuestSessionResponse {
  access_token: string;
  session_id: string;
  user_id: string;
  expires_at: string;
}

interface VoiceResponse {
  transcript: string;
  intent: string;
  spoken_reply: string;
  current_email_id: string | null;
}

type VoiceAgentAction = "play_all" | "play_filtered" | "speak_reply" | "read_full" | "next_email" | "previous_email" | "repeat" | "draft_reply" | "open_reply_composer" | "confirm_send" | "discard_draft" | "change_language" | "stop";

interface PendingVoiceDraft {
  email_id: string;
  body: string;
}

interface VoiceAgentResponse {
  action: VoiceAgentAction;
  email_ids: string[];
  draft_body: string | null;
  language: string | null;
  spoken_reply: string;
  transcript: string;
  undo_expires_at?: string;
  diagnostic_code?: string;
  recovered?: boolean;
}

interface TranslationResult {
  email_id: string;
  target_language_code: string;
  summary: string;
  action_item: string | null;
  deadline?: string | null;
  voice_vibe?: VoiceVibe;
}

interface DictateResponse {
  text: string;
  confidence?: number;
}

interface ReplyDraftResponse {
  subject: string;
  body: string;
  recipient?: string;
}

interface CourierDropFlight {
  emailId: string;
  startX: number;
  startY: number;
  arcX: number;
  arcY: number;
  settleX: number;
  settleY: number;
  deltaX: number;
  deltaY: number;
  landingX: number;
}

interface CourierPickup {
  emailId: string;
  x: number;
}

interface CourierWalker {
  emailId: string;
  x: number;
  targetX: number;
  phase: "idle" | "dispatch" | "to-pickup" | "collecting" | "to-dock" | "depositing";
  direction: "left" | "right";
}

type PlaybackPhase = "idle" | "thinking" | "speaking";
type BriefingCheckpoint = "idle" | "playing" | "awaiting-command" | "drafting";
interface ActivePlaybackTurn {
  sequence: number;
  emailId: string | null;
  phase: PlaybackPhase;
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
const PLAYBACK_LANGUAGES = [
  { code: "en-IN", label: "English" },
  { code: "hi-IN", label: "हिंदी" },
  { code: "hinglish", label: "Hinglish" },
  { code: "bn-IN", label: "Bengali" },
  { code: "ta-IN", label: "Tamil" },
  { code: "te-IN", label: "Telugu" },
  { code: "mr-IN", label: "Marathi" },
  { code: "gu-IN", label: "Gujarati" },
  { code: "kn-IN", label: "Kannada" },
  { code: "ml-IN", label: "Malayalam" },
  { code: "pa-IN", label: "Punjabi" },
  { code: "or-IN", label: "Odia" },
] as const;
type PlaybackLanguage = (typeof PLAYBACK_LANGUAGES)[number]["code"];

function isVoiceVibe(value: string): value is VoiceVibe {
  return VOICE_VIBE_PRESETS.some((preset) => preset.id === value);
}

function getVoiceVibePreset(voiceVibe: VoiceVibe) {
  return VOICE_VIBE_PRESETS.find((preset) => preset.id === voiceVibe) ?? VOICE_VIBE_PRESETS[0];
}

function getVoiceOutputLanguage(language: PlaybackLanguage, voiceVibe: VoiceVibe): PlaybackLanguage {
  return voiceVibe === "hinglish" ? "hinglish" : language;
}

function getEffectivePlaybackRate(speed: number): number {
  return Math.min(2, Math.max(0.85, speed));
}

function getMatchingTranslation(
  translations: Record<string, TranslationResult>,
  emailId: string | null | undefined,
  language: PlaybackLanguage,
  voiceVibe: VoiceVibe,
): TranslationResult | undefined {
  if (!emailId) return undefined;
  const translation = translations[emailId];
  if (translation?.target_language_code !== language) return undefined;
  return translation.voice_vibe === voiceVibe || (voiceVibe === "executive" && !translation.voice_vibe)
    ? translation
    : undefined;
}

function localizedSpeechFallback(english: string, hindi: string, language: PlaybackLanguage): string {
  if (language === "en-IN") return english;
  if (language === "hi-IN" || language === "hinglish") return hindi;
  if (english === "Paused.") {
    const paused: Partial<Record<PlaybackLanguage, string>> = {
      "bn-IN": "থামানো হয়েছে।",
      "ta-IN": "நிறுத்தப்பட்டது.",
      "te-IN": "ఆపివేయబడింది.",
      "mr-IN": "थांबवले आहे.",
      "gu-IN": "થોભાવવામાં આવ્યું છે.",
      "kn-IN": "ನಿಲ್ಲಿಸಲಾಗಿದೆ.",
      "ml-IN": "നിർത്തി.",
      "pa-IN": "ਰੋਕ ਦਿੱਤਾ ਗਿਆ ਹੈ।",
      "or-IN": "ଅଟକାଇ ଦିଆଗଲା।",
    };
    return paused[language] ?? VOICE_STATUS_COPY[language].retry;
  }
  return VOICE_STATUS_COPY[language].retry;
}

function getBriefingCheckpointPrompt(language: PlaybackLanguage, voiceVibe: VoiceVibe): string {
  if (language === "en-IN") {
    if (voiceVibe === "executive") return "Would you like the full email, or should I move to the next one?";
    if (voiceVibe === "bidu") return "Want the full mail, or should I move to the next one?";
    return "Would you like me to read the full email, or shall we move to the next one?";
  }
  if (language === "hinglish") {
    return voiceVibe === "executive"
      ? "Full email sunna hai, ya main next email par jaun?"
      : "Full mail sunna hai, ya next wale par chalein?";
  }
  if (language === "hi-IN") {
    if (voiceVibe === "executive") return "क्या मैं पूरा ईमेल पढ़ूँ, या अगले ईमेल पर जाऊँ?";
    if (voiceVibe === "bidu") return "पूरा मेल सुनाऊँ, या अगले वाले पर चलें?";
    return "क्या मैं आपको पूरा ईमेल पढ़कर सुनाऊँ, या हम अगले ईमेल पर चलें?";
  }
  const prompts: Partial<Record<PlaybackLanguage, string>> = {
    "bn-IN": "আমি কি পুরো ইমেলটি পড়ব, নাকি পরেরটিতে যাব?",
    "ta-IN": "முழு மின்னஞ்சலையும் படிக்கவா, அல்லது அடுத்ததுக்குச் செல்லவா?",
    "te-IN": "పూర్తి ఇమెయిల్ చదవనా, లేక తర్వాతిదానికి వెళ్లనా?",
    "mr-IN": "मी पूर्ण ईमेल वाचू का, की पुढच्या ईमेलकडे जाऊ?",
    "gu-IN": "શું હું આખો ઈમેઇલ વાંચું, કે પછીના ઈમેઇલ પર જાઉં?",
    "kn-IN": "ಪೂರ್ಣ ಇಮೇಲ್ ಓದಬೇಕೇ, ಅಥವಾ ಮುಂದಿನದಕ್ಕೆ ಹೋಗಬೇಕೇ?",
    "ml-IN": "മുഴുവൻ ഇമെയിൽ വായിക്കണോ, അതോ അടുത്തതിലേക്ക് പോകണോ?",
    "pa-IN": "ਕੀ ਮੈਂ ਪੂਰੀ ਈਮੇਲ ਪੜ੍ਹਾਂ, ਜਾਂ ਅਗਲੀ ਈਮੇਲ ਤੇ ਜਾਵਾਂ?",
    "or-IN": "ପୂରା ଇମେଲ୍‌ଟି ପଢ଼ିବି, ନା ପରବର୍ତ୍ତୀକୁ ଯିବି?",
  };
  return prompts[language] ?? "Would you like the full email, or should I move to the next one?";
}

const API_BASE = (process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:8000").replace(/\/$/, "");
const SESSION_STORAGE_KEY = "mailbox_session_id";
const AUTH_TOKEN_STORAGE_KEY = "mailbox_guest_token";
const THEME_STORAGE_KEY = "mailbox_theme";
const FORWARDING_CONFIRMATION_STORAGE_PREFIX = "mailbox_forwarding_confirmation";
const PLAYBACK_SPEED_STORAGE_KEY = "mailbox_playback_speed";
const VOICE_VIBE_STORAGE_KEY = "mailbox_voice_vibe";
const SENSITIVE_PREVIEW_STORAGE_KEY = "mailbox_auto_blur_sensitive_previews";
const DEFAULT_INBOUND_EMAIL_DOMAIN = process.env.NEXT_PUBLIC_INBOUND_EMAIL_DOMAIN || "yiacaliesi.resend.app";
const PLAYBACK_SPEEDS = [1, 1.25, 1.5, 2] as const;
const EMAIL_BODY_TTL_HOURS = 72;
const VOICE_REQUEST_TIMEOUT_MS = 45_000;
const VOICE_STATUS_COPY: Record<PlaybackLanguage, { retry: string; unavailable: string }> = {
  "en-IN": { retry: "I didn't catch that. Please try again.", unavailable: "Voice assistance is temporarily unavailable. Please try again shortly." },
  "hi-IN": { retry: "समझ नहीं आया। कृपया फिर से बोलें।", unavailable: "वॉइस सहायता अभी उपलब्ध नहीं है। कृपया थोड़ी देर बाद फिर कोशिश करें।" },
  hinglish: { retry: "Samajh nahi aaya. Please ek baar phir boliye.", unavailable: "Voice help abhi available nahi hai. Thodi der baad phir try karein." },
  "bn-IN": { retry: "শুনতে পারিনি। অনুগ্রহ করে আবার বলুন।", unavailable: "ভয়েস সহায়তা সাময়িকভাবে উপলভ্য নয়। কিছুক্ষণ পরে আবার চেষ্টা করুন।" },
  "ta-IN": { retry: "சரியாகக் கேட்கவில்லை. மீண்டும் சொல்லுங்கள்.", unavailable: "குரல் உதவி தற்காலிகமாகக் கிடைக்கவில்லை. சிறிது நேரம் கழித்து முயற்சிக்கவும்." },
  "te-IN": { retry: "సరిగ్గా వినలేకపోయాను. దయచేసి మళ్లీ చెప్పండి.", unavailable: "వాయిస్ సహాయం తాత్కాలికంగా అందుబాటులో లేదు. కొద్దిసేపటి తర్వాత ప్రయత్నించండి." },
  "mr-IN": { retry: "मला नीट ऐकू आले नाही. कृपया पुन्हा बोला.", unavailable: "व्हॉइस सहाय्य तात्पुरते उपलब्ध नाही. कृपया थोड्या वेळाने पुन्हा प्रयत्न करा." },
  "gu-IN": { retry: "બરાબર સંભળાયું નહીં. કૃપા કરીને ફરી બોલો.", unavailable: "વૉઇસ સહાય અત્યારે ઉપલબ્ધ નથી. થોડી વાર પછી ફરી પ્રયાસ કરો." },
  "kn-IN": { retry: "ಸರಿಯಾಗಿ ಕೇಳಿಸಲಿಲ್ಲ. ದಯವಿಟ್ಟು ಮತ್ತೆ ಹೇಳಿ.", unavailable: "ಧ್ವನಿ ಸಹಾಯ ತಾತ್ಕಾಲಿಕವಾಗಿ ಲಭ್ಯವಿಲ್ಲ. ಸ್ವಲ್ಪ ಸಮಯದ ನಂತರ ಮತ್ತೆ ಪ್ರಯತ್ನಿಸಿ." },
  "ml-IN": { retry: "വ്യക്തമായി കേൾക്കാനായില്ല. ദയവായി വീണ്ടും പറയൂ.", unavailable: "ശബ്ദസഹായം താൽക്കാലികമായി ലഭ്യമല്ല. കുറച്ച് കഴിഞ്ഞ് വീണ്ടും ശ്രമിക്കുക." },
  "pa-IN": { retry: "ਮੈਨੂੰ ਠੀਕ ਤਰ੍ਹਾਂ ਸੁਣਾਈ ਨਹੀਂ ਦਿੱਤਾ। ਕਿਰਪਾ ਕਰਕੇ ਦੁਬਾਰਾ ਕਹੋ।", unavailable: "ਵੌਇਸ ਸਹਾਇਤਾ ਕੁਝ ਸਮੇਂ ਲਈ ਉਪਲਬਧ ਨਹੀਂ ਹੈ। ਥੋੜ੍ਹੀ ਦੇਰ ਬਾਅਦ ਕੋਸ਼ਿਸ਼ ਕਰੋ।" },
  "or-IN": { retry: "ମୁଁ ଠିକ୍ ଭାବେ ଶୁଣିପାରିଲି ନାହିଁ। ଦୟାକରି ପୁଣି କୁହନ୍ତୁ।", unavailable: "ଭଏସ୍ ସହାୟତା ସାମୟିକ ଭାବେ ଉପଲବ୍ଧ ନାହିଁ। କିଛି ସମୟ ପରେ ପୁଣି ଚେଷ୍ଟା କରନ୍ତୁ।" },
};
const EMPTY_COUNTS: Record<Bucket, number> = {
  URGENT: 0,
  UNCERTAIN: 0,
  FYI: 0,
  NOISE: 0,
};

function formatDuration(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  const remainingSeconds = seconds % 60;
  return remainingSeconds ? `${minutes}m ${remainingSeconds}s` : `${minutes}m`;
}

function getBriefingPosition(index: number, total: number): BriefingPosition {
  if (index === 0) return "first";
  if (index === total - 1) return "last";
  return "middle";
}

function normalizeWakeTranscript(transcript: string): string {
  return transcript.toLocaleLowerCase().normalize("NFKC")
    .replace(/[^\p{L}\p{N}\p{M}]+/gu, " ").replace(/\s+/g, " ").trim();
}

function normalizePlaybackCommand(transcript: string): string {
  return normalizeWakeTranscript(transcript).replace(/\bestede\b/g, "instead");
}

function getInstantVoiceAction(
  transcript: string,
  hasPendingDraft: boolean,
  hasActiveEmail: boolean,
  awaitingCommand = false,
): VoiceAgentAction | null {
  const command = normalizePlaybackCommand(transcript);
  if (["stop", "pause", "hold on", "end playback", "रुको", "रुकें", "रोकें", "बंद करो"].includes(command)) return "stop";
  if ([
    "next", "skip", "next mail", "next email", "next one", "move to the next one",
    "move to next one", "move to the next email", "move to next email", "go to the next one",
    "go next", "move on", "continue", "अगला", "अगली", "अगला ईमेल", "अगली ईमेल", "आगे", "आगे बढ़ो",
  ].includes(command)) return "next_email";
  if (hasPendingDraft) return null;
  if (["previous", "prev", "back", "go back", "earlier"].includes(command)) return "previous_email";
  if (["draft", "draft reply", "reply", "compose reply"].includes(command)) {
    return "open_reply_composer";
  }
  if (["repeat", "say that again"].includes(command)) return "repeat";
  if (hasActiveEmail && awaitingCommand && ["yes", "yeah", "yep", "sure", "okay", "ok", "haan", "ha", "ji", "हाँ"].includes(command)) {
    return "read_full";
  }
  const explicitFullMailRequest = [
    "full", "full email", "read full", "read it", "read more",
    "read the full mail", "read full mail", "read full email", "read the full email",
    "read the whole mail", "read whole mail", "read the entire mail", "read entire mail",
    "read the full mail instead", "read full mail instead", "read it instead", "yes read it instead",
    "yes read it", "yes read the full email", "yes read full email", "okay read it", "ok read it", "please read it",
    "yeah read the full email", "yep read the full email", "sure read the full email",
    "haan padho", "poora padho", "pura padho", "full padho", "पूरा पढ़ो", "पूरा", "पूरा ईमेल",
    "पूरा मेल", "पूरा ईमेल पढ़ो", "पूरा मेल पढ़ो",
  ].includes(command);
  if (explicitFullMailRequest) {
    return "read_full";
  }
  return null;
}

function containsWakePhrase(transcript: string): boolean {
  const normalized = ` ${normalizeWakeTranscript(transcript)} `;
  return ["hey mailbox", "hello mailbox", "hi mailbox", "ok mailbox", "mailbox", "mail box", "hey mail box", "मेलबॉक्स"]
    .some((phrase) => normalized.includes(` ${phrase} `));
}

function isBargeInStopTranscript(transcript: string): boolean {
  const normalized = normalizeWakeTranscript(transcript);
  if (/\b(?:do not|dont|never) stop\b/.test(normalized)) return false;
  return /^(?:(?:please|can you|could you|just)\s+)*(?:stop|pause|hold on)(?:\s+(?:please|now|reading|talking|the|this|my|audio|playback|email|mail|a|second|minute)){0,6}$/.test(normalized);
}

function isPlaybackLanguage(value: string): value is PlaybackLanguage {
  return PLAYBACK_LANGUAGES.some((language) => language.code === value);
}

function isSensitiveEmail(email: EmailRecord): boolean {
  return /\b(?:otp|password|bank|account|pin|cvv|statement|medical|prescription)\b/i.test(`${email.subject}\n${email.summary}`);
}

function getEmailTtlLabel(receivedAt: string | undefined, now: number): string {
  const receivedAtMs = Date.parse(receivedAt ?? "");
  if (!Number.isFinite(receivedAtMs)) return `TTL: ${EMAIL_BODY_TTL_HOURS}h`;

  const remainingMs = receivedAtMs + EMAIL_BODY_TTL_HOURS * 60 * 60 * 1000 - now;
  if (remainingMs <= 0) return "Auto-deletes now";
  return `Auto-deletes in ${Math.ceil(remainingMs / (60 * 60 * 1000))}h`;
}

function getQuickActions(email: EmailRecord): QuickAction[] {
  const source = `${email.subject}\n${email.summary}\n${email.body_clean ?? ""}`;
  const otpMatch = source.match(/\b(?:otp|one[-\s]?time(?:\s+password)?|verification\s+code|verify(?:\s+your)?\s+code|security\s+code|code)\b[\s:#=-]{0,20}(?:is\s+)?(\d{4,8})\b/i)
    ?? source.match(/\b(\d{4,8})\b[\s,.;:!'-]{0,20}(?:is\s+your\s+)?(?:otp|one[-\s]?time(?:\s+password)?|verification\s+code|security\s+code)\b/i);
  const amountMatch = source.match(/(?:₹|\$|€|£|Rs\.?|INR)\s*(?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d{1,2})?/i);
  const deadlineMatch = source.match(/\b(?:due\s+(?:today|tonight|tomorrow|in\s+\d+\s+(?:hours?|days?))|(?:before|by)\s+\d{1,2}(?::\d{2})?\s*(?:a\.?m\.?|p\.?m\.?)|(?:deadline|submission|confirmation)\s+(?:is\s+)?(?:today|tonight|tomorrow)|(?:due|submit|confirm|respond)\s+(?:by|before)\s+[^,.;\n]{1,28}|by\s+(?:today|tonight|tomorrow))/i)
    ?? source.match(/\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?|(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?\s+\d{1,2}(?:,?\s+\d{4})?|\d{1,2}(?:st|nd|rd|th)?\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?))\b/i);

  const actions: QuickAction[] = [];
  if (otpMatch) actions.push({ kind: "otp", label: `OTP ${otpMatch[1]}`, value: otpMatch[1] });
  if (amountMatch) actions.push({ kind: "amount", label: amountMatch[0].replace(/\s+/g, " ").trim() });
  const deadline = email.deadline?.trim() || deadlineMatch?.[0]?.trim();
  if (deadline) actions.push({ kind: "deadline", label: email.deadline ? `Due ${deadline}` : deadline });
  return actions.slice(0, 3);
}

function getCalendarEventUrl(email: EmailRecord, deadline: string): string {
  const details = [
    `From: ${email.sender}`,
    email.summary,
    deadline ? `Deadline: ${deadline}` : "",
  ].filter(Boolean).join("\n\n");
  const params = new URLSearchParams({
    action: "TEMPLATE",
    text: email.subject || "Email follow-up",
    details,
  });
  return `https://calendar.google.com/calendar/render?${params.toString()}`;
}

async function responseError(response: Response): Promise<string> {
  const body: unknown = await response.json().catch(() => null);
  if (body && typeof body === "object" && "detail" in body) {
    return String(body.detail);
  }
  return `Request failed (${response.status})`;
}

class VoiceRequestError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly diagnosticCode?: string,
    readonly requestId?: string,
  ) {
    super(message);
    this.name = "VoiceRequestError";
  }
}

async function voiceResponseError(response: Response): Promise<VoiceRequestError> {
  return new VoiceRequestError(
    await responseError(response),
    response.status,
    response.headers.get("X-Voice-Diagnostic-Code") ?? undefined,
    response.headers.get("X-Voice-Request-Id") ?? undefined,
  );
}

function localizedVoiceUnavailableMessage(language: string, error?: unknown): string {
  const activeLanguage = isPlaybackLanguage(language) ? language : "en-IN";
  const message = VOICE_STATUS_COPY[activeLanguage].unavailable;
  if (process.env.NODE_ENV === "production" && process.env.NEXT_PUBLIC_APP_ENV !== "staging") return message;
  const voiceError = error instanceof VoiceRequestError ? error : null;
  const diagnosticCode = voiceError?.diagnosticCode
    ?? (voiceError?.status ? `HTTP_${voiceError.status}` : (error as Error | undefined)?.name === "TimeoutError" ? "CLIENT_TIMEOUT" : "VOICE_REQUEST_FAILED");
  const requestId = voiceError?.requestId;
  return `${message} (${diagnosticCode}${requestId ? ` · ${requestId}` : ""})`;
}

function isVoiceUnavailableNotice(notice: string): boolean {
  return Object.values(VOICE_STATUS_COPY).some(({ unavailable }) => notice.startsWith(unavailable));
}

function createVoiceRequestId(): string {
  return globalThis.crypto?.randomUUID?.() ?? `voice-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

async function withRequestTimeout<T>(
  timeoutMs: number,
  request: (signal: AbortSignal) => Promise<T>,
  externalSignal?: AbortSignal,
): Promise<T> {
  const controller = new AbortController();
  const timeoutError = new Error("Voice request timed out");
  timeoutError.name = "TimeoutError";
  let timedOut = false;
  const timeout = setTimeout(() => {
    timedOut = true;
    controller.abort(timeoutError);
  }, timeoutMs);
  const abortFromCaller = () => controller.abort(externalSignal?.reason);
  if (externalSignal?.aborted) abortFromCaller();
  else externalSignal?.addEventListener("abort", abortFromCaller, { once: true });

  try {
    return await request(controller.signal);
  } catch (requestError) {
    if (timedOut) throw timeoutError;
    throw requestError;
  } finally {
    clearTimeout(timeout);
    externalSignal?.removeEventListener("abort", abortFromCaller);
  }
}

async function fetchWithReadRetries(input: RequestInfo | URL, init: RequestInit): Promise<Response> {
  if ((init.method ?? "GET").toUpperCase() !== "GET") return fetch(input, init);
  const maxAttempts = 3;
  const signal = init.signal;
  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    let response: Response;
    try {
      response = await fetch(input, init);
    } catch (requestError) {
      if (signal?.aborted || attempt === maxAttempts - 1) throw requestError;
      await waitForReadRetry(attempt, signal);
      continue;
    }
    if (![429, 503, 504].includes(response.status) || attempt === maxAttempts - 1) return response;
    const retryAfter = Number(response.headers.get("Retry-After"));
    const retryDelay = Number.isFinite(retryAfter) && retryAfter >= 0
      ? Math.min(1500, retryAfter * 1000)
      : Math.min(1000, 250 * (2 ** attempt));
    await response.body?.cancel().catch(() => undefined);
    await waitForReadRetry(attempt, signal, retryDelay);
  }
  throw new Error("Idempotent read retry limit reached");
}

function waitForReadRetry(attempt: number, signal?: AbortSignal | null, overrideDelay?: number): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(signal.reason ?? new DOMException("Request aborted", "AbortError"));
      return;
    }
    const delay = overrideDelay ?? Math.min(1000, 250 * (2 ** attempt));
    const timer = window.setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, delay);
    const onAbort = () => {
      window.clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      reject(signal?.reason ?? new DOMException("Request aborted", "AbortError"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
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

function isForwardingConfirmationEmail(email: EmailRecord): boolean {
  const sender = email.sender.match(/<([^>]+)>/)?.[1] ?? email.sender;
  return sender.trim().toLowerCase() === "forwarding-noreply@google.com"
    || email.subject.toLowerCase().includes("gmail forwarding confirmation");
}

function forwardingConfirmationStorageKey(sessionId: string, emailId: string): string {
  return `${FORWARDING_CONFIRMATION_STORAGE_PREFIX}:${sessionId}:${emailId}`;
}

function readForwardingConfirmationStatus(sessionId: string, emailId: string): ForwardingConfirmationStatus | null {
  try {
    const savedStatus = window.localStorage.getItem(forwardingConfirmationStorageKey(sessionId, emailId));
    return savedStatus === "confirmed" || savedStatus === "dismissed" ? savedStatus : null;
  } catch {
    return null;
  }
}

function getForwardingConfirmation(emails: EmailRecord[]) {
  const email = emails.find(isForwardingConfirmationEmail);
  if (!email) return null;

  const body = `${email.body_clean ?? ""}\n${email.summary}`;
  const links = body.match(/https?:\/\/[^\s<>"']+/gi) ?? [];
  const confirmationUrl = links.map((link) => link.replace(/[),.;:!?\]}]+$/, ""))
    .find((link) => {
      try {
        const url = new URL(link);
        return url.protocol === "https:" && (url.hostname === "google.com" || url.hostname.endsWith(".google.com"));
      } catch {
        return false;
      }
    }) ?? null;
  const codeMatch = body.match(/(?:confirmation|verification|security|confirm(?:ation)?)(?:\s+code)?\D{0,24}(\d{4,8})/i)
    ?? body.match(/(\d{4,8})\D{0,24}(?:confirmation|verification|security)\s*code/i);

  return { email, confirmationUrl, code: codeMatch?.[1] ?? null };
}

type DashboardIconName = "inbox" | "flame" | "eye" | "document" | "bellOff" | "waveform" | "pencilSparkle" | "copy" | "refresh" | "play" | "pause" | "reply" | "check" | "archive" | "calendar" | "microphone" | "moon" | "sun" | "arrowLeft" | "arrowRight";

function DashboardIcon({ name, className }: { name: DashboardIconName; className?: string }) {
  let shape: ReactNode;
  switch (name) {
    case "inbox": shape = <><path d="M4 5h16v14H4z" /><path d="M4 13h4l2 3h4l2-3h4" /></>; break;
    case "flame": shape = <><path d="M12 22c4.2 0 7-2.7 7-6.5 0-3.2-1.8-5.5-4.8-8.5.1 2.1-.7 3.3-2.1 4.2C11.7 8.1 9.7 5.7 7 3c.4 4.1-.2 6.1-2.2 8.8C1.4 16.4 5.2 22 12 22Z" /><path d="M12 18.5c1.8 0 3-1.2 3-2.8 0-1.2-.7-2.2-1.8-3.2-.1 1.1-.6 1.7-1.4 2.2-.3-1.1-1-1.8-1.8-2.6-.8 3.1-.4 6.4 2 6.4Z" /></>; break;
    case "eye": shape = <><path d="M2.5 12s3.4-6 9.5-6 9.5 6 9.5 6-3.4 6-9.5 6-9.5-6-9.5-6Z" /><circle cx="12" cy="12" r="2.6" /></>; break;
    case "document": shape = <><path d="M6 3.5h8l4 4V20H6z" /><path d="M14 3.5V8h4M9 12h6M9 15h6" /><circle cx="10" cy="18" r=".5" fill="currentColor" stroke="none" /></>; break;
    case "bellOff": shape = <><path d="M18 9a6 6 0 0 0-10.9-3.5M6 9c0 7-3 7-3 9h14M10 21h4" /><path d="m3 3 18 18" /><path d="M18 14c.5 2.2 2 2.6 2 4h-3" /></>; break;
    case "waveform": shape = <><path d="M3 10v4M7 6v12M11 9v6M15 4v16M19 8v8M23 10v4" /></>; break;
    case "pencilSparkle": shape = <><path d="m14 6 4 4M4 20l4.4-.9L19 8.5a2.1 2.1 0 0 0-3-3L5.4 16.1 4 20Z" /><path d="m19 14 .7 1.8L21.5 16.5l-1.8.7L19 19l-.7-1.8-1.8-.7 1.8-.7L19 14Z" /></>; break;
    case "copy": shape = <><rect x="8" y="8" width="12" height="13" rx="2" /><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h3" /></>; break;
    case "refresh": shape = <><path d="M20 7v5h-5M4 17v-5h5" /><path d="M5.5 9A7 7 0 0 1 18 6.5L20 12M4 12l2 5.5A7 7 0 0 0 18.5 15" /></>; break;
    case "play": shape = <path d="M8 5v14l11-7z" fill="currentColor" stroke="none" />; break;
    case "pause": shape = <><path d="M8 5v14M16 5v14" strokeWidth="3" /></>; break;
    case "reply": shape = <><path d="m9 8-5 4 5 4" /><path d="M4 12h9a7 7 0 0 1 7 7v1" /></>; break;
    case "check": shape = <path d="m5 12 4 4L19 6" />; break;
    case "archive": shape = <><path d="M4 7h16v13H4zM3 4h18v3H3z" /><path d="M9 11h6" /></>; break;
    case "calendar": shape = <><rect x="4" y="5" width="16" height="16" rx="2" /><path d="M8 3v4M16 3v4M4 10h16M8 14h2M14 14h2M8 17h2" /></>; break;
    case "microphone": shape = <><rect x="9" y="3" width="6" height="12" rx="3" /><path d="M5 11a7 7 0 0 0 14 0M12 18v3M9 21h6" /></>; break;
    case "moon": shape = <path d="M20.5 15.5A8.5 8.5 0 0 1 8.5 3.5 8.6 8.6 0 1 0 20.5 15.5Z" />; break;
    case "sun": shape = <><circle cx="12" cy="12" r="4" /><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4M2 12h2m16 0h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4" /></>; break;
    case "arrowLeft": shape = <><path d="m14 5-7 7 7 7M7 12h13" /></>; break;
    case "arrowRight": shape = <><path d="m10 5 7 7-7 7M17 12H4" /></>; break;
  }

  return <svg aria-hidden="true" className={className} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" focusable="false">{shape}</svg>;
}

export default function InboxPage() {
  const [theme, setTheme] = useState<"holiday" | "obsidian">("obsidian");
  const [themeReady, setThemeReady] = useState(false);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [forwardingConfirmationStatuses, setForwardingConfirmationStatuses] = useState<
    Record<string, Record<string, ForwardingConfirmationStatus>>
  >({});
  const [guestSessionReady, setGuestSessionReady] = useState(false);
  const [inboundEmailDomain, setInboundEmailDomain] = useState(DEFAULT_INBOUND_EMAIL_DOMAIN);
  const [addressCopied, setAddressCopied] = useState(false);
  const [setupModalOpen, setSetupModalOpen] = useState(false);
  const [privacyFlowOpen, setPrivacyFlowOpen] = useState(false);
  const [autoBlurSensitive, setAutoBlurSensitive] = useState(false);
  const [revealedSensitiveEmailIds, setRevealedSensitiveEmailIds] = useState<string[]>([]);
  const [ttlNow, setTtlNow] = useState<number | null>(null);
  const [forwardingGuide, setForwardingGuide] = useState<ForwardingGuide>("gmail");
  const [sendingTestEmail, setSendingTestEmail] = useState(false);
  const [testEmailError, setTestEmailError] = useState("");
  const [briefingGreeting, setBriefingGreeting] = useState("Your daily briefing");
  const [clearConfirmationOpen, setClearConfirmationOpen] = useState(false);
  const [clearingInbox, setClearingInbox] = useState(false);
  const [privacyToast, setPrivacyToast] = useState("");
  const [undoDraftEmailId, setUndoDraftEmailId] = useState<string | null>(null);
  const [undoDraftToast, setUndoDraftToast] = useState(false);
  const [undoDraftExpiresAt, setUndoDraftExpiresAt] = useState<string | null>(null);
  const [emails, setEmails] = useState<EmailRecord[]>([]);
  const [counts, setCounts] = useState(EMPTY_COUNTS);
  const [soundEnabled, setSoundEnabled] = useState(false);
  const [flaggedActionId, setFlaggedActionId] = useState<string | null>(null);
  const [activeFilter, setActiveFilter] = useState<QueueFilter>("ALL");
  const [dashboardView, setDashboardView] = useState<"inbox" | "briefings" | "drafts">("inbox");
  const [searchQuery, setSearchQuery] = useState("");
  const [queueMode, setQueueMode] = useState<"priority" | "unread">("priority");
  const [skipNoise, setSkipNoise] = useState(true);
  const [languageMode, setLanguageMode] = useState<PlaybackLanguage>("en-IN");
  const [voiceVibe, setVoiceVibe] = useState<VoiceVibe>("executive");
  const [voiceVibeReady, setVoiceVibeReady] = useState(false);
  const [doneEmailIds, setDoneEmailIds] = useState<string[]>([]);
  const [archivedEmailIds, setArchivedEmailIds] = useState<string[]>([]);
  const [focusMode, setFocusMode] = useState(false);
  const [activePlaybackTurn, setActivePlaybackTurn] = useState<ActivePlaybackTurn>({
    sequence: 0,
    emailId: null,
    phase: "idle",
  });
  const [briefingQueueIds, setBriefingQueueIds] = useState<string[]>([]);
  const [briefingClearedIds, setBriefingClearedIds] = useState<string[]>([]);
  const [briefingActive, setBriefingActive] = useState(false);
  const [briefingCheckpoint, setBriefingCheckpoint] = useState<BriefingCheckpoint>("idle");
  const [inboxZero, setInboxZero] = useState(false);
  const [courierDropQueue, setCourierDropQueue] = useState<string[]>([]);
  const [courierDropFlight, setCourierDropFlight] = useState<CourierDropFlight | null>(null);
  const [courierPendingPickups, setCourierPendingPickups] = useState<CourierPickup[]>([]);
  const [courierWalker, setCourierWalker] = useState<CourierWalker | null>(null);
  const [courierHiddenEmailIds, setCourierHiddenEmailIds] = useState<string[]>([]);
  const [courierCatching, setCourierCatching] = useState(false);
  const [courierLandingCount, setCourierLandingCount] = useState(0);
  const [courierLandedEmailId, setCourierLandedEmailId] = useState<string | null>(null);
  const [reducedMotion, setReducedMotion] = useState(false);
  const [playbackProgress, setPlaybackProgress] = useState(0);
  const [playbackSpeed, setPlaybackSpeed] = useState<(typeof PLAYBACK_SPEEDS)[number]>(1);
  const [queueLoading, setQueueLoading] = useState(true);
  const [wakingServer, setWakingServer] = useState(false);
  const [voiceBusy, setVoiceBusy] = useState(false);
  const [browserSpeechBusy, setBrowserSpeechBusy] = useState(false);
  const [recording, setRecording] = useState(false);
  const [wakeVADRecording, setWakeVADRecording] = useState(false);
  const [wakeVADBusy, setWakeVADBusy] = useState(false);
  const [wakeWordEnabled, setWakeWordEnabled] = useState(false);
  const [wakeWordSupported, setWakeWordSupported] = useState<boolean | null>(null);
  const [wakeWordPhase, setWakeWordPhase] = useState<"wake" | "command" | "paused">("wake");
  const [wakeWordStatus, setWakeWordStatus] = useState<WakeWordStatus>("idle");
  const [wakeWordError, setWakeWordError] = useState("");
  const [wakeWordNotice, setWakeWordNotice] = useState("");
  const [wakeMicMuted, setWakeMicMuted] = useState(false);
  const [lastSaarasTranscript, setLastSaarasTranscript] = useState("");
  const [error, setError] = useState("");
  const [voiceResult, setVoiceResult] = useState<VoiceResponse | null>(null);
  const [translations, setTranslations] = useState<Record<string, TranslationResult>>({});
  const [targetLanguages, setTargetLanguages] = useState<Record<string, string>>({});
  const [translatingIds, setTranslatingIds] = useState<Record<string, boolean>>({});
  const [replyLanguages, setReplyLanguages] = useState<Record<string, string>>({});
  const [dictatingIds, setDictatingIds] = useState<Record<string, boolean>>({});
  const [replyTexts, setReplyTexts] = useState<Record<string, string>>({});
  const [replyRecordingId, setReplyRecordingId] = useState<string | null>(null);
  const [replyModalEmailId, setReplyModalEmailId] = useState<string | null>(null);
  const [replyDrafts, setReplyDrafts] = useState<Record<string, ReplyDraftResponse>>({});
  const [pendingDraft, setPendingDraft] = useState<PendingVoiceDraft | null>(null);
  const [draftLanguages, setDraftLanguages] = useState<Record<string, string>>({});
  const [draftingReply, setDraftingReply] = useState(false);
  const [replyError, setReplyError] = useState("");
  const [replyCopiedEmailId, setReplyCopiedEmailId] = useState<string | null>(null);
  const [confirmationCodeCopied, setConfirmationCodeCopied] = useState(false);
  const [quickActionCopiedId, setQuickActionCopiedId] = useState<string | null>(null);
  const [playbackSpeedReady, setPlaybackSpeedReady] = useState(false);
  const recorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const chunksRef = useRef<Blob[]>([]);
  const replyRecorderRef = useRef<MediaRecorder | null>(null);
  const replyStreamRef = useRef<MediaStream | null>(null);
  const replyChunksRef = useRef<Blob[]>([]);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const voiceAudioPlayerRef = useRef<HTMLAudioElement | null>(null);
  const audioUrlRef = useRef<string | null>(null);
  const audioEmailIdRef = useRef<string | null>(null);
  const cueAudioCacheRef = useRef(new Map<string, Blob>());
  const cueAudioPromisesRef = useRef(new Map<string, Promise<Blob>>());
  const cueAudioRef = useRef<HTMLAudioElement | null>(null);
  const cueAudioUrlRef = useRef<string | null>(null);
  const cueAudioFinishRef = useRef<((updateState?: boolean) => void) | null>(null);
  const accessTokenRef = useRef<string | null>(null);
  const pollingFailuresRef = useRef(0);
  const audioRequestIdRef = useRef(0);
  const audioOutputGenerationRef = useRef(0);
  const voiceSpeechFinishRef = useRef<(() => void) | null>(null);
  const voiceActivityForQueueRef = useRef(false);
  const pendingDraftRef = useRef<PendingVoiceDraft | null>(null);
  const playbackTurnSequenceRef = useRef(0);
  const activePlaybackTurnRef = useRef(activePlaybackTurn);
  const audioRequestControllerRef = useRef<AbortController | null>(null);
  const cueAudioRequestControllerRef = useRef<AbortController | null>(null);
  const voiceTurnIdRef = useRef(0);
  const voiceCommandControllerRef = useRef<AbortController | null>(null);
  const voiceSttControllerRef = useRef<AbortController | null>(null);
  const replyDictationRequestIdRef = useRef(0);
  const voiceTranscriptTimeoutRef = useRef<number | null>(null);
  const voiceOrbRef = useRef<HTMLDivElement | null>(null);
  const audioContextRef = useRef<AudioContext | null>(null);
  const analyserRef = useRef<AnalyserNode | null>(null);
  const audioSourceRef = useRef<MediaElementAudioSourceNode | null>(null);
  const audioSourceElementRef = useRef<HTMLAudioElement | null>(null);
  const analyserFrameRef = useRef<number | null>(null);
  const wakeWordCommandTimeoutRef = useRef<number | null>(null);
  const wakeCommandRetryUsedRef = useRef(false);
  const wakeVADChimeUntilRef = useRef(0);
  const wakeWordEnabledRef = useRef(false);
  const wakeWordPhaseRef = useRef(wakeWordPhase);
  const wakeWordListenerPausedRef = useRef(false);
  const wakeVADRecordingRef = useRef(false);
  const wakeVADBusyRef = useRef(false);
  const wakeVADSetupRef = useRef(false);
  const wakeVADAudioContextRef = useRef<AudioContext | null>(null);
  const languageModeRef = useRef(languageMode);
  const voiceVibeRef = useRef(voiceVibe);
  const previousVoiceVibeRef = useRef<VoiceVibe>("executive");
  const activePlaybackKindRef = useRef<"summary" | "full">("summary");
  const sessionIdRef = useRef(sessionId);
  const wakeWordInstructionRef = useRef<(transcript: string, turnId: number) => Promise<void>>(async () => undefined);
  const wakeWordGreetingRef = useRef<() => void>(() => undefined);
  const soundEnabledRef = useRef(false);
  const knownEmailIdsRef = useRef<Set<string> | null>(null);
  const courierQueuedIdsRef = useRef(new Set<string>());
  const holidayCourierRef = useRef<HTMLDivElement | null>(null);
  const courierCatchTimeoutRef = useRef<number | null>(null);
  const emailCardRefs = useRef<Record<string, HTMLElement | null>>({});
  const briefingQueueIdsRef = useRef<string[]>([]);
  const briefingClearedIdsRef = useRef<Set<string>>(new Set());
  const briefingActiveRef = useRef(false);
  const briefingCheckpointRef = useRef<BriefingCheckpoint>("idle");
  const briefingAdvanceTimeoutRef = useRef<number | null>(null);
  const briefingRunIdRef = useRef(0);
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const emailsRef = useRef<EmailRecord[]>([]);
  const playEmailRef = useRef<(email: EmailRecord, position?: BriefingPosition) => Promise<void>>(
    () => Promise.resolve(),
  );
  const stopBriefingPlaybackRef = useRef<() => void>(() => undefined);
  const slowWakeupRequestsRef = useRef(0);
  const queueRequestVersionRef = useRef(0);
  const queueRequestInFlightRef = useRef<Promise<void> | null>(null);
  const queueRequestControllerRef = useRef<AbortController | null>(null);
  const queuePollingControllerRef = useRef<AbortController | null>(null);
  const themeRef = useRef(theme);
  const themeReadyRef = useRef(themeReady);

  const authorizedFetch = useCallback((input: RequestInfo | URL, init: RequestInit = {}) => {
    const headers = new Headers(init.headers);
    if (accessTokenRef.current) headers.set("Authorization", `Bearer ${accessTokenRef.current}`);
    return fetchWithReadRetries(input, { ...init, headers });
  }, []);

  function updatePendingDraft(nextDraft: PendingVoiceDraft | null) {
    pendingDraftRef.current = nextDraft;
    setPendingDraft(nextDraft);
  }

  async function trackedVoiceFetch(
    input: RequestInfo | URL,
    init: RequestInit,
    stage: "stt" | "agent" | "tts" | "dictate" | "cue" | "speech",
    turnId: number,
    locale: string,
  ): Promise<Response> {
    const requestId = createVoiceRequestId();
    const headers = new Headers(init.headers);
    headers.set("X-Voice-Request-Id", requestId);
    headers.set("X-Voice-Turn-Id", String(turnId));
    headers.set("X-Voice-Language", locale);
    headers.set("X-Voice-Stage", stage);
    const startedAt = performance.now();
    console.info("[voice] request start", { requestId, turnId, stage, locale });
    try {
      const response = await authorizedFetch(input, { ...init, headers });
      console.info("[voice] request complete", {
        requestId: response.headers.get("X-Voice-Request-Id") ?? requestId,
        turnId,
        stage,
        locale,
        status: response.status,
        elapsedMs: Math.round(performance.now() - startedAt),
      });
      return response;
    } catch (requestError) {
      console.warn("[voice] request failed", {
        requestId,
        turnId,
        stage,
        locale,
        elapsedMs: Math.round(performance.now() - startedAt),
        error: requestError instanceof Error ? requestError.name : "unknown",
      });
      throw requestError;
    }
  }

  const clearVoiceUnavailableNotice = useCallback(() => {
    setWakeWordNotice((notice) => isVoiceUnavailableNotice(notice) ? "" : notice);
    setError((currentError) => isVoiceUnavailableNotice(currentError) ? "" : currentError);
  }, []);

  function clearVoiceTranscript() {
    if (voiceTranscriptTimeoutRef.current !== null) {
      window.clearTimeout(voiceTranscriptTimeoutRef.current);
      voiceTranscriptTimeoutRef.current = null;
    }
    setLastSaarasTranscript("");
    setVoiceResult(null);
  }

  function scheduleVoiceTranscriptClear(turnId: number) {
    if (voiceTranscriptTimeoutRef.current !== null) {
      window.clearTimeout(voiceTranscriptTimeoutRef.current);
    }
    voiceTranscriptTimeoutRef.current = window.setTimeout(() => {
      voiceTranscriptTimeoutRef.current = null;
      if (turnId !== voiceTurnIdRef.current) return;
      setLastSaarasTranscript("");
      setVoiceResult(null);
    }, 8000);
  }

  async function loadBulbulCue(
    cueId: BulbulCueId,
    language: PlaybackLanguage = languageModeRef.current,
    externalSignal?: AbortSignal,
  ): Promise<Blob> {
    const cueVibe = voiceVibeRef.current;
    const cuePriority = activeEmail?.bucket ?? "FYI";
    const cacheKey = `${cueId}:${language}:${cueVibe}:${cuePriority}`;
    const cached = cueAudioCacheRef.current.get(cacheKey);
    if (cached) {
      clearVoiceUnavailableNotice();
      return cached;
    }
    const inFlight = cueAudioPromisesRef.current.get(cacheKey);
    if (inFlight) {
      const blob = await inFlight;
      clearVoiceUnavailableNotice();
      return blob;
    }

    const request = (async () => {
      const query = new URLSearchParams({
        lang: language,
        voice_vibe: cueVibe,
        priority: cuePriority,
      });
      return withRequestTimeout(
        VOICE_REQUEST_TIMEOUT_MS,
        async (signal) => {
          const response = await trackedVoiceFetch(
            `${API_BASE}/voice/cue/${encodeURIComponent(cueId)}?${query.toString()}`,
            { cache: "force-cache", signal },
            "cue",
            voiceTurnIdRef.current,
            language,
          );
          if (!response.ok) throw await voiceResponseError(response);
          const blob = await response.blob();
          if (!blob.size) throw new Error("Bulbul returned an empty cue");
          return blob;
        },
        externalSignal,
      );
    })();
    cueAudioPromisesRef.current.set(cacheKey, request);
    try {
      const blob = await request;
      cueAudioCacheRef.current.set(cacheKey, blob);
      clearVoiceUnavailableNotice();
      return blob;
    } finally {
      if (cueAudioPromisesRef.current.get(cacheKey) === request) {
        cueAudioPromisesRef.current.delete(cacheKey);
      }
    }
  }

  emailsRef.current = emails;
  themeRef.current = theme;
  themeReadyRef.current = themeReady;
  activePlaybackTurnRef.current = activePlaybackTurn;

  const currentEmailId = activePlaybackTurn.emailId;
  const isPlaying = activePlaybackTurn.phase === "speaking";
  const speechBusy = activePlaybackTurn.phase === "thinking";
  voiceActivityForQueueRef.current = briefingActive || briefingCheckpoint === "awaiting-command"
    || voiceBusy || browserSpeechBusy || recording || wakeVADRecording || wakeVADBusy
    || isPlaying || speechBusy || replyRecordingId !== null || Object.values(dictatingIds).some(Boolean);

  function setCurrentEmailId(emailId: string | null, phase: PlaybackPhase = "idle"): number {
    const nextTurn = { sequence: ++playbackTurnSequenceRef.current, emailId, phase };
    activePlaybackTurnRef.current = nextTurn;
    setActivePlaybackTurn(nextTurn);
    setVoiceResult((current) => current ? { ...current, current_email_id: emailId } : current);
    return nextTurn.sequence;
  }

  function setPlaybackPhase(turnId: number, phase: PlaybackPhase) {
    if (activePlaybackTurnRef.current.sequence !== turnId) return;
    const nextTurn = { ...activePlaybackTurnRef.current, phase };
    activePlaybackTurnRef.current = nextTurn;
    setActivePlaybackTurn(nextTurn);
  }

  const forwardingConfirmation = useMemo(() => {
    const confirmation = getForwardingConfirmation(emails);
    if (!confirmation || !sessionId) return confirmation;
    return forwardingConfirmationStatuses[sessionId]?.[confirmation.email.id] ? null : confirmation;
  }, [emails, forwardingConfirmationStatuses, sessionId]);
  const activeEmail = emails.find((email) => email.id === currentEmailId) ?? null;
  const spokenLanguage = getVoiceOutputLanguage(languageMode, voiceVibe);
  const activePlaybackRate = getEffectivePlaybackRate(playbackSpeed);
  const focusEmail = activeEmail ?? emails[0] ?? null;
  const focusTranslation = getMatchingTranslation(translations, focusEmail?.id, spokenLanguage, voiceVibe);
  const replyModalEmail = emails.find((email) => email.id === replyModalEmailId) ?? null;
  const filteredEmails = useMemo(
    () => activeFilter === "ALL" ? emails : emails.filter((email) => email.bucket === activeFilter),
    [activeFilter, emails],
  );
  const visibleFilteredEmails = useMemo(
    () => filteredEmails.filter((email) => !courierHiddenEmailIds.includes(email.id)),
    [courierHiddenEmailIds, filteredEmails],
  );
  const readyBriefingEmails = useMemo(
    () => emails
      .filter((email) => (!email.status || email.status === "ready") && (!skipNoise || email.bucket !== "NOISE"))
      .sort((left, right) => BUCKETS.indexOf(left.bucket) - BUCKETS.indexOf(right.bucket)
        || left.queue_rank - right.queue_rank),
    [emails, skipNoise],
  );
  const readyNoiseEmails = useMemo(
    () => emails.filter((email) => (!email.status || email.status === "ready") && email.bucket === "NOISE"),
    [emails],
  );
  const hasBriefingItems = readyBriefingEmails.length > 0 || (skipNoise && readyNoiseEmails.length > 0);
  const briefingDurationSeconds = readyBriefingEmails.length * 12;
  const briefingMetricFilters = [
    { bucket: "URGENT", label: "Urgent", tone: "urgent" },
    { bucket: "UNCERTAIN", label: "Needs Review", tone: "uncertain" },
    { bucket: "FYI", label: "FYI", tone: "fyi" },
    { bucket: "NOISE", label: "Noise Filtered", tone: "noise" },
  ] as const;
  const courierUnreadCount = inboxZero ? 0 : emails.filter((email) =>
    !briefingClearedIds.includes(email.id) && !courierHiddenEmailIds.includes(email.id),
  ).length;
  const readingWordCount = readyBriefingEmails.reduce((wordCount, email) => {
    const sourceText = email.body_clean?.trim() || `${email.subject} ${email.summary}`;
    return wordCount + sourceText.split(/\s+/).filter(Boolean).length;
  }, 0);
  const estimatedReadingSeconds = Math.ceil((readingWordCount / 200) * 60);
  const estimatedTimeSavedSeconds = Math.max(0, estimatedReadingSeconds - briefingDurationSeconds);
  const briefingNextEmail = briefingActive
    ? readyBriefingEmails.find((email) => briefingQueueIds.includes(email.id)
      && email.id !== currentEmailId
      && !briefingClearedIds.includes(email.id)) ?? null
    : null;
  const activeLanguageTranslation = getMatchingTranslation(translations, activeEmail?.id, spokenLanguage, voiceVibe);
  const currentCaption = activeEmail
    ? [
        activeLanguageTranslation?.summary ?? activeEmail.summary,
      ].filter(Boolean).join(" ")
    : "";
  const turnTakingState: "Idle" | "Speaking" | "Listening" | "Thinking" = recording || wakeVADRecording
    || (briefingActive && briefingCheckpoint === "awaiting-command" && !voiceBusy && !wakeVADBusy && !speechBusy && !browserSpeechBusy)
    ? "Listening"
    : voiceBusy || wakeVADBusy || speechBusy || draftingReply || Object.values(dictatingIds).some(Boolean) || Object.values(translatingIds).some(Boolean)
      ? "Thinking"
      : isPlaying || browserSpeechBusy ? "Speaking" : "Idle";
  const wakeWordListenerPaused = isPlaying || speechBusy || recording || voiceBusy
    || browserSpeechBusy || wakeVADBusy || replyRecordingId !== null || wakeWordPhase === "paused";
  const wakeVoiceStatusLabel = wakeWordSupported === false
    ? "Mic unavailable"
    : wakeWordEnabled && wakeMicMuted
      ? "Mic muted"
      : wakeVADRecording
        ? "Recording..."
        : wakeWordStatus === "transcribing" || wakeVADBusy
          ? "Transcribing..."
          : wakeWordStatus === "thinking" || voiceBusy
            ? "Thinking..."
            : wakeWordStatus === "acknowledging" || wakeWordStatus === "speaking" || browserSpeechBusy || isPlaying
              ? "Speaking..."
              : wakeWordEnabled
                ? wakeWordPhase === "command" ? "Listening for command" : "Listening for Hey Mailbox"
                : "Idle";
  const wakeVoiceAnimation = wakeVADRecording
    ? "is-recording"
    : ["transcribing", "thinking", "speaking", "acknowledging"].includes(wakeWordStatus)
      || wakeVADBusy || voiceBusy || browserSpeechBusy || isPlaying
      || (briefingActive && briefingCheckpoint === "awaiting-command")
      ? "is-processing"
      : "is-idle";
  wakeWordEnabledRef.current = wakeWordEnabled;
  wakeWordPhaseRef.current = wakeWordPhase;
  wakeWordListenerPausedRef.current = wakeWordListenerPaused;
  wakeVADRecordingRef.current = wakeVADRecording;
  wakeVADBusyRef.current = wakeVADBusy;
  languageModeRef.current = languageMode;
  voiceVibeRef.current = voiceVibe;
  sessionIdRef.current = sessionId;
  const voiceAuraState = turnTakingState.toLowerCase();
  const courierState = inboxZero
    ? "complete"
    : recording || wakeVADRecording
      ? "listening"
      : voiceBusy || wakeVADBusy || speechBusy || draftingReply
        ? "thinking"
        : isPlaying || browserSpeechBusy
          ? "speaking"
          : emails.some((email) => email.status === "processing") ? "processing" : voiceAuraState;
  const activeQueuePosition = emails.findIndex((email) => email.id === currentEmailId) + 1;
  const briefingCtaLabel = inboxZero
    ? `Replay Briefing · ${readyBriefingEmails.length} emails · ~${formatDuration(briefingDurationSeconds)}`
    : briefingActive
      ? speechBusy
        ? "Preparing your briefing…"
        : isPlaying ? "Pause briefing" : "Resume briefing"
      : `Start Briefing · ${readyBriefingEmails.length} ${readyBriefingEmails.length === 1 ? "email" : "emails"} · ~${formatDuration(briefingDurationSeconds)}`;
  const briefingCtaDisabled = !hasBriefingItems || (briefingActive && speechBusy);
  const momentumTotal = briefingQueueIds.length || readyBriefingEmails.length;
  const unreadCount = emails.filter((email) => !doneEmailIds.includes(email.id)).length;
  const filteredDashboardEmails = useMemo(() => {
    const query = searchQuery.trim().toLocaleLowerCase();
    return emails
      .filter((email) => activeFilter === "ALL" || email.bucket === activeFilter)
      .filter((email) => !archivedEmailIds.includes(email.id))
      .filter((email) => queueMode !== "unread" || !doneEmailIds.includes(email.id))
      .filter((email) => !query || `${email.sender} ${email.subject} ${email.summary}`.toLocaleLowerCase().includes(query))
      .sort((left, right) => BUCKETS.indexOf(left.bucket) - BUCKETS.indexOf(right.bucket)
        || left.queue_rank - right.queue_rank);
  }, [activeFilter, archivedEmailIds, doneEmailIds, emails, queueMode, searchQuery]);
  const draftedEmails = useMemo(
    () => emails.filter((email) => Boolean(replyDrafts[email.id]) && !archivedEmailIds.includes(email.id)),
    [archivedEmailIds, emails, replyDrafts],
  );

  const playInterfaceChime = useCallback((kind: "arrival" | "start" | "stop") => {
    if (!soundEnabledRef.current || typeof window === "undefined") return;
    try {
      let context = audioContextRef.current;
      if (!context) {
        if (!window.AudioContext) return;
        context = new window.AudioContext();
        audioContextRef.current = context;
      }

      const playTone = () => {
        if (context?.state !== "running") return;
        const oscillator = context.createOscillator();
        const gain = context.createGain();
        const now = context.currentTime;
        const frequency = kind === "arrival" ? 880 : kind === "start" ? 660 : 440;
        oscillator.type = "sine";
        oscillator.frequency.setValueAtTime(frequency, now);
        gain.gain.setValueAtTime(0.0001, now);
        gain.gain.exponentialRampToValueAtTime(0.018, now + 0.018);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.13);
        oscillator.connect(gain);
        gain.connect(context.destination);
        oscillator.start(now);
        oscillator.stop(now + 0.14);
      };

      if (context.state === "suspended") void context.resume().then(playTone).catch(() => undefined);
      else playTone();
    } catch {
      // Audio cues are optional; keep inbox controls working if Web Audio is unavailable.
    }
  }, []);

  const toggleInterfaceSounds = useCallback(() => {
    const enabled = !soundEnabledRef.current;
    soundEnabledRef.current = enabled;
    setSoundEnabled(enabled);
    if (enabled) playInterfaceChime("start");
  }, [playInterfaceChime]);

  const playWakeWordChime = useCallback(() => {
    if (typeof window === "undefined" || !window.AudioContext) return;
    try {
      let context = wakeVADAudioContextRef.current ?? audioContextRef.current;
      if (!context) {
        context = new window.AudioContext();
        wakeVADAudioContextRef.current = context;
      } else if (context.state === "closed") {
        context = new window.AudioContext();
        wakeVADAudioContextRef.current = context;
      }
      const playTone = () => {
        if (context?.state !== "running") return;
        wakeVADChimeUntilRef.current = performance.now() + 240;
        const oscillator = context.createOscillator();
        const gain = context.createGain();
        const now = context.currentTime;
        oscillator.type = "sine";
        oscillator.frequency.setValueAtTime(880, now);
        gain.gain.setValueAtTime(0.0001, now);
        gain.gain.exponentialRampToValueAtTime(0.008, now + 0.008);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.08);
        oscillator.connect(gain);
        gain.connect(context.destination);
        oscillator.start(now);
        oscillator.stop(now + 0.08);
      };
      if (context.state === "suspended") void context.resume().then(playTone).catch(() => undefined);
      else playTone();
      wakeVADChimeUntilRef.current = performance.now() + 240;
    } catch {
      // The wake listener remains useful when browser audio cues are unavailable.
    }
  }, []);

  async function prepareAudioContextForPlayback() {
    try {
      let context = audioContextRef.current;
      if (!context && window.AudioContext) {
        context = new window.AudioContext();
        audioContextRef.current = context;
      }
      if (context?.state === "suspended") await context.resume().catch(() => undefined);
    } catch {
      // The audio element remains usable without an analyser context.
    }
  }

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

  const enqueueCourierDrops = useCallback((emailIds: string[]) => {
    const newIds = emailIds.filter((emailId) => !courierQueuedIdsRef.current.has(emailId));
    if (newIds.length === 0) return;

    newIds.forEach((emailId) => courierQueuedIdsRef.current.add(emailId));
    setCourierHiddenEmailIds((current) => Array.from(new Set([...current, ...newIds])));
    setCourierDropQueue((current) => [...current, ...newIds]);
  }, []);

  const refreshQueue = useCallback(async (showWakeupStatus = false, silent = false, background = false) => {
    if (!sessionId) return;
    if (background && (voiceActivityForQueueRef.current
      || briefingActiveRef.current
      || briefingCheckpointRef.current === "awaiting-command"
      || audioRequestControllerRef.current !== null
      || cueAudioRequestControllerRef.current !== null
      || voiceCommandControllerRef.current !== null
      || voiceSttControllerRef.current !== null
      || wakeVADRecordingRef.current
      || wakeVADBusyRef.current
      || recorderRef.current?.state === "recording"
      || replyRecorderRef.current?.state === "recording")) return;
    if (queueRequestInFlightRef.current) return queueRequestInFlightRef.current;

    const requestVersion = ++queueRequestVersionRef.current;
    const controller = new AbortController();
    queueRequestControllerRef.current = controller;
    if (background) queuePollingControllerRef.current = controller;
    if (!silent) setQueueLoading(true);
    const request = (async () => {
      try {
        const loadQueue = async () => {
          const response = await authorizedFetch(
            `${API_BASE}/inbox/queue?session_id=${encodeURIComponent(sessionId)}`,
            { cache: "no-store", signal: controller.signal },
          );
          if (!response.ok) throw new Error(await responseError(response));
          const payload = (await response.json()) as QueueResponse;
          if (requestVersion !== queueRequestVersionRef.current) return;
          clearVoiceUnavailableNotice();
          setInboundEmailDomain(payload.inbound_email_domain || DEFAULT_INBOUND_EMAIL_DOMAIN);
          const storedConfirmationStatuses: Record<string, ForwardingConfirmationStatus> = {};
          const queueEmails = BUCKETS.flatMap((bucket) => payload.groups?.[bucket] ?? [])
            .map((email) => {
              if (!isForwardingConfirmationEmail(email)) return email;
              const status = readForwardingConfirmationStatus(sessionId, email.id);
              if (status) storedConfirmationStatuses[email.id] = status;
              return status === "confirmed" && email.bucket === "URGENT"
                ? { ...email, bucket: "FYI" as const }
                : email;
            });
          setForwardingConfirmationStatuses((current) => ({
            ...current,
            [sessionId]: { ...current[sessionId], ...storedConfirmationStatuses },
          }));
          const grouped = Object.fromEntries(
            BUCKETS.map((bucket) => [bucket, queueEmails.filter((email) => email.bucket === bucket)]),
          ) as Record<Bucket, EmailRecord[]>;
          const nextEmails = BUCKETS.flatMap((bucket) => grouped[bucket]);
          const nextIds = new Set(nextEmails.map((email) => email.id));
          const knownIds = knownEmailIdsRef.current;
          const newEmailIds = knownIds === null
            ? [...nextEmails]
              .filter((email) => email.status !== "failed")
              .sort((left, right) => {
                const leftReceived = Date.parse(left.received_at ?? "");
                const rightReceived = Date.parse(right.received_at ?? "");
                return (Number.isFinite(rightReceived) ? rightReceived : 0)
                  - (Number.isFinite(leftReceived) ? leftReceived : 0);
              })
              .slice(0, 3)
              .map((email) => email.id)
            : nextEmails.filter((email) => !knownIds.has(email.id)).map((email) => email.id);
          const hasNewEmails = knownIds !== null && newEmailIds.length > 0;
          const shouldAnimateArrivals = themeReadyRef.current
            && themeRef.current === "holiday"
            && !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
          if (shouldAnimateArrivals) enqueueCourierDrops(newEmailIds);
          if (hasNewEmails) {
            setInboxZero(false);
            if (!briefingActiveRef.current) {
              briefingQueueIdsRef.current = [];
              briefingClearedIdsRef.current = new Set();
              setBriefingQueueIds([]);
              setBriefingClearedIds([]);
            }
          }
          knownEmailIdsRef.current = nextIds;
          setEmails(nextEmails);
          setCounts(
            Object.fromEntries(BUCKETS.map((bucket) => [bucket, grouped[bucket].length])) as Record<Bucket, number>,
          );
          if (!silent) {
            if (activePlaybackTurnRef.current.phase === "idle" && !audioRef.current) {
              setCurrentEmailId(payload.cursor?.current_email_id ?? null);
            }
            setError("");
          }
        };
        if (showWakeupStatus) await showWakeupStatusOnSlowRequest(loadQueue);
        else await loadQueue();
      } finally {
        if (queueRequestControllerRef.current === controller) {
          queueRequestControllerRef.current = null;
          queueRequestInFlightRef.current = null;
        }
        if (queuePollingControllerRef.current === controller) queuePollingControllerRef.current = null;
        if (!silent && requestVersion === queueRequestVersionRef.current) setQueueLoading(false);
      }
    })();
    queueRequestInFlightRef.current = request;
    return request;
  }, [authorizedFetch, clearVoiceUnavailableNotice, enqueueCourierDrops, sessionId, showWakeupStatusOnSlowRequest]);

  async function clearInboxData() {
    if (!sessionId || clearingInbox) return;
    setClearingInbox(true);
    setError("");
    try {
      const response = await authorizedFetch(
        `${API_BASE}/inbox/clear?session_id=${encodeURIComponent(sessionId)}`,
        { method: "DELETE" },
      );
      if (!response.ok) throw new Error(await responseError(response));
      const result = (await response.json()) as { deleted_count: number };

      queueRequestVersionRef.current += 1;
      stopAudioOutput();
      voiceTurnIdRef.current += 1;
      voiceCommandControllerRef.current?.abort();
      voiceCommandControllerRef.current = null;
      voiceSttControllerRef.current?.abort();
      voiceSttControllerRef.current = null;
      replyDictationRequestIdRef.current += 1;
      if (briefingAdvanceTimeoutRef.current !== null) {
        window.clearTimeout(briefingAdvanceTimeoutRef.current);
        briefingAdvanceTimeoutRef.current = null;
      }
      briefingActiveRef.current = false;
      briefingQueueIdsRef.current = [];
      briefingClearedIdsRef.current = new Set();
      setCurrentEmailId(null);
      setBriefingQueueIds([]);
      setBriefingClearedIds([]);
      setBriefingActive(false);
      setInboxZero(false);
      setPlaybackProgress(0);
      setEmails([]);
      setCounts(EMPTY_COUNTS);
      setTranslations({});
      setTargetLanguages({});
      setReplyTexts({});
      setReplyDrafts({});
      updatePendingDraft(null);
      setReplyModalEmailId(null);
      setReplyError("");
      setReplyCopiedEmailId(null);
      setFlaggedActionId(null);
      clearVoiceTranscript();
      setActiveFilter("ALL");
      setDashboardView("inbox");
      setSearchQuery("");
      setQueueMode("priority");
      setDoneEmailIds([]);
      setArchivedEmailIds([]);
      setFocusMode(false);
      setClearConfirmationOpen(false);
      courierQueuedIdsRef.current.clear();
      setCourierDropQueue([]);
      setCourierDropFlight(null);
      setCourierPendingPickups([]);
      setCourierWalker(null);
      setCourierHiddenEmailIds([]);
      setCourierCatching(false);
      setCourierLandingCount(0);
      setCourierLandedEmailId(null);
      knownEmailIdsRef.current = new Set();
      setPrivacyToast(result.deleted_count > 0
        ? `${result.deleted_count} email${result.deleted_count === 1 ? "" : "s"} cleared.`
        : "Your inbox was already clear.");
    } catch (clearError) {
      setError(clearError instanceof Error ? clearError.message : "Could not clear this inbox.");
    } finally {
      setClearingInbox(false);
    }
  }

  useEffect(() => {
    if (!privacyToast) return;
    const timeout = window.setTimeout(() => setPrivacyToast(""), 2600);
    return () => window.clearTimeout(timeout);
  }, [privacyToast]);

  useEffect(() => {
    if (!undoDraftToast || !undoDraftExpiresAt) return;
    const remaining = Math.max(0, Date.parse(undoDraftExpiresAt) - Date.now());
    const timeout = window.setTimeout(() => {
      setUndoDraftToast(false);
      setUndoDraftEmailId(null);
    }, remaining);
    return () => window.clearTimeout(timeout);
  }, [undoDraftExpiresAt, undoDraftToast]);

  useEffect(() => {
    const savedTheme = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (savedTheme === "light" || savedTheme === "holiday") setTheme("holiday");
    else if (savedTheme === "dark" || savedTheme === "obsidian") setTheme("obsidian");
    setThemeReady(true);
  }, []);

  useEffect(() => {
    const savedSpeed = Number(window.localStorage.getItem(PLAYBACK_SPEED_STORAGE_KEY));
    if (PLAYBACK_SPEEDS.includes(savedSpeed as (typeof PLAYBACK_SPEEDS)[number])) {
      setPlaybackSpeed(savedSpeed as (typeof PLAYBACK_SPEEDS)[number]);
    }
    setPlaybackSpeedReady(true);
  }, []);

  useEffect(() => {
    const savedVoiceVibe = window.localStorage.getItem(VOICE_VIBE_STORAGE_KEY);
    if (savedVoiceVibe && isVoiceVibe(savedVoiceVibe)) setVoiceVibe(savedVoiceVibe);
    setVoiceVibeReady(true);
  }, []);

  useEffect(() => {
    setAutoBlurSensitive(window.localStorage.getItem(SENSITIVE_PREVIEW_STORAGE_KEY) === "true");
    setTtlNow(Date.now());
    const interval = window.setInterval(() => setTtlNow(Date.now()), 60_000);
    return () => window.clearInterval(interval);
  }, []);

  useEffect(() => {
    if (playbackSpeedReady) window.localStorage.setItem(PLAYBACK_SPEED_STORAGE_KEY, String(playbackSpeed));
  }, [playbackSpeed, playbackSpeedReady]);

  useEffect(() => {
    if (voiceVibeReady) window.localStorage.setItem(VOICE_VIBE_STORAGE_KEY, voiceVibe);
  }, [voiceVibe, voiceVibeReady]);

  useEffect(() => {
    if (!themeReady) return;
    document.documentElement.dataset.theme = theme === "obsidian" ? "dark" : "light";
  }, [theme, themeReady]);

  useEffect(() => {
    if (!themeReady) return;
    window.localStorage.setItem(THEME_STORAGE_KEY, theme === "obsidian" ? "dark" : "light");
  }, [theme, themeReady]);

  useEffect(() => {
    const preference = window.matchMedia("(prefers-reduced-motion: reduce)");
    const updatePreference = () => {
      setReducedMotion(preference.matches);
    };
    updatePreference();
    preference.addEventListener("change", updatePreference);
    return () => preference.removeEventListener("change", updatePreference);
  }, []);

  useEffect(() => {
    if (!wakeWordNotice) return;
    const timeout = window.setTimeout(() => setWakeWordNotice(""), 4200);
    return () => window.clearTimeout(timeout);
  }, [wakeWordNotice]);

  useEffect(() => {
    const supported = Boolean(typeof navigator.mediaDevices?.getUserMedia === "function"
      && typeof MediaRecorder !== "undefined"
      && "AudioContext" in window);
    setWakeWordSupported(supported);
  }, []);

  useEffect(() => {
    if (!wakeWordEnabled) {
      if (wakeWordCommandTimeoutRef.current !== null) {
        window.clearTimeout(wakeWordCommandTimeoutRef.current);
        wakeWordCommandTimeoutRef.current = null;
      }
      const context = wakeVADAudioContextRef.current;
      wakeVADAudioContextRef.current = null;
      if (context && context.state !== "closed") void context.close();
      setWakeWordPhase(briefingActiveRef.current && briefingCheckpointRef.current === "awaiting-command" ? "command" : "wake");
      setWakeWordStatus("idle");
      setWakeMicMuted(false);
      return;
    }

    if (typeof navigator.mediaDevices?.getUserMedia !== "function" || typeof MediaRecorder === "undefined" || !("AudioContext" in window)) {
      setWakeWordSupported(false);
      setWakeWordEnabled(false);
      setWakeWordPhase("paused");
      setWakeWordStatus("idle");
      setWakeWordNotice("Hands-free voice detection is not supported in this browser.");
      return;
    }
    if (wakeVADSetupRef.current) return;
    wakeVADSetupRef.current = true;

    let disposed = false;
    let stream: MediaStream | null = null;
    let context: AudioContext | null = null;
    let analyser: AnalyserNode | null = null;
    let animationFrame = 0;
    let recorder: MediaRecorder | null = null;
    let chunks: Blob[] = [];
    let recordingMode: "wake" | "command" | "barge" = "wake";
    let recordingStartedAt = 0;
    let lastVoiceAt = 0;
    let recordingDiscarded = false;
    let processingAudio = false;
    let levelLogged = false;
    let stopTimer: number | null = null;
    let requestController: AbortController | null = null;
    let updateMicrophoneMuteState: (() => void) | null = null;
    let peakRms = 0;
    let lastPeakLogAt = 0;
    let bargeCooldownUntil = 0;
    const samples = new Float32Array(2048);
    const wakeRmsThreshold = 0.025;
    const commandRmsThreshold = 0.008;
    const bargeRmsThreshold = 0.045;
    const minimumWakeClipBytes = 18_000;
    const minimumWakeClipDurationMs = 500;

    const setRecordingState = (active: boolean) => {
      if (!disposed) setWakeVADRecording(active);
    };

    const processRecording = async (blob: Blob, mode: "wake" | "command" | "barge", turnId: number) => {
      const restoreCommandCapture = () => {
        const checkpointAwaitingCommand = briefingActiveRef.current
          && briefingCheckpointRef.current === "awaiting-command";
        setWakeWordPhase(checkpointAwaitingCommand ? "command" : "wake");
        setWakeWordStatus(wakeWordEnabledRef.current ? "listening" : "idle");
      };
      try {
        if (!blob.size) {
          if (mode === "command" && !disposed) {
            restoreCommandCapture();
            setWakeWordNotice(VOICE_STATUS_COPY[languageModeRef.current].retry);
          }
          return;
        }
        const currentSessionId = sessionIdRef.current;
        if (!currentSessionId) {
          if (!disposed) {
            setWakeWordNotice("Your private inbox session is not ready yet.");
            if (mode === "command") {
              restoreCommandCapture();
            } else if (mode === "barge") {
              setWakeWordStatus("speaking");
            }
          }
          return;
        }

        if (!disposed && turnId === voiceTurnIdRef.current) setWakeWordStatus("transcribing");
        voiceSttControllerRef.current?.abort();
        requestController = new AbortController();
        voiceSttControllerRef.current = requestController;
        const file = new File([blob], `wake-command.${audioExtension(blob.type)}`, {
          type: blob.type || "audio/webm",
        });
        const form = new FormData();
        form.append("audio", file);
        form.append("language_code", languageModeRef.current);
        form.append("mode", "codemix");
        form.append("session_id", currentSessionId);
        const transcription = await withRequestTimeout(
          VOICE_REQUEST_TIMEOUT_MS,
          async (signal) => {
            const response = await trackedVoiceFetch(
              `${API_BASE}/voice/dictate`,
              { method: "POST", body: form, signal },
              "stt",
              turnId,
              languageModeRef.current,
            );
            if (!response.ok && response.status !== 422) {
              throw await voiceResponseError(response);
            }
            return {
              status: response.status,
              result: response.ok ? await response.json() as DictateResponse : { text: "" },
            };
          },
          requestController.signal,
        );
        if (turnId !== voiceTurnIdRef.current) return;
        if (transcription.status === 422) {
          if (mode === "wake") {
            console.debug("[wake-vad] discarded unrecognized wake clip");
            if (!disposed) {
              setWakeWordPhase("wake");
              setWakeWordStatus("listening");
              setWakeWordNotice("");
            }
            return;
          }
        }
        const transcript = typeof transcription.result.text === "string" ? transcription.result.text.trim() : "";
        console.log("[wake-saaras]", transcript);
        console.log("[wake-vad] transcript received", { mode, transcript });
        if (disposed || !wakeWordEnabledRef.current || turnId !== voiceTurnIdRef.current) return;
        clearVoiceUnavailableNotice();

        if (mode === "barge") {
          setLastSaarasTranscript(transcript || "Listening for a stop command");
          bargeCooldownUntil = performance.now() + 1200;
          if (isBargeInStopTranscript(transcript)) {
            console.log("[wake-vad] barge-in stop detected");
            stopBriefingPlaybackRef.current();
            void speakBrowserText(localizedSpeechFallback("Paused.", "रोक दिया।", languageModeRef.current), languageModeRef.current, false, false, true);
          } else {
            console.debug("[wake-vad] barge-in transcript ignored", transcript);
            setWakeWordStatus("speaking");
          }
          return;
        }

        if (mode === "wake") {
          if (!transcript) {
            console.debug("[wake-vad] discarded empty wake transcript");
            setWakeWordPhase("wake");
            setWakeWordStatus("listening");
            setWakeWordNotice("");
            return;
          }
          setLastSaarasTranscript(transcript);
          if (containsWakePhrase(transcript)) {
            console.log("[wake-vad] wake phrase matched");
            setWakeWordPhase("paused");
            wakeWordGreetingRef.current();
          } else {
            console.log("[wake-vad] wake phrase not matched");
            setWakeWordStatus("listening");
            scheduleVoiceTranscriptClear(turnId);
          }
          return;
        }

        if (!transcript) {
          setLastSaarasTranscript("Didn't catch that");
          setWakeWordNotice(VOICE_STATUS_COPY[languageModeRef.current].retry);
          if (!wakeCommandRetryUsedRef.current) {
            wakeCommandRetryUsedRef.current = true;
            setWakeWordPhase("paused");
            await speakBrowserText(
              VOICE_STATUS_COPY[languageModeRef.current].retry,
              languageModeRef.current,
            );
            if (!disposed && wakeWordEnabledRef.current && turnId === voiceTurnIdRef.current) {
              setWakeWordPhase("command");
              setWakeWordStatus("listening");
              const checkpointAwaitingCommand = briefingActiveRef.current
                && briefingCheckpointRef.current === "awaiting-command";
              if (!checkpointAwaitingCommand) {
                if (wakeWordCommandTimeoutRef.current !== null) {
                  window.clearTimeout(wakeWordCommandTimeoutRef.current);
                }
                wakeWordCommandTimeoutRef.current = window.setTimeout(() => {
                  wakeWordCommandTimeoutRef.current = null;
                  if (wakeVADRecordingRef.current || wakeVADBusyRef.current) return;
                  if (turnId !== voiceTurnIdRef.current) return;
                  setWakeWordPhase("wake");
                  setWakeWordStatus("listening");
                  setLastSaarasTranscript("");
                  setVoiceResult(null);
                }, 7000);
              }
            }
          } else {
            restoreCommandCapture();
            setWakeWordNotice(briefingActiveRef.current && briefingCheckpointRef.current === "awaiting-command"
              ? VOICE_STATUS_COPY[languageModeRef.current].retry
              : `${VOICE_STATUS_COPY[languageModeRef.current].retry} Say 'Hey Mailbox' to try again.`);
          }
          return;
        }
        setLastSaarasTranscript(transcript);
        if (wakeWordCommandTimeoutRef.current !== null) {
          window.clearTimeout(wakeWordCommandTimeoutRef.current);
          wakeWordCommandTimeoutRef.current = null;
        }
        setWakeWordPhase("paused");
        setWakeWordStatus("thinking");
        await wakeWordInstructionRef.current(transcript, turnId);
      } catch (transcriptionError) {
        if (!disposed && (!wakeWordEnabledRef.current || turnId !== voiceTurnIdRef.current)) return;
        if (!disposed && (transcriptionError as Error)?.name !== "AbortError") {
          console.error("[wake-vad] transcription failed", transcriptionError);
          setWakeWordNotice(localizedVoiceUnavailableMessage(languageModeRef.current, transcriptionError));
          if (mode === "barge") {
            setWakeWordStatus("speaking");
          } else {
            restoreCommandCapture();
          }
        }
      } finally {
        if (voiceSttControllerRef.current === requestController) voiceSttControllerRef.current = null;
        requestController = null;
        processingAudio = false;
        if (!disposed && turnId === voiceTurnIdRef.current) setWakeVADBusy(false);
      }
    };

    const stopRecording = (discard = false) => {
      if (!recorder || recorder.state !== "recording") return;
      recordingDiscarded ||= discard;
      processingAudio = !recordingDiscarded;
      if (stopTimer !== null) {
        window.clearTimeout(stopTimer);
        stopTimer = null;
      }
      setRecordingState(false);
      if (processingAudio) setWakeVADBusy(true);
      console.log("[wake-vad] recording stopped", { mode: recordingMode, discarded: recordingDiscarded });
      const chimeAfterStop = recordingMode === "command" && !recordingDiscarded;
      if (chimeAfterStop) {
        setWakeWordStatus("transcribing");
      }
      recorder.stop();
      if (chimeAfterStop) playWakeWordChime();
    };

    const startRecording = (mode: "wake" | "command" | "barge", now: number) => {
      if (!stream || recorder || processingAudio || disposed) return;
      try {
        const turnId = ++voiceTurnIdRef.current;
        voiceCommandControllerRef.current?.abort();
        voiceCommandControllerRef.current = null;
        voiceSttControllerRef.current?.abort();
        voiceSttControllerRef.current = null;
        setWakeWordNotice("");
        clearVoiceUnavailableNotice();
        clearVoiceTranscript();
        const mimeType = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"]
          .find((candidate) => MediaRecorder.isTypeSupported(candidate));
        recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
        chunks = [];
        recordingMode = mode;
        recordingStartedAt = now;
        lastVoiceAt = now;
        recordingDiscarded = false;
        levelLogged = false;
        const activeRecorder = recorder;
        activeRecorder.ondataavailable = (event: BlobEvent) => {
          if (event.data.size > 0) chunks.push(event.data);
        };
        activeRecorder.onstop = () => {
          const blob = new Blob(chunks, { type: activeRecorder.mimeType || "audio/webm" });
          if (recorder === activeRecorder) recorder = null;
          if (disposed || recordingDiscarded) {
            chunks = [];
            processingAudio = false;
            return;
          }
          const clipDurationMs = performance.now() - recordingStartedAt;
          if (
            mode === "wake"
            && (blob.size < minimumWakeClipBytes || clipDurationMs < minimumWakeClipDurationMs)
          ) {
            console.debug("[wake-vad] discarded short wake clip", {
              bytes: blob.size,
              duration_ms: Math.round(clipDurationMs),
            });
            chunks = [];
            processingAudio = false;
            setWakeVADBusy(false);
            setWakeWordPhase("wake");
            setWakeWordStatus("listening");
            setWakeWordNotice("");
            return;
          }
          console.log("[wake-vad] submitting audio to Saaras/Dictate", { mode, bytes: blob.size });
          void processRecording(blob, mode, turnId);
        };
        activeRecorder.start(250);
        setRecordingState(true);
        setWakeWordStatus("listening");
        const recordingThreshold = mode === "wake"
          ? wakeRmsThreshold
          : mode === "barge" ? bargeRmsThreshold : commandRmsThreshold;
        console.log("[wake-vad] recording started", { mode, threshold: recordingThreshold });
        if (mode === "command" && wakeWordCommandTimeoutRef.current !== null) {
          window.clearTimeout(wakeWordCommandTimeoutRef.current);
          wakeWordCommandTimeoutRef.current = null;
        }
        stopTimer = window.setTimeout(
          () => stopRecording(),
          mode === "wake" ? 3500 : mode === "barge" ? 2500 : 8000,
        );
      } catch (recordingError) {
        recorder = null;
        processingAudio = false;
        setRecordingState(false);
        if (!disposed) {
          console.error("[wake-vad] recorder failed", recordingError);
          setWakeWordNotice(recordingError instanceof Error ? recordingError.message : "Could not record microphone audio.");
        }
      }
    };

    const monitor = () => {
      if (disposed || !analyser) return;
      analyser.getFloatTimeDomainData(samples);
      let sumSquares = 0;
      for (const sample of samples) sumSquares += sample * sample;
      const rms = Math.sqrt(sumSquares / samples.length);
      const now = performance.now();
      const audioPlaying = Boolean(audioRef.current && !audioRef.current.paused && !audioRef.current.ended);
      const cuePlaying = Boolean(cueAudioRef.current && !cueAudioRef.current.paused && !cueAudioRef.current.ended);
      const outputPlaying = Boolean(audioPlaying || cuePlaying);
      const bargeMode = audioPlaying;
      const paused = (wakeWordListenerPausedRef.current && !bargeMode)
        || (outputPlaying && !bargeMode) || processingAudio
        || now < wakeVADChimeUntilRef.current;

      if (!wakeWordEnabledRef.current || paused) {
        if (recorder?.state === "recording") stopRecording(true);
        levelLogged = false;
        peakRms = 0;
        lastPeakLogAt = now;
        animationFrame = window.requestAnimationFrame(monitor);
        return;
      }

      if (wakeWordPhaseRef.current === "wake") {
        peakRms = Math.max(peakRms, rms);
        if (WAKE_VAD_DEBUG && now - lastPeakLogAt >= 5000) {
          console.debug("[wake-vad] peak rms:", peakRms.toFixed(4));
          peakRms = 0;
          lastPeakLogAt = now;
        }
      } else {
        peakRms = 0;
        lastPeakLogAt = now;
      }

      const activeRmsThreshold = bargeMode
        ? bargeRmsThreshold
        : wakeWordPhaseRef.current === "command" ? commandRmsThreshold : wakeRmsThreshold;
      if (rms >= activeRmsThreshold && !(bargeMode && now < bargeCooldownUntil)) {
        lastVoiceAt = now;
        if (!recorder && !processingAudio) {
          const mode = bargeMode
            ? "barge"
            : wakeWordPhaseRef.current === "command" ? "command" : "wake";
          console.log("[wake-vad] level detected", { rms: Number(rms.toFixed(3)), mode, threshold: activeRmsThreshold });
          startRecording(mode, now);
        } else if (!levelLogged) {
          console.log("[wake-vad] level detected", { rms: Number(rms.toFixed(3)), mode: recordingMode });
        }
        levelLogged = true;
      }

      if (recorder?.state === "recording") {
        const silenceLimit = recordingMode === "wake" ? 700 : recordingMode === "barge" ? 450 : 850;
        const maxDuration = recordingMode === "wake" ? 3500 : recordingMode === "barge" ? 2500 : 8000;
        const minimumSpeechElapsed = now - recordingStartedAt >= (recordingMode === "barge" ? 350 : 400);
        if ((minimumSpeechElapsed && now - lastVoiceAt >= silenceLimit) || now - recordingStartedAt >= maxDuration) {
          stopRecording();
          levelLogged = false;
        }
      }
      animationFrame = window.requestAnimationFrame(monitor);
    };

    const startMonitoring = async () => {
      try {
        console.log("[wake-vad] requesting microphone access");
        stream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        });
        if (disposed) {
          stream.getTracks().forEach((track) => track.stop());
          return;
        }
        const microphoneTracks = stream.getAudioTracks();
        updateMicrophoneMuteState = () => {
          if (!disposed) setWakeMicMuted(microphoneTracks.some((track) => track.muted));
        };
        microphoneTracks.forEach((track) => {
          track.addEventListener("mute", updateMicrophoneMuteState!);
          track.addEventListener("unmute", updateMicrophoneMuteState!);
        });
        updateMicrophoneMuteState();
        context = wakeVADAudioContextRef.current;
        if (!context || context.state === "closed") {
          context = new window.AudioContext();
          wakeVADAudioContextRef.current = context;
        }
        if (context.state === "suspended") await context.resume();
        const source = context.createMediaStreamSource(stream);
        analyser = context.createAnalyser();
        analyser.fftSize = samples.length;
        analyser.smoothingTimeConstant = 0.15;
        source.connect(analyser);
        setWakeWordSupported(true);
        setWakeWordError("");
        setWakeWordNotice("");
        setWakeWordPhase("wake");
        setWakeWordStatus("listening");
        peakRms = 0;
        lastPeakLogAt = performance.now();
        console.log("[wake-vad] microphone monitoring started", { threshold: wakeRmsThreshold });
        animationFrame = window.requestAnimationFrame(monitor);
      } catch (microphoneError) {
        if (disposed) return;
        console.error("[wake-vad] microphone setup failed", microphoneError);
        setWakeWordEnabled(false);
        setWakeWordPhase("paused");
        setWakeWordStatus("idle");
        setWakeWordError(microphoneError instanceof Error ? microphoneError.name : "microphone-error");
        setWakeWordNotice(microphoneError instanceof Error && microphoneError.name === "NotAllowedError"
          ? "Microphone permission was denied. Wake Word has been turned off."
          : "Could not start hands-free microphone monitoring.");
      }
    };

    void startMonitoring();
    return () => {
      disposed = true;
      if (animationFrame) window.cancelAnimationFrame(animationFrame);
      if (stopTimer !== null) window.clearTimeout(stopTimer);
      if (wakeWordCommandTimeoutRef.current !== null) {
        window.clearTimeout(wakeWordCommandTimeoutRef.current);
        wakeWordCommandTimeoutRef.current = null;
      }
      requestController?.abort();
      if (recorder?.state === "recording") {
        recorder.ondataavailable = null;
        recorder.onstop = null;
        try {
          recorder.stop();
        } catch {
          // Ignore an already stopped recorder during cleanup.
        }
      }
      if (updateMicrophoneMuteState) {
        stream?.getAudioTracks().forEach((track) => {
          track.removeEventListener("mute", updateMicrophoneMuteState!);
          track.removeEventListener("unmute", updateMicrophoneMuteState!);
        });
      }
      stream?.getTracks().forEach((track) => track.stop());
      const contextToClose = context ?? wakeVADAudioContextRef.current;
      if (contextToClose && contextToClose.state !== "closed") void contextToClose.close();
      if (wakeVADAudioContextRef.current === contextToClose) wakeVADAudioContextRef.current = null;
      wakeVADSetupRef.current = false;
      setWakeVADRecording(false);
      setWakeVADBusy(false);
      setWakeWordStatus(wakeWordEnabledRef.current ? "listening" : "idle");
      if (wakeWordEnabledRef.current) console.log("[wake-vad] microphone monitoring stopped");
    };
  }, [wakeWordEnabled, playWakeWordChime]);

  const activeCourierDropId = courierDropQueue[0] ?? null;
  const visibleCourier = courierWalker ?? {
    emailId: "",
    x: 90,
    targetX: 90,
    phase: "idle" as const,
    direction: "left" as const,
  };
  useEffect(() => {
    if (theme !== "holiday" || reducedMotion) {
      courierQueuedIdsRef.current.clear();
      setCourierDropQueue([]);
      setCourierDropFlight(null);
      setCourierPendingPickups([]);
      setCourierWalker(null);
      setCourierHiddenEmailIds([]);
      setCourierCatching(false);
      return;
    }

    if (!activeCourierDropId || courierDropFlight || courierPendingPickups.length >= 4) return;

    const bounds = holidayCourierRef.current?.getBoundingClientRect();
    const landingX = 12 + Math.random() * 64;
    const targetX = bounds ? bounds.left + bounds.width * landingX / 100 : window.innerWidth * landingX / 100;
    const targetY = bounds ? bounds.bottom - 27 : window.innerHeight * 0.74;
    const startX = window.innerWidth * (0.06 + Math.random() * 0.88);
    const startY = -48;
    const deltaX = targetX - startX;
    const deltaY = targetY - startY;
    setCourierDropFlight({
      emailId: activeCourierDropId,
      startX,
      startY,
      arcX: deltaX * 0.48 + (Math.random() - 0.5) * 54,
      arcY: deltaY * 0.47 - Math.min(92, window.innerHeight * 0.09),
      settleX: deltaX * 0.88,
      settleY: deltaY * 0.82,
      deltaX,
      deltaY,
      landingX,
    });
    setCourierDropQueue((current) => current[0] === activeCourierDropId
      ? current.slice(1)
      : current.filter((emailId) => emailId !== activeCourierDropId));
  }, [activeCourierDropId, courierDropFlight, courierPendingPickups.length, reducedMotion, theme]);

  useEffect(() => {
    if (!courierDropFlight) return;
    const flight = courierDropFlight;
    const timeout = window.setTimeout(() => {
      setCourierPendingPickups((current) => [...current, { emailId: flight.emailId, x: flight.landingX }]);
      setCourierDropFlight(null);
    }, 900);
    return () => window.clearTimeout(timeout);
  }, [courierDropFlight]);

  useEffect(() => {
    if (theme !== "holiday" || reducedMotion) return;
    const nextPickup = courierPendingPickups[0];
    if (!courierWalker || courierWalker.phase === "idle") {
      if (nextPickup) {
        setCourierWalker({
          emailId: nextPickup.emailId,
          x: courierWalker?.x ?? 90,
          targetX: nextPickup.x,
          phase: "dispatch",
          direction: nextPickup.x < (courierWalker?.x ?? 90) ? "left" : "right",
        });
      }
      return;
    }

    let timeout: number;
    if (courierWalker.phase === "dispatch") {
      timeout = window.setTimeout(() => {
        setCourierWalker((current) => current?.emailId === courierWalker.emailId
          ? { ...current, x: current.targetX, phase: "to-pickup" }
          : current);
      }, 50);
    } else if (courierWalker.phase === "to-pickup") {
      timeout = window.setTimeout(() => {
        setCourierWalker((current) => current?.emailId === courierWalker.emailId
          ? { ...current, phase: "collecting" }
          : current);
        setCourierCatching(true);
      }, 740);
    } else if (courierWalker.phase === "collecting") {
      timeout = window.setTimeout(() => {
        setCourierWalker((current) => current?.emailId === courierWalker.emailId
          ? { ...current, x: 90, phase: "to-dock", direction: current.x < 90 ? "right" : "left" }
          : current);
        setCourierCatching(false);
      }, 380);
    } else if (courierWalker.phase === "to-dock") {
      timeout = window.setTimeout(() => {
        setCourierWalker((current) => current?.emailId === courierWalker.emailId
          ? { ...current, phase: "depositing" }
          : current);
      }, 740);
    } else {
      timeout = window.setTimeout(() => {
        const depositedEmailId = courierWalker.emailId;
        courierQueuedIdsRef.current.delete(depositedEmailId);
        setCourierPendingPickups((current) => current.filter((pickup) => pickup.emailId !== depositedEmailId));
        setCourierHiddenEmailIds((current) => current.filter((emailId) => emailId !== depositedEmailId));
        setCourierLandedEmailId(depositedEmailId);
        setCourierLandingCount((count) => count + 1);
        setCourierCatching(true);
        playInterfaceChime("arrival");
        setCourierWalker({ emailId: "", x: 90, targetX: 90, phase: "idle", direction: "left" });
      }, 320);
    }
    return () => window.clearTimeout(timeout);
  }, [courierPendingPickups, courierWalker, playInterfaceChime, reducedMotion, theme]);

  useEffect(() => {
    if (!courierCatching) return;
    const timeout = window.setTimeout(() => setCourierCatching(false), 520);
    return () => window.clearTimeout(timeout);
  }, [courierCatching, courierLandingCount]);

  useEffect(() => {
    let cancelled = false;
    const initializeGuestSession = async () => {
      const candidateSessionId = getPersistentSessionId();
      const savedToken = window.localStorage.getItem(AUTH_TOKEN_STORAGE_KEY);
      if (savedToken) {
        try {
          const response = await fetch(`${API_BASE}/auth/session`, {
            cache: "no-store",
            headers: { Authorization: `Bearer ${savedToken}` },
          });
          if (response.ok) {
            const identity = await response.json() as { session_id: string };
            if (cancelled) return;
            accessTokenRef.current = savedToken;
            setSessionId(identity.session_id);
            window.localStorage.setItem(SESSION_STORAGE_KEY, identity.session_id);
            setGuestSessionReady(true);
            return;
          }
        } catch {
          // A fresh isolated guest can still be created if the saved token is stale.
        }
      }

      try {
        const response = await fetch(`${API_BASE}/auth/guest`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: candidateSessionId }),
        });
        if (!response.ok) throw new Error(await responseError(response));
        const guest = await response.json() as GuestSessionResponse;
        if (cancelled) return;
        accessTokenRef.current = guest.access_token;
        window.localStorage.setItem(AUTH_TOKEN_STORAGE_KEY, guest.access_token);
        window.localStorage.setItem(SESSION_STORAGE_KEY, guest.session_id);
        setSessionId(guest.session_id);
        setGuestSessionReady(true);
      } catch (sessionError) {
        if (cancelled) return;
        setQueueLoading(false);
        setError(sessionError instanceof Error ? sessionError.message : "Could not start a private guest inbox.");
      }
    };
    void initializeGuestSession();
    return () => { cancelled = true; };
  }, []);

  useEffect(() => {
    const hour = new Date().getHours();
    setBriefingGreeting(hour < 12 ? "Good morning" : hour < 18 ? "Good afternoon" : "Good evening");
  }, []);

  useEffect(() => {
    if (!guestSessionReady || !sessionId) return;
    void refreshQueue(true).catch((loadError: unknown) => {
      if ((loadError as Error)?.name === "AbortError") return;
      setError(loadError instanceof Error ? loadError.message : "Could not connect to the mailbox API.");
    });
    return () => {
      const activeQueueController = queueRequestControllerRef.current;
      queueRequestControllerRef.current = null;
      queueRequestInFlightRef.current = null;
      activeQueueController?.abort();
      stopAudioOutput(false);
      voiceCommandControllerRef.current?.abort();
      voiceCommandControllerRef.current = null;
      voiceSttControllerRef.current?.abort();
      voiceSttControllerRef.current = null;
      voiceTurnIdRef.current += 1;
      if (voiceTranscriptTimeoutRef.current !== null) {
        window.clearTimeout(voiceTranscriptTimeoutRef.current);
        voiceTranscriptTimeoutRef.current = null;
      }
      streamRef.current?.getTracks().forEach((track) => track.stop());
      replyStreamRef.current?.getTracks().forEach((track) => track.stop());
      if (replyRecorderRef.current?.state === "recording") {
        replyRecorderRef.current.onstop = null;
        replyRecorderRef.current.stop();
      }
      if (analyserFrameRef.current !== null) window.cancelAnimationFrame(analyserFrameRef.current);
      audioSourceRef.current?.disconnect();
      audioSourceRef.current = null;
      audioSourceElementRef.current = null;
      if (audioContextRef.current && audioContextRef.current.state !== "closed") {
        void audioContextRef.current.close().catch(() => undefined);
      }
      audioContextRef.current = null;
      analyserRef.current = null;
    };
  }, [guestSessionReady, refreshQueue, sessionId]);

  useEffect(() => {
    if (!guestSessionReady || !sessionId || wakeVADRecording || wakeVADBusy || voiceBusy || recording
      || replyRecordingId !== null || Object.values(dictatingIds).some(Boolean)
      || briefingActive || briefingCheckpoint === "awaiting-command" || isPlaying || speechBusy || browserSpeechBusy) return;
    let active = true;
    let timer: number | null = null;
    let delayMs = 30_000;
    const schedule = () => {
      if (active) timer = window.setTimeout(pollWhenVisible, delayMs);
    };
    const pollWhenVisible = async () => {
      if (!active) return;
      if (document.visibilityState === "visible") {
        try {
          await refreshQueue(false, true, true);
          pollingFailuresRef.current = 0;
          delayMs = 30_000;
        } catch {
          pollingFailuresRef.current += 1;
          delayMs = Math.min(120_000, 30_000 * (2 ** Math.min(pollingFailuresRef.current, 2)));
        }
      }
      schedule();
    };
    const onVisibilityChange = () => {
      if (document.visibilityState !== "visible") return;
      if (timer !== null) window.clearTimeout(timer);
      void pollWhenVisible();
    };
    schedule();
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      active = false;
      if (timer !== null) window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      queuePollingControllerRef.current?.abort();
    };
  }, [briefingActive, briefingCheckpoint, browserSpeechBusy, dictatingIds, guestSessionReady, isPlaying, recording, refreshQueue, replyRecordingId, sessionId, speechBusy, voiceBusy, wakeVADBusy, wakeVADRecording]);

  useEffect(() => {
    if (currentEmailId) emailCardRefs.current[currentEmailId]?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }, [currentEmailId]);

  useEffect(() => {
    if (audioRef.current) audioRef.current.playbackRate = activePlaybackRate;
    if (cueAudioRef.current) cueAudioRef.current.playbackRate = activePlaybackRate;
  }, [activePlaybackRate]);

  useEffect(() => {
    if (!voiceVibeReady) {
      previousVoiceVibeRef.current = voiceVibe;
      return;
    }
    if (previousVoiceVibeRef.current === voiceVibe) return;
    previousVoiceVibeRef.current = voiceVibe;
    if (!activeEmail || (activePlaybackKindRef.current === "full" && (isPlaying || speechBusy))) return;
    void localizeEmail(activeEmail, languageMode);
  }, [activeEmail, isPlaying, languageMode, speechBusy, voiceVibe, voiceVibeReady]);

  useEffect(() => {
    const orb = voiceOrbRef.current;
    if (!isPlaying || !orb) {
      if (analyserFrameRef.current !== null) {
        window.cancelAnimationFrame(analyserFrameRef.current);
        analyserFrameRef.current = null;
      }
      orb?.style.setProperty("--voice-energy", "0");
      orb?.style.setProperty("--voice-scale", "1");
      orb?.style.setProperty("--voice-ring-width", "0.6px");
      orb?.style.setProperty("--voice-ring-opacity", "0.6");
      return;
    }

    const audio = audioRef.current;
    if (!audio) return;

    let analyser: AnalyserNode | null = null;
    try {
      let context = audioContextRef.current;
      if (!context) {
        if (!window.AudioContext) return;
        context = new window.AudioContext();
        audioContextRef.current = context;
      }
      if (context.state !== "running") return;
      analyser = analyserRef.current;
      if (!analyser) {
        analyser = context.createAnalyser();
        analyser.fftSize = 256;
        analyser.smoothingTimeConstant = 0.82;
        analyser.connect(context.destination);
        analyserRef.current = analyser;
      }
      if (audioSourceElementRef.current !== audio) {
        audioSourceRef.current?.disconnect();
        const source = context.createMediaElementSource(audio);
        source.connect(analyser);
        audioSourceRef.current = source;
        audioSourceElementRef.current = audio;
      }
    } catch {
      analyser = null;
    }

    if (!analyser) return;
    const samples = new Uint8Array(analyser.fftSize);
    const spectrum = new Uint8Array(analyser.frequencyBinCount);
    const lastSpeechBin = Math.min(36, spectrum.length);
    let energy = 0;
    const sampleAudio = () => {
      analyser?.getByteTimeDomainData(samples);
      analyser?.getByteFrequencyData(spectrum);
      let sum = 0;
      for (const sample of samples) {
        const amplitude = (sample - 128) / 128;
        sum += amplitude * amplitude;
      }
      const rms = Math.sqrt(sum / samples.length);
      let spectralSum = 0;
      for (let bin = 2; bin < lastSpeechBin; bin += 1) spectralSum += spectrum[bin];
      const spectralLevel = spectralSum / Math.max(1, lastSpeechBin - 2) / 255;
      energy += (Math.min(1, Math.max(rms * 2.8, spectralLevel * 1.35)) - energy) * 0.2;
      orb.style.setProperty("--voice-energy", energy.toFixed(3));
      orb.style.setProperty("--voice-scale", (1 + energy * 0.2 + spectralLevel * 0.08).toFixed(3));
      orb.style.setProperty("--voice-ring-width", `${(0.45 + energy * 0.9).toFixed(2)}px`);
      orb.style.setProperty("--voice-ring-opacity", (0.32 + energy * 0.65).toFixed(3));
      analyserFrameRef.current = window.requestAnimationFrame(sampleAudio);
    };
    analyserFrameRef.current = window.requestAnimationFrame(sampleAudio);

    return () => {
      if (analyserFrameRef.current !== null) {
        window.cancelAnimationFrame(analyserFrameRef.current);
        analyserFrameRef.current = null;
      }
    };
  }, [isPlaying]);

  useEffect(() => {
    const handlePlaybackShortcut = (event: KeyboardEvent) => {
      const target = event.target;
      const isEditable = target instanceof HTMLElement && (
        target.isContentEditable || target.matches("input, textarea, select, [role='textbox']")
      );
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        searchInputRef.current?.focus();
        return;
      }
      if (event.key === "Escape") {
        if (privacyFlowOpen) {
          setPrivacyFlowOpen(false);
          return;
        }
        if (setupModalOpen) {
          setSetupModalOpen(false);
          return;
        }
        if (replyModalEmailId) {
          closeReplyComposer();
          return;
        }
        if (focusMode) {
          setFocusMode(false);
          return;
        }
      }
      if (isEditable) return;
      if (event.key.toLowerCase() === "f" && focusMode && activeEmail) {
        event.preventDefault();
        void toggleEmailFlag(activeEmail).catch((flagError: unknown) => {
          setError(flagError instanceof Error ? flagError.message : "Could not update this email's flag.");
        });
        return;
      }
      if (event.code === "Space" && target instanceof HTMLElement && target.matches("button")) return;

      if (event.code === "Space" && activeEmail) {
        event.preventDefault();
        togglePlayback();
      } else if (event.key === "ArrowUp" && activeEmail) {
        event.preventDefault();
        playAdjacentEmail(-1);
      } else if (event.key === "ArrowDown" && activeEmail) {
        event.preventDefault();
        playAdjacentEmail(1);
      }
    };

    window.addEventListener("keydown", handlePlaybackShortcut);
    return () => window.removeEventListener("keydown", handlePlaybackShortcut);
  }, [activeEmail, currentEmailId, emails, focusMode, isPlaying, privacyFlowOpen, replyModalEmailId, setupModalOpen]);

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

  async function sendTestEmail() {
    if (!sessionId || sendingTestEmail) return;
    setSendingTestEmail(true);
    setTestEmailError("");
    setError("");
    try {
      const receivedAt = new Date().toISOString();
      const response = await authorizedFetch(`${API_BASE}/inbox/ingest`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: sessionId,
          message_id: `mailbox-test-${sessionId}-${Date.now()}`,
          from: "Accounts Payable <accounts@brightstar-energy.example>",
          subject: "Approval needed: ₹18,500 invoice due today",
          text: "Hello,\n\nThe vendor invoice for ₹18,500 is ready for approval. Please review and approve it before 4:30 PM today so payment can be included in this evening's batch.\n\nThank you,\nAccounts Payable",
          received_at: receivedAt,
        }),
      });
      if (!response.ok) throw new Error(await responseError(response));
      await response.json();
      setDashboardView("inbox");
      setActiveFilter("ALL");
      setQueueMode("priority");
      setSearchQuery("");
      await refreshQueue(false, true);
      setSetupModalOpen(false);
      setPrivacyToast("Test email added — check the new invoice card in your queue.");
    } catch (testError) {
      setTestEmailError(testError instanceof Error ? testError.message : "Could not add the test email. Please try again.");
    } finally {
      setSendingTestEmail(false);
    }
  }

  function markForwardingConfirmation(status: ForwardingConfirmationStatus) {
    if (!sessionId || !forwardingConfirmation) return;
    const { email } = forwardingConfirmation;
    try {
      window.localStorage.setItem(forwardingConfirmationStorageKey(sessionId, email.id), status);
    } catch {
      // Keep the banner dismissed for this page session even when storage is unavailable.
    }
    setForwardingConfirmationStatuses((current) => ({
      ...current,
      [sessionId]: { ...current[sessionId], [email.id]: status },
    }));
    if (status === "confirmed" && email.bucket === "URGENT") {
      setEmails((current) => current.map((item) => item.id === email.id ? { ...item, bucket: "FYI" } : item));
      setCounts((current) => ({
        ...current,
        URGENT: Math.max(0, current.URGENT - 1),
        FYI: current.FYI + 1,
      }));
    }
  }

  async function copyConfirmationCode() {
    if (!forwardingConfirmation?.code) return;
    try {
      await navigator.clipboard.writeText(forwardingConfirmation.code);
      setConfirmationCodeCopied(true);
      window.setTimeout(() => setConfirmationCodeCopied(false), 1800);
    } catch {
      setError("Could not copy the confirmation code. Please copy it manually.");
    }
  }

  async function copyQuickAction(emailId: string, value: string) {
    try {
      await navigator.clipboard.writeText(value);
      const copiedId = `${emailId}:${value}`;
      setQuickActionCopiedId(copiedId);
      window.setTimeout(() => setQuickActionCopiedId((current) => current === copiedId ? null : current), 1800);
    } catch {
      setError("Could not copy the verification code. Please select and copy it manually.");
    }
  }

  function openReplyComposer(email: EmailRecord) {
    if (briefingActiveRef.current && briefingCheckpointRef.current === "awaiting-command") {
      clearBriefingCheckpointTimeouts();
      setBriefingCheckpointState("drafting");
    }
    setReplyModalEmailId(email.id);
    setReplyError("");
  }

  function closeReplyComposer() {
    setReplyModalEmailId(null);
    if (!briefingActiveRef.current || briefingCheckpointRef.current !== "drafting") return;
    const emailId = activePlaybackTurnRef.current.emailId;
    const runId = briefingRunIdRef.current;
    if (!emailId || !briefingQueueIdsRef.current.includes(emailId)) {
      setBriefingCheckpointState("idle");
      return;
    }
    setBriefingCheckpointState("awaiting-command");
    openBriefingCommandWindow(emailId, runId);
    scheduleBriefingCheckpointFallback(emailId, runId);
  }

  async function draftReply(email: EmailRecord) {
    if (!sessionId) return;
    const spokenIntent = replyTexts[email.id]?.trim() ?? "";
    if (!spokenIntent) {
      setReplyError("Add a short reply note or use the microphone to speak your intent.");
      return;
    }
    setDraftingReply(true);
    setReplyError("");
    try {
      const response = await authorizedFetch(`${API_BASE}/inbox/draft-reply`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email_id: email.id,
          session_id: sessionId,
          spoken_intent: spokenIntent,
          language: draftLanguages[email.id] ?? "en-IN",
        }),
      });
      if (!response.ok) throw new Error(await responseError(response));
      const result = (await response.json()) as ReplyDraftResponse;
      setReplyDrafts((current) => ({ ...current, [email.id]: result }));
      setReplyCopiedEmailId(null);
    } catch (draftError) {
      setReplyError(draftError instanceof Error ? draftError.message : "Could not draft this reply.");
    } finally {
      setDraftingReply(false);
    }
  }

  async function copyDraftReply(email: EmailRecord) {
    const draft = replyDrafts[email.id];
    if (!draft) return;
    try {
      await navigator.clipboard.writeText(`Subject: ${draft.subject}\n\n${draft.body}`);
      setReplyCopiedEmailId(email.id);
      window.setTimeout(() => {
        setReplyCopiedEmailId((current) => current === email.id ? null : current);
      }, 1800);
    } catch {
      setReplyError("Could not copy the reply. Please select and copy it manually.");
    }
  }

  async function undoSavedVoiceDraft() {
    if (!undoDraftEmailId || !sessionId) return;
    try {
      const response = await authorizedFetch(`${API_BASE}/inbox/draft-reply/undo`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email_id: undoDraftEmailId, session_id: sessionId }),
      });
      if (!response.ok) throw new Error(await responseError(response));
      setReplyDrafts((current) => {
        const next = { ...current };
        delete next[undoDraftEmailId];
        return next;
      });
      setPrivacyToast("Saved draft removed. Nothing was sent.");
      setUndoDraftToast(false);
      setUndoDraftEmailId(null);
    } catch (undoError) {
      setError(undoError instanceof Error ? undoError.message : "Could not undo the saved draft.");
    }
  }

  async function translateEmail(email: EmailRecord) {
    if (!sessionId) return;
    const targetLanguage = targetLanguages[email.id] ?? "hi-IN";
    setTranslatingIds((current) => ({ ...current, [email.id]: true }));
    setError("");
    try {
      const response = await authorizedFetch(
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

  async function requestLocalizedBriefing(
    email: EmailRecord,
    language: PlaybackLanguage,
    externalSignal?: AbortSignal,
  ): Promise<TranslationResult> {
    const query = new URLSearchParams({
      session_id: sessionId ?? "",
      language,
      voice_vibe: voiceVibeRef.current,
    });
    return withRequestTimeout(
      VOICE_REQUEST_TIMEOUT_MS,
      async (signal) => {
        const response = await authorizedFetch(
          `${API_BASE}/inbox/${encodeURIComponent(email.id)}/briefing?${query.toString()}`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ language, voice_vibe: voiceVibeRef.current }),
            signal,
          },
        );
        if (!response.ok) throw new Error(await responseError(response));
        const localized = (await response.json()) as TranslationResult;
        clearVoiceUnavailableNotice();
        return localized;
      },
      externalSignal,
    );
  }

  async function fetchBriefingAudio(
    email: EmailRecord,
    language: PlaybackLanguage,
    position?: BriefingPosition,
    externalSignal?: AbortSignal,
  ): Promise<Blob> {
    if (!sessionId) throw new Error("Your private inbox session is not ready yet.");
    return withRequestTimeout(
      VOICE_REQUEST_TIMEOUT_MS,
      async (signal) => {
        const response = await trackedVoiceFetch(
          getBriefingAudioUrl(email, language, position),
          { signal },
          "tts",
          voiceTurnIdRef.current,
          language,
        );
        if (!response.ok) throw await voiceResponseError(response);
        const audio = await response.blob();
        if (!audio.size) throw new Error("Speech synthesis returned empty audio");
        clearVoiceUnavailableNotice();
        return audio;
      },
      externalSignal,
    );
  }

  function getBriefingAudioUrl(
    email: EmailRecord,
    language: PlaybackLanguage,
    position?: BriefingPosition,
  ): string {
    const query = new URLSearchParams({
      lang: language,
      session_id: sessionId ?? "",
      stream: "true",
      voice_vibe: voiceVibeRef.current,
    });
    if (position) query.set("position", position);
    if (email.bucket === "NOISE") query.set("inspect_noise", "true");
    return `${API_BASE}/dictate/${encodeURIComponent(email.id)}?${query.toString()}`;
  }

  function getFullEmailAudioUrl(email: EmailRecord, language: PlaybackLanguage): string {
    const query = new URLSearchParams({
      lang: language,
      session_id: sessionId ?? "",
      full: "true",
      stream: "true",
      voice_vibe: voiceVibeRef.current,
    });
    return `${API_BASE}/dictate/${encodeURIComponent(email.id)}?${query.toString()}`;
  }

  async function localizeEmail(email: EmailRecord, language: PlaybackLanguage) {
    if (!sessionId) return;
    if (briefingActiveRef.current || voiceBusy || browserSpeechBusy || recording
      || wakeVADRecording || wakeVADBusy || isPlaying || speechBusy) return;
    const shouldResumePlayback = email.id === currentEmailId && (isPlaying || speechBusy);
    const queueIndex = briefingQueueIdsRef.current.indexOf(email.id);
    const queuePosition = briefingActiveRef.current && queueIndex >= 0
      ? getBriefingPosition(queueIndex, briefingQueueIdsRef.current.length)
      : undefined;
    if (email.id === currentEmailId) {
      stopAudioOutput();
      setPlaybackPhase(activePlaybackTurnRef.current.sequence, "idle");
    }
    setTranslatingIds((current) => ({ ...current, [email.id]: true }));
    setError("");
    try {
      const requestedLanguage = getVoiceOutputLanguage(language, voiceVibe);
      if (requestedLanguage === "en-IN" && voiceVibe === "executive") {
        setTranslations((current) => {
          const next = { ...current };
          delete next[email.id];
          return next;
        });
        if (shouldResumePlayback) void playEmail(email, undefined, requestedLanguage, queuePosition);
        return;
      }
      const localized = await requestLocalizedBriefing(email, requestedLanguage);
      setTranslations((current) => ({ ...current, [email.id]: localized }));
      if (shouldResumePlayback) void playEmail(email, localized, requestedLanguage, queuePosition);
    } catch (localizationError) {
      setError(localizationError instanceof Error
        ? localizationError.message
        : "Could not prepare this briefing in the selected language.");
    } finally {
      setTranslatingIds((current) => ({ ...current, [email.id]: false }));
    }
  }

  async function playEmail(
    email: EmailRecord,
    localizedOverride?: TranslationResult,
    languageOverride?: PlaybackLanguage,
    queuePosition?: BriefingPosition,
    playbackKind: "summary" | "full" = "summary",
  ) {
    if (!sessionId || (email.status && email.status !== "ready")) return;
    if (queuePosition === undefined) {
      briefingRunIdRef.current += 1;
      setBriefingCheckpointState("idle");
    } else {
      setBriefingCheckpointState("playing");
    }
    const playbackBriefingRunId = queuePosition === undefined ? null : briefingRunIdRef.current;
    stopAudioOutput();
    const requestController = new AbortController();
    audioRequestControllerRef.current = requestController;
    setWakeWordNotice("");
    clearVoiceUnavailableNotice();
    if (briefingAdvanceTimeoutRef.current !== null) {
      window.clearTimeout(briefingAdvanceTimeoutRef.current);
      briefingAdvanceTimeoutRef.current = null;
    }
    if (queuePosition === undefined && briefingActiveRef.current) {
      briefingActiveRef.current = false;
      setBriefingActive(false);
      setBriefingQueueIds([]);
      briefingQueueIdsRef.current = [];
    }
    const requestId = ++audioRequestIdRef.current;
    const requestedLanguage = getVoiceOutputLanguage(languageOverride ?? languageMode, voiceVibe);
    activePlaybackKindRef.current = playbackKind;
    setError("");
    const playbackTurnId = setCurrentEmailId(email.id, "thinking");
    setPlaybackProgress(0);
    try {
      await prepareAudioContextForPlayback();
      let translation = localizedOverride?.target_language_code === requestedLanguage
        && (localizedOverride.voice_vibe === voiceVibe || (voiceVibe === "executive" && !localizedOverride.voice_vibe))
        ? localizedOverride
        : (translations[email.id]?.target_language_code === requestedLanguage
          && (translations[email.id]?.voice_vibe === voiceVibe
            || (voiceVibe === "executive" && !translations[email.id]?.voice_vibe))
          ? translations[email.id]
          : undefined);
      if (playbackKind !== "full" && !translation && (requestedLanguage !== "en-IN" || voiceVibe !== "executive")) {
        setTranslatingIds((current) => ({ ...current, [email.id]: true }));
        try {
          translation = await requestLocalizedBriefing(email, requestedLanguage, requestController.signal);
          setTranslations((current) => ({ ...current, [email.id]: translation! }));
        } finally {
          setTranslatingIds((current) => ({ ...current, [email.id]: false }));
        }
      }
      if (requestId !== audioRequestIdRef.current) return;
      let audioBlob: Blob;
      if (playbackKind === "full") {
        audioBlob = await withRequestTimeout(
          VOICE_REQUEST_TIMEOUT_MS,
          async (signal) => {
            const response = await trackedVoiceFetch(
              getFullEmailAudioUrl(email, requestedLanguage),
              { signal },
              "tts",
              voiceTurnIdRef.current,
              requestedLanguage,
            );
            if (!response.ok) throw await voiceResponseError(response);
            const audio = await response.blob();
            if (!audio.size) throw new Error("Speech synthesis returned empty audio");
            clearVoiceUnavailableNotice();
            return audio;
          },
          requestController.signal,
        );
      } else if (queuePosition) {
        audioBlob = await fetchBriefingAudio(email, requestedLanguage, queuePosition, requestController.signal);
      } else {
        audioBlob = await fetchBriefingAudio(email, requestedLanguage, undefined, requestController.signal);
      }
      const audioUrl = URL.createObjectURL(audioBlob);
      if (requestId !== audioRequestIdRef.current) {
        if (audioUrl.startsWith("blob:")) URL.revokeObjectURL(audioUrl);
        return;
      }
      audioUrlRef.current = audioUrl;
      const player = getVoiceAudioPlayer();
      player.crossOrigin = "anonymous";
      player.preload = "auto";
      player.src = audioUrl;
      player.playbackRate = getEffectivePlaybackRate(playbackSpeed);
      audioRef.current = player;
      audioEmailIdRef.current = email.id;
      player.onplay = () => {
        if (audioRef.current !== player || activePlaybackTurnRef.current.sequence !== playbackTurnId) return;
        setPlaybackPhase(playbackTurnId, "speaking");
        playInterfaceChime("start");
      };
      player.onpause = () => {
        if (audioRef.current !== player || activePlaybackTurnRef.current.sequence !== playbackTurnId) return;
        setPlaybackPhase(playbackTurnId, "idle");
        if (!player.ended) playInterfaceChime("stop");
      };
      player.ontimeupdate = () => {
        if (audioRef.current !== player || activePlaybackTurnRef.current.sequence !== playbackTurnId) return;
        if (Number.isFinite(player.duration) && player.duration > 0) {
          setPlaybackProgress((player.currentTime / player.duration) * 100);
        }
      };
      player.onended = () => {
        const wasCurrentPlayer = audioRef.current === player
          && activePlaybackTurnRef.current.sequence === playbackTurnId;
        if (audioUrl.startsWith("blob:")) URL.revokeObjectURL(audioUrl);
        if (audioUrlRef.current === audioUrl) audioUrlRef.current = null;
        if (audioRef.current === player) {
          audioRef.current = null;
          audioEmailIdRef.current = null;
        }
        if (!wasCurrentPlayer) return;
        setPlaybackPhase(playbackTurnId, "idle");
        setPlaybackProgress(0);
        playInterfaceChime("stop");
        if (!briefingActiveRef.current || queuePosition === undefined || playbackBriefingRunId === null) return;
        if (briefingAdvanceTimeoutRef.current !== null) {
          window.clearTimeout(briefingAdvanceTimeoutRef.current);
        }
        briefingAdvanceTimeoutRef.current = window.setTimeout(() => {
          briefingAdvanceTimeoutRef.current = null;
          if (briefingActiveRef.current && briefingRunIdRef.current === playbackBriefingRunId) {
            void awaitBriefingCheckpoint(email.id, playbackBriefingRunId);
          }
        }, 250);
      };
      player.onerror = () => {
        if (audioRef.current !== player || activePlaybackTurnRef.current.sequence !== playbackTurnId) return;
        setPlaybackPhase(playbackTurnId, "idle");
        const unavailable = localizedVoiceUnavailableMessage(requestedLanguage);
        setWakeWordNotice(unavailable);
        setError(unavailable);
        if (audioUrl.startsWith("blob:")) URL.revokeObjectURL(audioUrl);
        if (audioUrlRef.current === audioUrl) audioUrlRef.current = null;
        audioRef.current = null;
        audioEmailIdRef.current = null;
        if (briefingActiveRef.current && queuePosition !== undefined && playbackBriefingRunId !== null) {
          void awaitBriefingCheckpoint(email.id, playbackBriefingRunId, false);
        }
      };
      await player.play();
    } catch (playError) {
      if (requestId === audioRequestIdRef.current) {
        setPlaybackPhase(playbackTurnId, "idle");
        if ((playError as Error)?.name !== "AbortError") {
          const unavailable = localizedVoiceUnavailableMessage(requestedLanguage, playError);
          setWakeWordNotice(unavailable);
          setError(unavailable);
          if (briefingActiveRef.current && queuePosition !== undefined && playbackBriefingRunId !== null) {
            void awaitBriefingCheckpoint(email.id, playbackBriefingRunId, false);
          }
        }
      }
    } finally {
      if (audioRequestControllerRef.current === requestController) {
        audioRequestControllerRef.current = null;
      }
    }
  }

  function setBriefingCheckpointState(next: BriefingCheckpoint) {
    briefingCheckpointRef.current = next;
    setBriefingCheckpoint(next);
  }

  function clearBriefingCheckpointTimeouts() {
    if (briefingAdvanceTimeoutRef.current !== null) {
      window.clearTimeout(briefingAdvanceTimeoutRef.current);
      briefingAdvanceTimeoutRef.current = null;
    }
    if (wakeWordCommandTimeoutRef.current !== null) {
      window.clearTimeout(wakeWordCommandTimeoutRef.current);
      wakeWordCommandTimeoutRef.current = null;
    }
  }

  function scheduleBriefingCheckpointFallback(emailId: string, runId: number, delayMs = 18000) {
    if (briefingAdvanceTimeoutRef.current !== null) {
      window.clearTimeout(briefingAdvanceTimeoutRef.current);
    }
    briefingAdvanceTimeoutRef.current = window.setTimeout(() => {
      briefingAdvanceTimeoutRef.current = null;
      if (!briefingActiveRef.current
        || briefingRunIdRef.current !== runId
        || briefingCheckpointRef.current !== "awaiting-command") return;
      if (wakeVADRecordingRef.current
        || wakeVADBusyRef.current
        || voiceCommandControllerRef.current
        || recorderRef.current?.state === "recording"
        || replyRecorderRef.current?.state === "recording") {
        scheduleBriefingCheckpointFallback(emailId, runId, 2500);
        return;
      }
      if (pendingDraftRef.current) {
        scheduleBriefingCheckpointFallback(emailId, runId, 2500);
        return;
      }
      if (wakeWordCommandTimeoutRef.current !== null) {
        window.clearTimeout(wakeWordCommandTimeoutRef.current);
        wakeWordCommandTimeoutRef.current = null;
      }
      setWakeWordPhase("wake");
      setWakeWordStatus(wakeWordEnabledRef.current ? "listening" : "idle");
      advanceBriefingAfterEmail(emailId);
    }, delayMs);
  }

  function openBriefingCommandWindow(emailId: string, runId: number) {
    if (!briefingActiveRef.current
      || briefingRunIdRef.current !== runId
      || briefingCheckpointRef.current !== "awaiting-command"
      || !briefingQueueIdsRef.current.includes(emailId)) return;
    if (wakeWordCommandTimeoutRef.current !== null) {
      window.clearTimeout(wakeWordCommandTimeoutRef.current);
      wakeWordCommandTimeoutRef.current = null;
    }
    setWakeWordPhase("command");
    setWakeWordStatus(wakeWordEnabledRef.current ? "listening" : "idle");
    if (wakeWordEnabledRef.current) playWakeWordChime();
  }

  async function awaitBriefingCheckpoint(emailId: string, runId: number, speakPrompt = true) {
    if (!briefingActiveRef.current
      || briefingRunIdRef.current !== runId
      || !briefingQueueIdsRef.current.includes(emailId)) return;
    clearBriefingCheckpointTimeouts();
    setBriefingCheckpointState("awaiting-command");
    setCurrentEmailId(emailId, "idle");
    setPlaybackProgress(0);
    setWakeWordNotice("");
    if (wakeWordEnabledRef.current) {
      setWakeWordPhase("paused");
      setWakeWordStatus("speaking");
    }
    if (speakPrompt) {
      const prompt = getBriefingCheckpointPrompt(
        getVoiceOutputLanguage(languageModeRef.current, voiceVibeRef.current),
        voiceVibeRef.current,
      );
      try {
        await speakBrowserText(prompt, getVoiceOutputLanguage(languageModeRef.current, voiceVibeRef.current));
      } catch (promptError) {
        console.debug("Briefing checkpoint prompt unavailable", promptError);
      }
    }
    if (!briefingActiveRef.current
      || briefingRunIdRef.current !== runId
      || briefingCheckpointRef.current !== "awaiting-command") return;
    openBriefingCommandWindow(emailId, runId);
    scheduleBriefingCheckpointFallback(emailId, runId);
  }

  function readFullBriefingEmail() {
    if (briefingCheckpointRef.current !== "awaiting-command" || !activeEmail) return;
    const queueIndex = briefingQueueIdsRef.current.indexOf(activeEmail.id);
    if (queueIndex < 0) return;
    void playEmail(
      activeEmail,
      undefined,
      languageMode,
      getBriefingPosition(queueIndex, briefingQueueIdsRef.current.length),
      "full",
    );
  }

  function nextBriefingEmail() {
    if (briefingCheckpointRef.current !== "awaiting-command" || !currentEmailId) return;
    advanceBriefingAfterEmail(currentEmailId);
  }

  function advanceBriefingAfterEmail(emailId: string) {
    if (!briefingActiveRef.current) return;
    const briefingIds = briefingQueueIdsRef.current;
    if (!briefingIds.includes(emailId)) return;
    clearBriefingCheckpointTimeouts();
    stopAudioOutput();
    const completedIds = briefingClearedIdsRef.current;
    completedIds.add(emailId);
    setBriefingClearedIds([...completedIds]);

    if (completedIds.size >= briefingIds.length) {
      const completedRunId = briefingRunIdRef.current;
      setBriefingCheckpointState("idle");
      briefingAdvanceTimeoutRef.current = window.setTimeout(() => {
        briefingAdvanceTimeoutRef.current = null;
        if (!briefingActiveRef.current || briefingRunIdRef.current !== completedRunId) return;
        briefingActiveRef.current = false;
        setBriefingActive(false);
        setPlaybackProgress(0);
        setCurrentEmailId(null, "idle");
        setInboxZero(true);
      }, 240);
      return;
    }

    const nextIndex = briefingIds.findIndex((id) => !completedIds.has(id));
    const nextEmail = emailsRef.current.find((candidate) => candidate.id === briefingIds[nextIndex]);
    if (!nextEmail || nextIndex < 0) return;
    const nextPosition = getBriefingPosition(nextIndex, briefingIds.length);
    const activeRunId = briefingRunIdRef.current;
    setBriefingCheckpointState("playing");
    setCurrentEmailId(nextEmail.id, "thinking");
    briefingAdvanceTimeoutRef.current = window.setTimeout(() => {
      briefingAdvanceTimeoutRef.current = null;
      if (briefingActiveRef.current && briefingRunIdRef.current === activeRunId) {
        void playEmailRef.current(nextEmail, nextPosition);
      }
    }, 180);
  }


  function startBriefing(emailIds?: string[], inspectNoise = false) {
    const requestedIds = emailIds ? new Set(emailIds) : null;
    const allReadyEmails = emails.filter((email) => !email.status || email.status === "ready");
    const queueEmails = requestedIds
      ? allReadyEmails.filter((email) => requestedIds.has(email.id)
        && (!skipNoise || inspectNoise || email.bucket !== "NOISE"))
      : readyBriefingEmails;
    if (queueEmails.length === 0) {
      const skippedNoiseCount = skipNoise && !requestedIds ? readyNoiseEmails.length : 0;
      if (skippedNoiseCount === 0) return;
      const noiseCueTurnId = setCurrentEmailId(null, "thinking");
      briefingRunIdRef.current += 1;
      briefingActiveRef.current = false;
      setBriefingCheckpointState("idle");
      setBriefingActive(false);
      setBriefingQueueIds([]);
      briefingQueueIdsRef.current = [];
      setInboxZero(true);
      stopAudioOutput();
      void playBulbulCue("skip-noise", languageMode)
        .catch(async (cueError: unknown) => {
          if ((cueError as Error)?.name === "AbortError"
            || activePlaybackTurnRef.current.sequence !== noiseCueTurnId) return;
          console.debug("Noise skip cue unavailable", cueError);
          const fallback = localizedSpeechFallback(
            "Skipping the promotional emails.",
            "प्रचार वाले ईमेल छोड़ रहा हूँ।",
            languageMode,
          );
          if (fallback) await speakBrowserText(fallback, languageMode);
        })
        .finally(() => setPlaybackPhase(noiseCueTurnId, "idle"));
      return;
    }
    if (briefingAdvanceTimeoutRef.current !== null) {
      window.clearTimeout(briefingAdvanceTimeoutRef.current);
      briefingAdvanceTimeoutRef.current = null;
    }
    const briefingRunId = ++briefingRunIdRef.current;
    const queueIds = queueEmails.map((email) => email.id);
    briefingQueueIdsRef.current = queueIds;
    briefingClearedIdsRef.current = new Set();
    briefingActiveRef.current = true;
    setBriefingCheckpointState("playing");
    setBriefingQueueIds(queueIds);
    setBriefingClearedIds([]);
    setBriefingActive(true);
    setInboxZero(false);
    if (sessionId) {
      void authorizedFetch(
        `${API_BASE}/inbox/briefing/started?session_id=${encodeURIComponent(sessionId)}`,
        { method: "POST" },
      ).then((response) => {
        if (!response.ok) throw new Error("Could not mark this briefing as started.");
      }).catch((briefingError: unknown) => {
        console.warn("Could not update last briefed timestamp", briefingError);
      });
    }
    const skippedNoiseCount = skipNoise && !requestedIds
      ? allReadyEmails.filter((email) => email.bucket === "NOISE").length
      : 0;
    if (skippedNoiseCount > 0) {
      setCurrentEmailId(queueEmails[0].id, "thinking");
      stopAudioOutput();
      void playBulbulCue("skip-noise", languageMode)
        .catch(async (cueError: unknown) => {
          if ((cueError as Error)?.name === "AbortError"
            || !briefingActiveRef.current
            || briefingRunIdRef.current !== briefingRunId) return;
          console.debug("Noise skip cue unavailable", cueError);
          const fallback = localizedSpeechFallback(
            "Skipping the promotional emails.",
            "प्रचार वाले ईमेल छोड़ रहा हूँ।",
            languageMode,
          );
          if (fallback) await speakBrowserText(fallback, languageMode);
        })
        .finally(() => {
          if (briefingActiveRef.current && briefingRunIdRef.current === briefingRunId) {
            void playEmail(queueEmails[0], undefined, languageMode, "first");
          }
        });
      return;
    }
    void playEmail(queueEmails[0], undefined, languageMode, "first");
  }

  function cyclePlaybackSpeed() {
    setPlaybackSpeed((speed) => PLAYBACK_SPEEDS[(PLAYBACK_SPEEDS.indexOf(speed) + 1) % PLAYBACK_SPEEDS.length]);
  }

  function handleBriefingAction() {
    if (briefingActive && (briefingCheckpoint === "awaiting-command" || briefingCheckpoint === "drafting")) return;
    if (inboxZero || !briefingActive) {
      startBriefing();
      return;
    }
    if (isPlaying) audioRef.current?.pause();
    else if (activeEmail) togglePlayback();
    else startBriefing();
  }

  function stopBriefingPlayback() {
    briefingRunIdRef.current += 1;
    stopAudioOutput();
    if (briefingAdvanceTimeoutRef.current !== null) {
      window.clearTimeout(briefingAdvanceTimeoutRef.current);
      briefingAdvanceTimeoutRef.current = null;
    }
    if (wakeWordCommandTimeoutRef.current !== null) {
      window.clearTimeout(wakeWordCommandTimeoutRef.current);
      wakeWordCommandTimeoutRef.current = null;
    }
    briefingActiveRef.current = false;
    setBriefingCheckpointState("idle");
    briefingQueueIdsRef.current = [];
    briefingClearedIdsRef.current = new Set();
    setBriefingActive(false);
    setBriefingQueueIds([]);
    setBriefingClearedIds([]);
    setInboxZero(false);
    setBrowserSpeechBusy(false);
    setCurrentEmailId(currentEmailId, "idle");
    setPlaybackProgress(0);
    setLastSaarasTranscript("Paused");
    setWakeWordPhase("wake");
    setWakeWordStatus(wakeWordEnabledRef.current ? "listening" : "idle");
    console.log("[wake-vad] playback paused by voice command");
  }

  stopBriefingPlaybackRef.current = stopBriefingPlayback;

  playEmailRef.current = (email, position) => playEmail(email, undefined, undefined, position);

  function togglePlayback() {
    if (!activeEmail || (activeEmail.status && activeEmail.status !== "ready")) return;
    const player = audioRef.current;
    if (player && audioEmailIdRef.current === currentEmailId && !player.paused) {
      player.pause();
      return;
    }
    if (player && audioEmailIdRef.current === currentEmailId) {
      void prepareAudioContextForPlayback().then(() => player.play()).catch((playError: unknown) => {
        setError(playError instanceof Error ? playError.message : "Could not resume audio playback.");
      });
      return;
    }
    void playEmail(activeEmail);
  }

  function playAdjacentEmail(direction: -1 | 1) {
    if (emails.length === 0) return;
    const currentIndex = emails.findIndex((email) => email.id === currentEmailId);
    const destinationIndex = currentIndex < 0
      ? (direction === 1 ? 0 : emails.length - 1)
      : Math.min(Math.max(currentIndex + direction, 0), emails.length - 1);
    void playEmail(emails[destinationIndex]);
  }

  async function toggleEmailFlag(email: EmailRecord): Promise<EmailRecord> {
    if (!sessionId) throw new Error("Your private inbox session is not ready yet.");
    const response = await authorizedFetch(
      `${API_BASE}/session/flag/${encodeURIComponent(email.id)}?session_id=${encodeURIComponent(sessionId)}`,
      { method: "POST" },
    );
    if (!response.ok) throw new Error(await responseError(response));
    const result = (await response.json()) as { email: EmailRecord };
    setEmails((current) => current.map((item) => item.id === result.email.id ? result.email : item));
    setFlaggedActionId(email.id);
    window.setTimeout(() => setFlaggedActionId((current) => current === email.id ? null : current), 460);
    return result.email;
  }

  function applyVoiceResponse(result: VoiceResponse) {
    setVoiceResult(result);
    setCurrentEmailId(result.current_email_id);
    if (result.intent === "stop") {
      audioRef.current?.pause();
    } else if (["next", "previous", "skip"].includes(result.intent)
      && audioEmailIdRef.current !== result.current_email_id) {
      audioRef.current?.pause();
    } else if (result.intent === "repeat" || result.intent === "summarize") {
      const target = emails.find((email) => email.id === result.current_email_id);
      if (target) void playEmail(target);
    }
  }

  async function runVoiceCommandChip(command: VoiceCommand) {
    if (emails.length === 0) return;
    const currentIndex = emails.findIndex((email) => email.id === currentEmailId);
    let target = activeEmail ?? emails[0];
    let spokenReply = "";

    if (command === "next" || command === "previous") {
      const direction = command === "next" ? 1 : -1;
      const destinationIndex = currentIndex < 0
        ? (direction === 1 ? 0 : emails.length - 1)
        : Math.min(Math.max(currentIndex + direction, 0), emails.length - 1);
      target = emails[destinationIndex];
      audioRef.current?.pause();
      spokenReply = `${command === "next" ? "Next" : "Previous"} email: ${target.subject}.`;
    } else if (command === "flag") {
      target = await toggleEmailFlag(target);
      spokenReply = `${target.flagged ? "Flagged" : "Removed the flag from"}: ${target.subject}.`;
    } else if (command === "repeat") {
      const localizedTarget = getMatchingTranslation(translations, target.id, spokenLanguage, voiceVibe);
      spokenReply = `Repeating: ${target.subject}. ${localizedTarget?.summary ?? target.summary}`;
    } else if (command === "summarize") {
      const localizedTarget = getMatchingTranslation(translations, target.id, spokenLanguage, voiceVibe);
      spokenReply = localizedTarget?.summary ?? target.summary;
    } else {
      spokenReply = "Playback stopped. Your place in the queue is saved.";
    }

    applyVoiceResponse({
      transcript: command,
      intent: command,
      spoken_reply: spokenReply,
      current_email_id: target.id,
    });
  }

  function stopBulbulCue(updateState = true) {
    cueAudioRequestControllerRef.current?.abort();
    cueAudioRequestControllerRef.current = null;
    cueAudioFinishRef.current?.(updateState);
    const player = cueAudioRef.current;
    if (player) {
      player.onended = null;
      player.onerror = null;
      player.pause();
      player.removeAttribute("src");
      player.load();
      cueAudioRef.current = null;
    }
    if (cueAudioUrlRef.current?.startsWith("blob:")) URL.revokeObjectURL(cueAudioUrlRef.current);
    cueAudioUrlRef.current = null;
  }

  function stopAudioOutput(updateState = true): number {
    const generation = ++audioOutputGenerationRef.current;
    audioRequestIdRef.current += 1;
    audioRequestControllerRef.current?.abort();
    audioRequestControllerRef.current = null;
    cueAudioRequestControllerRef.current?.abort();
    cueAudioRequestControllerRef.current = null;
    voiceSpeechFinishRef.current?.();
    voiceSpeechFinishRef.current = null;
    stopBulbulCue(false);
    const player = voiceAudioPlayerRef.current;
    if (player) {
      player.onplay = null;
      player.onpause = null;
      player.ontimeupdate = null;
      player.onended = null;
      player.onerror = null;
      player.pause();
      player.currentTime = 0;
      player.removeAttribute("src");
      player.load();
    }
    audioRef.current = null;
    cueAudioRef.current = null;
    audioEmailIdRef.current = null;
    if (audioUrlRef.current?.startsWith("blob:")) URL.revokeObjectURL(audioUrlRef.current);
    audioUrlRef.current = null;
    if (updateState) {
      setBrowserSpeechBusy(false);
      setPlaybackProgress(0);
    }
    return generation;
  }

  function getVoiceAudioPlayer(): HTMLAudioElement {
    if (!voiceAudioPlayerRef.current) {
      voiceAudioPlayerRef.current = new Audio();
    }
    return voiceAudioPlayerRef.current;
  }

  async function playBulbulCue(
    cueId: BulbulCueId,
    language: PlaybackLanguage = languageModeRef.current,
  ): Promise<void> {
    const outputGeneration = stopAudioOutput();
    const requestController = new AbortController();
    cueAudioRequestControllerRef.current = requestController;
    let blob: Blob;
    try {
      blob = await loadBulbulCue(cueId, language, requestController.signal);
    } finally {
      if (cueAudioRequestControllerRef.current === requestController) {
        cueAudioRequestControllerRef.current = null;
      }
    }
    if (outputGeneration !== audioOutputGenerationRef.current) return;
    const url = URL.createObjectURL(blob);
    const player = getVoiceAudioPlayer();
    player.preload = "auto";
    player.src = url;
    player.playbackRate = activePlaybackRate;
    cueAudioRef.current = player;
    cueAudioUrlRef.current = url;
    const cueTurnId = activePlaybackTurnRef.current.sequence;
    setPlaybackPhase(cueTurnId, "speaking");
    setBrowserSpeechBusy(true);
    if (wakeWordEnabledRef.current) {
      setWakeWordStatus(cueId === "acknowledgement" ? "acknowledging" : "speaking");
    }
    wakeWordListenerPausedRef.current = true;

    await new Promise<void>((resolve, reject) => {
      let completed = false;
      const timeout = window.setTimeout(() => finish(new Error("Timed out playing the Bulbul cue")), 15_000);
      const finish = (playbackError?: Error, updateState = true) => {
        if (completed) return;
        completed = true;
        window.clearTimeout(timeout);
        player.onended = null;
        player.onerror = null;
        player.pause();
        if (cueAudioRef.current === player) cueAudioRef.current = null;
        if (cueAudioUrlRef.current === url) cueAudioUrlRef.current = null;
        if (url.startsWith("blob:")) URL.revokeObjectURL(url);
        if (updateState && outputGeneration === audioOutputGenerationRef.current) {
          setPlaybackPhase(cueTurnId, "idle");
          setBrowserSpeechBusy(false);
          setWakeWordStatus(wakeWordEnabledRef.current ? "listening" : "idle");
        }
        cueAudioFinishRef.current = null;
        if (playbackError) reject(playbackError);
        else resolve();
      };
      cueAudioFinishRef.current = (updateState = true) => finish(undefined, updateState);
      player.onended = () => finish();
      player.onerror = () => finish(new Error("Could not play the Bulbul cue"));
      void player.play().catch((playError: unknown) => {
        finish(playError instanceof Error ? playError : new Error("Could not start the Bulbul cue"));
      });
    });
  }

  function speakBrowserText(
    text: string,
    requestedLanguage: string = spokenLanguage,
    usePreparedAcknowledgement = false,
    usePreparedBriefingFollowUp = false,
    usePreparedPaused = false,
    usePreparedNextPrompt = false,
  ): Promise<void> {
    if (typeof window === "undefined" || !text.trim()) return Promise.resolve();
    const outputLanguage = voiceVibe === "hinglish" ? "hinglish" : requestedLanguage;
    const cueId: BulbulCueId | null = usePreparedAcknowledgement
      ? "acknowledgement"
      : usePreparedBriefingFollowUp
        ? "full-mail-prompt"
        : usePreparedNextPrompt
          ? "next-mail-prompt"
          : usePreparedPaused
            ? "paused"
            : null;
    if (cueId) {
      const cueLanguage = isPlaybackLanguage(outputLanguage) ? outputLanguage : spokenLanguage;
      return playBulbulCue(cueId, cueLanguage).catch((cueError: unknown) => {
        if ((cueError as Error)?.name === "AbortError") return;
        console.warn("Bulbul cue playback failed; retrying with dynamic Bulbul speech", cueError);
        return speakBrowserText(text, outputLanguage);
      });
    }
    const outputGeneration = stopAudioOutput();
    const requestController = new AbortController();
    audioRequestControllerRef.current = requestController;
    const requestedText = text.trim();
    const browserSpeechTurnId = activePlaybackTurnRef.current.sequence;
    setPlaybackPhase(browserSpeechTurnId, "thinking");
    setBrowserSpeechBusy(true);
    if (wakeWordEnabledRef.current) {
      setWakeWordStatus(usePreparedAcknowledgement ? "acknowledging" : "speaking");
    }
    wakeWordListenerPausedRef.current = true;

    return (async () => {
      try {
        const response = await withRequestTimeout(
          VOICE_REQUEST_TIMEOUT_MS,
          async (signal) => {
            const speechResponse = await trackedVoiceFetch(
              `${API_BASE}/voice/speech`,
              {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                  session_id: sessionIdRef.current,
                  text: requestedText,
                  language: outputLanguage,
                  voice_vibe: voiceVibeRef.current,
                  priority: activeEmail?.bucket ?? "FYI",
                }),
                signal,
              },
              "speech",
              voiceTurnIdRef.current,
              outputLanguage,
            );
            if (!speechResponse.ok) throw await voiceResponseError(speechResponse);
            const speechAudio = await speechResponse.blob();
            if (!speechAudio.size) throw new Error("Bulbul returned empty speech audio");
            return speechAudio;
          },
          requestController.signal,
        );
        if (outputGeneration !== audioOutputGenerationRef.current) return;
        clearVoiceUnavailableNotice();
        const url = URL.createObjectURL(response);
        const player = getVoiceAudioPlayer();
        player.preload = "auto";
        player.src = url;
        player.playbackRate = activePlaybackRate;
        audioRef.current = player;
        audioUrlRef.current = url;
        audioEmailIdRef.current = null;
        setPlaybackPhase(browserSpeechTurnId, "thinking");
        await new Promise<void>((resolve, reject) => {
          let completed = false;
          const timeout = window.setTimeout(
            () => finish(new Error("Timed out playing assistant speech")),
            Math.min(60_000, Math.max(12_000, requestedText.length * 180)),
          );
          const finish = (playbackError?: Error) => {
            if (completed) return;
            completed = true;
            window.clearTimeout(timeout);
            player.onplay = null;
            player.onended = null;
            player.onerror = null;
            player.pause();
            if (audioRef.current === player) audioRef.current = null;
            if (audioUrlRef.current === url) audioUrlRef.current = null;
            if (url.startsWith("blob:")) URL.revokeObjectURL(url);
            if (outputGeneration === audioOutputGenerationRef.current) {
              setPlaybackPhase(browserSpeechTurnId, "idle");
              setBrowserSpeechBusy(false);
              setWakeWordStatus(wakeWordEnabledRef.current ? "listening" : "idle");
            }
            voiceSpeechFinishRef.current = null;
            if (playbackError) reject(playbackError);
            else resolve();
          };
          voiceSpeechFinishRef.current = () => finish();
          player.onplay = () => {
            if (outputGeneration === audioOutputGenerationRef.current) {
              setPlaybackPhase(browserSpeechTurnId, "speaking");
            }
          };
          player.onended = () => finish();
          player.onerror = () => finish(new Error("Could not play assistant speech"));
          void player.play().catch((playError: unknown) => {
            finish(playError instanceof Error ? playError : new Error("Could not start assistant speech"));
          });
        });
      } catch (speechError) {
        if (outputGeneration === audioOutputGenerationRef.current
          && (speechError as Error)?.name !== "AbortError") {
          const unavailable = localizedVoiceUnavailableMessage(outputLanguage, speechError);
          setWakeWordNotice(unavailable);
          setError(unavailable);
        }
        throw speechError;
      } finally {
        if (audioRequestControllerRef.current === requestController) {
          audioRequestControllerRef.current = null;
        }
        if (outputGeneration === audioOutputGenerationRef.current) {
          setPlaybackPhase(browserSpeechTurnId, "idle");
          setBrowserSpeechBusy(false);
        }
      }
    })();
  }

  async function beginWakeCommand() {
    wakeCommandRetryUsedRef.current = false;
    setWakeWordPhase("paused");
    setWakeWordStatus("acknowledging");
    clearVoiceTranscript();
    await speakBrowserText("Yes, go ahead.", languageModeRef.current, true);
    if (!wakeWordEnabledRef.current) return;
    setWakeWordPhase("command");
    setWakeWordStatus("listening");
    playWakeWordChime();
    if (wakeWordCommandTimeoutRef.current !== null) {
      window.clearTimeout(wakeWordCommandTimeoutRef.current);
    }
    wakeWordCommandTimeoutRef.current = window.setTimeout(() => {
      wakeWordCommandTimeoutRef.current = null;
      if (wakeVADRecordingRef.current || wakeVADBusyRef.current) return;
      setWakeWordPhase("wake");
      setWakeWordStatus("listening");
      clearVoiceTranscript();
      setWakeWordNotice("I didn't hear a command. Say 'Hey Mailbox' to try again.");
    }, 15000);
  }

  wakeWordGreetingRef.current = () => {
    void beginWakeCommand();
  };

  async function handleWakeWordInstruction(transcript: string, turnId = ++voiceTurnIdRef.current) {
    if (turnId !== voiceTurnIdRef.current) return;
    let reopenCommandAfterDraft = false;
    let voiceApiFailed = false;
    setVoiceBusy(true);
    setWakeWordStatus("thinking");
    wakeWordListenerPausedRef.current = true;
    setWakeWordNotice("");
    clearVoiceUnavailableNotice();
    if (lastSaarasTranscript !== transcript) setLastSaarasTranscript(transcript);
    setVoiceResult({
      transcript,
      intent: "thinking",
      spoken_reply: "",
      current_email_id: currentEmailId,
    });
    try {
      if (!sessionId) throw new Error("Your private inbox session is not ready yet.");
      const awaitingBriefingCommand = briefingActiveRef.current
        && briefingCheckpointRef.current === "awaiting-command";
      const activeEmailId = awaitingBriefingCommand
        ? activePlaybackTurnRef.current.emailId
        : activeEmail?.id ?? focusEmail?.id ?? null;
      const instantAction = getInstantVoiceAction(
        transcript,
        Boolean(pendingDraft),
        Boolean(activeEmailId),
        awaitingBriefingCommand,
      );
      let result: VoiceAgentResponse;
      if (instantAction) {
        result = {
          action: instantAction,
          email_ids: ["read_full", "repeat", "open_reply_composer"].includes(instantAction) && activeEmailId
            ? [activeEmailId]
            : [],
          draft_body: null,
          language: null,
          spoken_reply: "",
          transcript,
        };
      } else {
        voiceCommandControllerRef.current?.abort();
        voiceSttControllerRef.current?.abort();
        voiceSttControllerRef.current = null;
        const commandController = new AbortController();
        voiceCommandControllerRef.current = commandController;
        try {
          result = await withRequestTimeout(
            VOICE_REQUEST_TIMEOUT_MS,
            async (signal) => {
              const response = await trackedVoiceFetch(
                `${API_BASE}/voice/command`,
                {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({
                    session_id: sessionId,
                    transcript,
                    language: spokenLanguage,
                    voice_vibe: voiceVibeRef.current,
                    active_email_id: activeEmailId,
                    pending_draft: pendingDraft,
                    briefing_followup: awaitingBriefingCommand,
                    last_prompt_type: awaitingBriefingCommand ? "awaiting_command" : null,
                  }),
                  signal,
                },
                "agent",
                turnId,
                spokenLanguage,
              );
              if (!response.ok) throw await voiceResponseError(response);
              const routed = await response.json() as VoiceAgentResponse;
              if (routed.diagnostic_code && !routed.recovered) {
                setWakeWordNotice(localizedVoiceUnavailableMessage(
                  spokenLanguage,
                  new VoiceRequestError("", response.status, routed.diagnostic_code, response.headers.get("X-Voice-Request-Id") ?? undefined),
                ));
              }
              return routed;
            },
            commandController.signal,
          );
          if (turnId !== voiceTurnIdRef.current) return;
          if (!result.diagnostic_code || result.recovered) clearVoiceUnavailableNotice();
        } catch (requestError) {
          voiceApiFailed = true;
          if (turnId === voiceTurnIdRef.current && (requestError as Error)?.name !== "AbortError") {
            setWakeWordNotice(localizedVoiceUnavailableMessage(spokenLanguage, requestError));
          }
          throw requestError;
        } finally {
          if (voiceCommandControllerRef.current === commandController) {
            voiceCommandControllerRef.current = null;
          }
        }
      }
      if (turnId !== voiceTurnIdRef.current) return;
      const resultTranscript = result.transcript || transcript;
      setLastSaarasTranscript(resultTranscript);
      setVoiceResult({
        transcript: resultTranscript,
        intent: result.action,
        spoken_reply: result.spoken_reply,
        current_email_id: activePlaybackTurnRef.current.emailId ?? activeEmailId,
      });

      if (result.action === "open_reply_composer") {
        const composerEmailId = result.email_ids[0] ?? activeEmail?.id ?? focusEmail?.id;
        const composerEmail = emails.find((email) => email.id === composerEmailId);
        if (!composerEmail) {
          await speakBrowserText(localizedSpeechFallback(
            "I couldn't find the active email to reply to.",
            "जवाब देने के लिए सक्रिय ईमेल नहीं मिला।",
            languageModeRef.current,
          ));
          if (turnId !== voiceTurnIdRef.current) return;
          return;
        }
        openReplyComposer(composerEmail);
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      if (result.action === "draft_reply") {
        const draftEmailId = result.email_ids[0];
        const draftBody = result.draft_body?.trim();
        if (pendingDraft && draftEmailId !== pendingDraft.email_id) {
          throw new Error("The voice assistant returned an edit for a different email.");
        }
        if (!draftEmailId || !draftBody || !emails.some((email) => email.id === draftEmailId)) {
          throw new Error("The voice assistant couldn't prepare a reply for the active email.");
        }
        setCurrentEmailId(draftEmailId);
        setInboxZero(false);
        updatePendingDraft({ email_id: draftEmailId, body: draftBody });
        await speakBrowserText(
          result.spoken_reply || localizedSpeechFallback(
            "I drafted a reply. Say 'send it' to save it as a draft, or 'discard' to remove it.",
            "जवाब का मसौदा तैयार है। इसे ड्राफ्ट में रखने के लिए 'सेव' कहें, या हटाने के लिए 'डिस्कार्ड' कहें।",
            languageModeRef.current,
          ),
        );
        if (turnId !== voiceTurnIdRef.current) return;
        if (wakeWordEnabledRef.current) {
          if (wakeWordCommandTimeoutRef.current !== null) {
            window.clearTimeout(wakeWordCommandTimeoutRef.current);
          }
          setWakeWordPhase("command");
          const checkpointAwaitingCommand = briefingActiveRef.current
            && briefingCheckpointRef.current === "awaiting-command";
          if (!checkpointAwaitingCommand) {
            wakeWordCommandTimeoutRef.current = window.setTimeout(() => {
              wakeWordCommandTimeoutRef.current = null;
              if (wakeVADRecordingRef.current || wakeVADBusyRef.current) return;
              setWakeWordPhase("wake");
            }, 6000);
          }
          reopenCommandAfterDraft = true;
        }
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      if (result.action === "read_full") {
        const fullEmailId = result.email_ids[0] ?? activeEmail?.id ?? focusEmail?.id;
        const fullEmail = emails.find((email) => email.id === fullEmailId);
        if (!fullEmail) {
          await speakBrowserText(localizedSpeechFallback(
            "I couldn't find the active email to read in full.",
            "पूरा पढ़ने के लिए सक्रिय ईमेल नहीं मिला।",
            languageModeRef.current,
          ));
          if (turnId !== voiceTurnIdRef.current) return;
          return;
        }
        if (wakeWordCommandTimeoutRef.current !== null) {
          window.clearTimeout(wakeWordCommandTimeoutRef.current);
          wakeWordCommandTimeoutRef.current = null;
        }
        const queueIndex = briefingQueueIdsRef.current.indexOf(fullEmail.id);
        const queuePosition = briefingActiveRef.current && queueIndex >= 0
          ? getBriefingPosition(queueIndex, briefingQueueIdsRef.current.length)
          : undefined;
        setCurrentEmailId(fullEmail.id);
        void playEmail(fullEmail, undefined, languageMode, queuePosition, "full");
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      if (result.action === "repeat") {
        const repeatedEmailId = result.email_ids[0] ?? currentEmailId;
        const repeatedEmail = emails.find((email) => email.id === repeatedEmailId);
        if (!repeatedEmail) {
          await speakBrowserText(localizedSpeechFallback(
            "I couldn't find the active email to repeat.",
            "दोबारा सुनाने के लिए सक्रिय ईमेल नहीं मिला।",
            languageModeRef.current,
          ));
          if (turnId !== voiceTurnIdRef.current) return;
          return;
        }
        const queueIndex = briefingQueueIdsRef.current.indexOf(repeatedEmail.id);
        const queuePosition = briefingActiveRef.current && queueIndex >= 0
          ? getBriefingPosition(queueIndex, briefingQueueIdsRef.current.length)
          : undefined;
        setCurrentEmailId(repeatedEmail.id);
        void playEmail(repeatedEmail, undefined, languageMode, queuePosition);
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      if (result.action === "next_email") {
        if (wakeWordCommandTimeoutRef.current !== null) {
          window.clearTimeout(wakeWordCommandTimeoutRef.current);
          wakeWordCommandTimeoutRef.current = null;
        }
        if (briefingActiveRef.current && currentEmailId) {
          advanceBriefingAfterEmail(currentEmailId);
        } else {
          playAdjacentEmail(1);
        }
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      if (result.action === "previous_email") {
        if (briefingActiveRef.current && currentEmailId) {
          const currentIndex = briefingQueueIdsRef.current.indexOf(currentEmailId);
          const previousIndex = Math.max(currentIndex - 1, 0);
          const previousEmail = emails.find((email) => email.id === briefingQueueIdsRef.current[previousIndex]);
          if (previousEmail && currentIndex >= 0) {
            void playEmail(
              previousEmail,
              undefined,
              languageMode,
              getBriefingPosition(previousIndex, briefingQueueIdsRef.current.length),
            );
          }
        } else {
          playAdjacentEmail(-1);
        }
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      if (result.action === "confirm_send") {
        const confirmedDraft = pendingDraft;
        if (confirmedDraft) {
          const draftEmail = emails.find((email) => email.id === confirmedDraft.email_id);
          if (draftEmail) {
            const subject = draftEmail.subject.trim();
            setReplyDrafts((current) => ({
              ...current,
              [confirmedDraft.email_id]: {
                subject: subject.toLocaleLowerCase().startsWith("re:") ? subject : `Re: ${subject}`,
                body: confirmedDraft.body,
              },
            }));
          }
        }
        updatePendingDraft(null);
        if (result.undo_expires_at && confirmedDraft) {
          setUndoDraftEmailId(confirmedDraft.email_id);
          setUndoDraftExpiresAt(result.undo_expires_at);
          setUndoDraftToast(true);
        }
        await speakBrowserText(result.spoken_reply || localizedSpeechFallback(
          "Saved as a draft. It hasn't been sent.",
          "जवाब ड्राफ्ट में सेव है; यह भेजा नहीं गया है।",
          languageModeRef.current,
        ));
        if (turnId !== voiceTurnIdRef.current) return;
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      if (result.action === "discard_draft") {
        updatePendingDraft(null);
        await speakBrowserText(result.spoken_reply || localizedSpeechFallback(
          "Okay, I discarded that reply draft.",
          "ठीक है, जवाब का ड्राफ्ट हटा दिया है।",
          languageModeRef.current,
        ));
        if (turnId !== voiceTurnIdRef.current) return;
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      if (result.action === "stop") {
        stopBriefingPlayback();
        await speakBrowserText(
          localizedSpeechFallback("Paused.", "रोक दिया।", languageModeRef.current),
          languageModeRef.current,
          false,
          false,
          true,
        );
        if (turnId !== voiceTurnIdRef.current) return;
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      if (result.action === "change_language") {
        if (!result.language || !isPlaybackLanguage(result.language)) {
          throw new Error("The requested playback language is not supported.");
        }
        handleLanguageChange(result.language);
        await speakBrowserText(
          result.spoken_reply || localizedSpeechFallback(
            `Language changed to ${PLAYBACK_LANGUAGES.find((item) => item.code === result.language)?.label ?? result.language}.`,
            "भाषा बदल दी गई है।",
            isPlaybackLanguage(result.language) ? result.language : languageModeRef.current,
          ),
          result.language,
        );
        if (turnId !== voiceTurnIdRef.current) return;
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      if (result.action === "speak_reply") {
        await speakBrowserText(result.spoken_reply || localizedSpeechFallback(
          "I couldn't understand that. Could you say it another way?",
          "मैं समझ नहीं पाया। कृपया इसे दूसरे तरीके से कहें।",
          languageModeRef.current,
        ));
        if (turnId !== voiceTurnIdRef.current) return;
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      if (result.spoken_reply) {
        await speakBrowserText(result.spoken_reply);
        if (turnId !== voiceTurnIdRef.current) return;
      }
      if (result.action === "play_all") {
        startBriefing();
        if (readyBriefingEmails.length === 0 && !result.spoken_reply) {
          await speakBrowserText(localizedSpeechFallback(
            "You don't have any emails ready to hear.",
            "सुनने के लिए कोई ईमेल तैयार नहीं है।",
            languageModeRef.current,
          ));
          if (turnId !== voiceTurnIdRef.current) return;
        }
        console.log("[wake-vad] action executed", result.action);
        return;
      }

      const requestedIds = new Set(result.email_ids);
      const noiseTerm = "(?:noise|spam|promo(?:tional)?|junk|marketing)";
      const explicitlySkipsNoise = new RegExp(`\\b(?:skip|ignore|exclude|without|avoid|don’t|don't)\\b.{0,35}\\b${noiseTerm}\\b`, "i").test(transcript)
        || /(?:स्पैम|प्रचार|जंक).{0,24}(?:छोड़|मत|नहीं)/i.test(transcript);
      const explicitlyInspectsNoise = !explicitlySkipsNoise && (
        new RegExp(`\\b(?:read|inspect|play|show|include|listen to|tell me about|what(?:'s| is) in)\\b.{0,40}\\b${noiseTerm}\\b`, "i").test(transcript)
        || /(?:स्पैम|प्रचार|जंक).{0,24}(?:पढ़|देख|सुन|दिखा)/i.test(transcript)
      );
      const playableEmails = emails.filter((email) => (!email.status || email.status === "ready")
        && requestedIds.has(email.id)
        && (email.bucket !== "NOISE" || explicitlyInspectsNoise || !skipNoise));
      const playableIds = playableEmails
        .filter((email) => requestedIds.has(email.id))
        .map((email) => email.id);
      if (playableIds.length) {
        const inspectNoise = explicitlyInspectsNoise && playableEmails.some((email) => email.bucket === "NOISE");
        startBriefing(playableIds, inspectNoise);
      } else if (!result.spoken_reply) {
        await speakBrowserText(localizedSpeechFallback(
          "I couldn't find any matching emails that are ready to play.",
          "चलाने के लिए कोई मेल खाता ईमेल नहीं मिला।",
          languageModeRef.current,
        ));
        if (turnId !== voiceTurnIdRef.current) return;
      }
      console.log("[wake-vad] action executed", result.action);
    } catch (commandError) {
      if (turnId === voiceTurnIdRef.current && !voiceApiFailed && (commandError as Error)?.name !== "AbortError") {
        setWakeWordNotice(VOICE_STATUS_COPY[spokenLanguage].retry);
      }
    } finally {
      if (turnId === voiceTurnIdRef.current) {
        setVoiceBusy(false);
        setWakeWordStatus(wakeWordEnabledRef.current ? "listening" : "idle");
        const checkpointState = briefingActiveRef.current ? briefingCheckpointRef.current : "idle";
        if (checkpointState === "awaiting-command") setWakeWordPhase("command");
        else if (checkpointState === "drafting") setWakeWordPhase("paused");
        else if (!reopenCommandAfterDraft) setWakeWordPhase("wake");
        scheduleVoiceTranscriptClear(turnId);
      }
    }
  }

  wakeWordInstructionRef.current = handleWakeWordInstruction;

  function toggleWakeWord() {
    if (wakeWordEnabled) {
      voiceTurnIdRef.current += 1;
      voiceCommandControllerRef.current?.abort();
      voiceCommandControllerRef.current = null;
      voiceSttControllerRef.current?.abort();
      voiceSttControllerRef.current = null;
      clearVoiceTranscript();
      setWakeVADRecording(false);
      setWakeVADBusy(false);
      setVoiceBusy(false);
      setWakeWordEnabled(false);
      setWakeWordPhase("wake");
      setWakeWordStatus("idle");
      return;
    }
    if (typeof navigator.mediaDevices?.getUserMedia !== "function" || typeof MediaRecorder === "undefined" || !("AudioContext" in window)) {
      setWakeWordSupported(false);
      setWakeWordNotice("Hands-free voice detection is not supported in this browser.");
      return;
    }
    setWakeWordError("");
    setWakeWordSupported(true);
    setWakeWordNotice("");
    setWakeWordPhase("wake");
    setWakeWordStatus("listening");
    try {
      let context = wakeVADAudioContextRef.current;
      if (!context || context.state === "closed") {
        context = new window.AudioContext();
        wakeVADAudioContextRef.current = context;
      }
      if (context.state !== "running") {
        void context.resume().catch((resumeError: unknown) => {
          console.debug("[wake-vad] audio context resume failed", resumeError);
        });
      }
    } catch (audioContextError) {
      console.debug("[wake-vad] audio context setup failed", audioContextError);
    }
    setWakeWordEnabled(true);
  }

  async function uploadDictateReply(email: EmailRecord, recording: Blob | File) {
    if (!sessionId) return;
    const requestId = ++replyDictationRequestIdRef.current;
    const replyLanguage = (replyLanguages[email.id] ?? "hi-IN") as PlaybackLanguage;
    setDictatingIds((current) => ({ ...current, [email.id]: true }));
    setReplyError("");
    clearVoiceUnavailableNotice();
    try {
      const file = recording instanceof File
        ? recording
        : new File([recording], `reply.${audioExtension(recording.type)}`, {
            type: recording.type || "audio/webm",
          });
      const form = new FormData();
      form.append("audio", file);
      form.append("language_code", replyLanguage);
      form.append("mode", "codemix");
      form.append("session_id", sessionId);
      const result = await withRequestTimeout(
        VOICE_REQUEST_TIMEOUT_MS,
        async (signal) => {
          const response = await trackedVoiceFetch(
            `${API_BASE}/voice/dictate`,
            { method: "POST", body: form, signal },
            "dictate",
            voiceTurnIdRef.current,
            replyLanguage,
          );
          if (!response.ok) throw await voiceResponseError(response);
          const dictateResult = await response.json() as DictateResponse;
          if (!dictateResult.text.trim() || (dictateResult.confidence !== undefined && dictateResult.confidence < 0.35)) {
            throw new VoiceRequestError("", 422);
          }
          return dictateResult;
        },
      );
      if (requestId !== replyDictationRequestIdRef.current) return;
      clearVoiceUnavailableNotice();
      setLastSaarasTranscript(result.text.trim());
      setReplyTexts((current) => ({ ...current, [email.id]: result.text.trim() }));
      setReplyDrafts((current) => {
        const next = { ...current };
        delete next[email.id];
        return next;
      });
    } catch (dictateError) {
      if (requestId === replyDictationRequestIdRef.current) {
        setReplyError(dictateError instanceof VoiceRequestError && dictateError.status === 422
          ? VOICE_STATUS_COPY[replyLanguage].retry
          : localizedVoiceUnavailableMessage(replyLanguage, dictateError));
      }
    } finally {
      if (requestId === replyDictationRequestIdRef.current) {
        setDictatingIds((current) => ({ ...current, [email.id]: false }));
      }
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
      setReplyError("Audio recording is not supported by this browser.");
      return;
    }
    setReplyError("");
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
        else setReplyError("No reply audio was recorded. Try again.");
      };
      recorder.start();
      setReplyRecordingId(email.id);
    } catch (recordError) {
      replyStreamRef.current?.getTracks().forEach((track) => track.stop());
      replyStreamRef.current = null;
      setReplyError(recordError instanceof Error ? recordError.message : "Microphone permission was denied.");
    }
  }

  async function uploadVoiceCommand(blob: Blob) {
    if (!sessionId) return;
    const turnId = ++voiceTurnIdRef.current;
    let commandCallFailed = false;
    voiceCommandControllerRef.current?.abort();
    voiceSttControllerRef.current?.abort();
    voiceSttControllerRef.current = null;
    const commandController = new AbortController();
    voiceCommandControllerRef.current = commandController;
    setVoiceBusy(true);
    setError("");
    setWakeWordNotice("");
    clearVoiceUnavailableNotice();
    try {
      const extension = audioExtension(blob.type);
      const audioFile = new File([blob], `voice-command.${extension}`, {
        type: blob.type || "audio/webm",
      });
      const form = new FormData();
      form.append("audio", audioFile);
      form.append("language_code", spokenLanguage);
      form.append("mode", "codemix");
      form.append("session_id", sessionId);
      let result: DictateResponse;
      try {
        result = await withRequestTimeout(
          VOICE_REQUEST_TIMEOUT_MS,
          async (signal) => {
            const response = await trackedVoiceFetch(
              `${API_BASE}/voice/dictate`,
              { method: "POST", body: form, signal },
              "stt",
              turnId,
              spokenLanguage,
            );
            if (!response.ok) throw await voiceResponseError(response);
            const dictateResult = await response.json() as DictateResponse;
            if (dictateResult.confidence !== undefined && dictateResult.confidence < 0.35) {
              throw new VoiceRequestError("", 422);
            }
            return dictateResult;
          },
          commandController.signal,
        );
      } catch (requestError) {
        commandCallFailed = true;
        throw requestError;
      }
      if (turnId !== voiceTurnIdRef.current) return;
      clearVoiceUnavailableNotice();
      const transcript = result.text.trim();
      if (!transcript) throw new VoiceRequestError("", 422);
      setLastSaarasTranscript(transcript);
      await handleWakeWordInstruction(transcript, turnId);
    } catch (voiceError) {
      if (turnId === voiceTurnIdRef.current && (voiceError as Error)?.name !== "AbortError") {
        const isRetryableTranscript = voiceError instanceof VoiceRequestError && voiceError.status === 422;
        const message = isRetryableTranscript
          ? VOICE_STATUS_COPY[spokenLanguage].retry
          : localizedVoiceUnavailableMessage(spokenLanguage, voiceError);
        if (commandCallFailed || isRetryableTranscript) setWakeWordNotice(message);
        setError(message);
      }
    } finally {
      if (voiceCommandControllerRef.current === commandController) {
        voiceCommandControllerRef.current = null;
      }
      if (turnId === voiceTurnIdRef.current) setVoiceBusy(false);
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

  function chooseDashboardView(view: "inbox" | "briefings" | "drafts", filter: QueueFilter = "ALL") {
    setDashboardView(view);
    setActiveFilter(filter);
  }

  async function archiveEmail(email: EmailRecord) {
    if (!sessionId) {
      setError("Your private inbox session is not ready yet.");
      return;
    }
    try {
      const response = await authorizedFetch(
        `${API_BASE}/inbox/${encodeURIComponent(email.id)}/archive?session_id=${encodeURIComponent(sessionId)}`,
        { method: "POST" },
      );
      if (!response.ok) throw new Error(await responseError(response));
      setArchivedEmailIds((current) => current.includes(email.id) ? current : [...current, email.id]);
      setCounts((current) => ({
        ...current,
        [email.bucket]: Math.max(0, current[email.bucket] - 1),
      }));
      setError("");
      if (email.id === currentEmailId) {
        audioRef.current?.pause();
        setCurrentEmailId(filteredDashboardEmails.find((candidate) => candidate.id !== email.id)?.id ?? null);
      }
    } catch (archiveError) {
      setError(archiveError instanceof Error ? archiveError.message : "Could not archive this email.");
    }
  }

  function markEmailDone(email: EmailRecord) {
    setDoneEmailIds((current) => current.includes(email.id) ? current : [...current, email.id]);
    if (email.id === currentEmailId) {
      audioRef.current?.pause();
      const nextEmail = filteredDashboardEmails.find((candidate) => candidate.id !== email.id && !doneEmailIds.includes(candidate.id));
      setCurrentEmailId(nextEmail?.id ?? null);
    }
  }

  function handleLanguageChange(value: PlaybackLanguage) {
    setLanguageMode(value);
    if (activeEmail) void localizeEmail(activeEmail, value);
  }

  function runAssistantChip(command: "urgent" | "draft" | "next" | "archive") {
    if (command === "urgent") {
      const urgentEmail = emails.find((email) => email.bucket === "URGENT" && (!email.status || email.status === "ready"));
      setDashboardView("inbox");
      setActiveFilter("URGENT");
      if (urgentEmail) {
        setCurrentEmailId(urgentEmail.id);
        void playEmail(urgentEmail);
      }
      return;
    }
    if (!activeEmail) return;
    if (command === "draft") openReplyComposer(activeEmail);
    else if (command === "next") void runVoiceCommandChip("next");
    else void archiveEmail(activeEmail);
  }

  return (
    <main className="mailbox-shell min-h-screen px-4 py-6 pb-36 sm:px-8 sm:py-10 sm:pb-36" data-voice-state={voiceAuraState}>
      <div className="ambient-mesh" aria-hidden="true">
        <span className="ambient-layer ambient-idle" />
        <span className="ambient-layer ambient-listening" />
        <span className="ambient-layer ambient-thinking" />
        <span className="ambient-layer ambient-speaking" />
      </div>
      <div className="holiday-snow" aria-hidden="true">
        <span className="snow-layer snow-layer-near" />
        <span className="snow-layer snow-layer-far" />
      </div>
      {courierDropFlight && theme === "holiday" && (
        <div className="courier-drop-layer" aria-hidden="true">
          <div
            key={courierDropFlight.emailId}
            className="courier-drop-envelope"
            style={{
              left: courierDropFlight.startX,
              top: courierDropFlight.startY,
              "--drop-arc-x": `${courierDropFlight.arcX}px`,
              "--drop-arc-y": `${courierDropFlight.arcY}px`,
              "--drop-settle-x": `${courierDropFlight.settleX}px`,
              "--drop-settle-y": `${courierDropFlight.settleY}px`,
              "--drop-delta-x": `${courierDropFlight.deltaX}px`,
              "--drop-delta-y": `${courierDropFlight.deltaY}px`,
            } as CSSProperties}
          >
            <svg viewBox="0 0 36 26" focusable="false">
              <rect x="1.5" y="2.5" width="33" height="21" rx="4" fill="#fff4d8" stroke="#d5a653" strokeWidth="1.5" />
              <path d="m3 5 15 11L33 5" fill="none" stroke="#bf8d43" strokeLinecap="round" strokeLinejoin="round" strokeWidth="1.6" />
            </svg>
          </div>
        </div>
      )}
      <div className="legacy-dashboard relative z-10 mx-auto max-w-6xl">
        <header className="mb-10 flex flex-col gap-6 sm:flex-row sm:items-center sm:justify-between">
          <div className="flex items-center gap-3">
            <div className="brand-mark flex h-12 w-12 items-center justify-center rounded-2xl bg-[#176f50] text-xl font-bold text-white shadow-lg shadow-emerald-900/15">
              m
            </div>
            <div>
              <p className="text-xl font-bold tracking-tight">mailbox</p>
              <p className="text-sm text-[#718078]">A calmer, voice-first inbox</p>
            </div>
          </div>
          <div className="flex flex-wrap gap-3">
            <div className="theme-toggle" role="group" aria-label="Choose visual theme">
              <button
                aria-pressed={theme === "holiday"}
                className={theme === "holiday" ? "is-active" : ""}
                onClick={() => setTheme("holiday")}
                type="button"
              >
                <span aria-hidden="true">✦</span> Holiday
              </button>
              <button
                aria-pressed={theme === "obsidian"}
                className={theme === "obsidian" ? "is-active" : ""}
                onClick={() => setTheme("obsidian")}
                type="button"
              >
                Obsidian
              </button>
            </div>
            <button
              aria-expanded={clearConfirmationOpen}
              aria-label="Clear my inbox data"
              className="privacy-clear-button"
              disabled={!sessionId || clearingInbox}
              onClick={() => {
                setError("");
                setClearConfirmationOpen((open) => !open);
              }}
              type="button"
            >
              <svg aria-hidden="true" viewBox="0 0 24 24" fill="none">
                <path d="M4 7h16M10 11v6m4-6v6M6 7l1 13h10l1-13M9 7V4h6v3" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
              Clear data
            </button>
            <button
              aria-pressed={soundEnabled}
              aria-label={soundEnabled ? "Mute interface sounds" : "Enable interface sounds"}
              className={`sound-toggle rounded-xl border border-[#dce4dc] px-3 py-3 text-xs font-semibold ${soundEnabled ? "is-enabled" : ""}`}
              onClick={toggleInterfaceSounds}
              type="button"
            >
              <span aria-hidden="true">{soundEnabled ? "♪" : "◌"}</span> Sound {soundEnabled ? "on" : "off"}
            </button>
            <button
              className="rounded-xl border border-[#dce4dc] bg-white px-4 py-3 text-sm font-semibold text-[#33423a] transition hover:border-[#9db6a6] disabled:cursor-wait disabled:opacity-60"
              disabled={queueLoading || !sessionId}
              onClick={() => void refreshQueue().catch((refreshError: unknown) => setError(String(refreshError)))}
              type="button"
            >
              {queueLoading ? "Refreshing…" : "Refresh inbox"}
            </button>
            <span className="inline-flex items-center gap-2 self-center px-1 text-xs font-medium text-[#53645a]" aria-label="Inbox updates live every 15 seconds">
              <span className="live-dot h-2 w-2 rounded-full bg-emerald-500 shadow-[0_0_0_3px_rgba(16,185,129,0.12)]" aria-hidden="true" />
              Live
            </span>
          </div>
        </header>

        {clearConfirmationOpen && (
          <section className="privacy-confirmation" aria-label="Confirm inbox deletion">
            <p>Delete all emails for this session?</p>
            <div className="flex items-center gap-2">
              <button
                className="privacy-confirm-cancel"
                disabled={clearingInbox}
                onClick={() => setClearConfirmationOpen(false)}
                type="button"
              >
                Cancel
              </button>
              <button
                className="privacy-confirm-clear"
                disabled={clearingInbox}
                onClick={() => void clearInboxData()}
                type="button"
              >
                {clearingInbox ? "Clearing…" : "Clear"}
              </button>
            </div>
          </section>
        )}

        {privacyToast && <div className="privacy-toast" role="status" aria-live="polite">{privacyToast}</div>}

        <section className="hero-panel" aria-label="Voice-first inbox">
          <div className="hero-copy relative z-10">
            <p className="mb-3 text-[10px] font-bold uppercase tracking-[0.22em] text-emerald-300">Your inbox, in focus</p>
            <h1>Less inbox. More signal.</h1>
            <p className="mt-3">A calm, priority-ranked listening queue—so the messages that matter find their way to you.</p>
          </div>
          <div className="hero-voice-controls">
            <div
              className={`courier-aura-stage ${theme === "holiday" ? "is-holiday" : ""}`}
              data-catching={courierCatching ? "true" : "false"}
              data-state={courierState}
            >
              {theme === "holiday" && (
                <div className="holiday-courier" role="img" aria-label={`Holiday courier sack with ${courierUnreadCount} unread ${courierUnreadCount === 1 ? "email" : "emails"}`}>
                  <svg viewBox="0 0 300 210" aria-hidden="true">
                    <defs>
                      <radialGradient id="courier-moon-halo">
                        <stop offset="0%" stopColor="#f8d993" stopOpacity=".29" />
                        <stop offset="56%" stopColor="#e5b969" stopOpacity=".1" />
                        <stop offset="100%" stopColor="#e5b969" stopOpacity="0" />
                      </radialGradient>
                      <radialGradient id="courier-sack-glow">
                        <stop offset="0%" stopColor="#ffd27b" stopOpacity=".72" />
                        <stop offset="52%" stopColor="#f0ad43" stopOpacity=".28" />
                        <stop offset="100%" stopColor="#ffcf70" stopOpacity="0" />
                      </radialGradient>
                      <linearGradient id="courier-sack-leather" x1=".1" x2=".95" y1=".1" y2=".9">
                        <stop offset="0%" stopColor="#e4bd77" />
                        <stop offset="27%" stopColor="#bd8846" />
                        <stop offset="68%" stopColor="#986337" />
                        <stop offset="100%" stopColor="#65432c" />
                      </linearGradient>
                      <linearGradient id="courier-sack-highlight" x1="0" x2="1" y1="0" y2="1">
                        <stop offset="0%" stopColor="#ffe2a0" stopOpacity=".8" />
                        <stop offset="100%" stopColor="#c08a47" stopOpacity="0" />
                      </linearGradient>
                      <radialGradient id="courier-sack-opening" cx="50%" cy="43%" r="65%">
                        <stop offset="0%" stopColor="#ffcf68" />
                        <stop offset="49%" stopColor="#d78032" />
                        <stop offset="100%" stopColor="#5a3024" />
                      </radialGradient>
                      <linearGradient id="courier-suit-velvet" x1=".12" x2=".88" y1="0" y2="1">
                        <stop offset="0%" stopColor="#ef4444" />
                        <stop offset="35%" stopColor="#dc2626" />
                        <stop offset="73%" stopColor="#a71925" />
                        <stop offset="100%" stopColor="#7f1d1d" />
                      </linearGradient>
                      <linearGradient id="courier-suit-fold" x1="0" x2="1" y1="0" y2="1">
                        <stop offset="0%" stopColor="#ff7770" stopOpacity=".65" />
                        <stop offset="100%" stopColor="#8f1722" stopOpacity=".08" />
                      </linearGradient>
                      <linearGradient id="courier-skin" x1=".1" x2=".9" y1="0" y2="1">
                        <stop offset="0%" stopColor="#ffe0bd" />
                        <stop offset="48%" stopColor="#f2bd91" />
                        <stop offset="100%" stopColor="#d88e6f" />
                      </linearGradient>
                      <linearGradient id="courier-fur" x1="0" x2=".8" y1="0" y2="1">
                        <stop offset="0%" stopColor="#fffdf5" />
                        <stop offset="58%" stopColor="#f4ead7" />
                        <stop offset="100%" stopColor="#d9c9ae" />
                      </linearGradient>
                      <linearGradient id="courier-gold" x1="0" x2="1" y1="0" y2="1">
                        <stop offset="0%" stopColor="#fff0b0" />
                        <stop offset="42%" stopColor="#e9b955" />
                        <stop offset="100%" stopColor="#a96824" />
                      </linearGradient>
                      <linearGradient id="courier-envelope-paper" x1="0" x2="1" y1="0" y2="1">
                        <stop offset="0%" stopColor="#fff9e8" />
                        <stop offset="100%" stopColor="#e8cb95" />
                      </linearGradient>
                      <pattern id="courier-fur-stitch" width="9" height="8" patternUnits="userSpaceOnUse">
                        <circle cx="2" cy="3" r=".75" fill="#fff" fillOpacity=".6" />
                        <circle cx="7" cy="6" r=".55" fill="#b9a98e" fillOpacity=".32" />
                      </pattern>
                      <filter id="courier-soft-shadow" x="-25%" y="-25%" width="150%" height="160%">
                        <feGaussianBlur in="SourceAlpha" stdDeviation="3.2" result="blur" />
                        <feOffset dy="3" result="offset" />
                        <feComponentTransfer><feFuncA type="linear" slope=".3" /></feComponentTransfer>
                        <feMerge><feMergeNode /><feMergeNode in="SourceGraphic" /></feMerge>
                      </filter>
                      <filter id="courier-amber-glow" x="-80%" y="-80%" width="260%" height="260%">
                        <feGaussianBlur stdDeviation="4" result="blur" />
                        <feMerge><feMergeNode in="blur" /><feMergeNode in="SourceGraphic" /></feMerge>
                      </filter>
                    </defs>

                    <ellipse className="courier-moon-halo" cx="146" cy="105" rx="145" ry="103" fill="url(#courier-moon-halo)" />
                    <path className="courier-sparkle courier-star-one" d="m27 63 2.2 5.1 5.1 2.2-5.1 2.2-2.2 5.1-2.2-5.1-5.1-2.2 5.1-2.2 2.2-5.1Z" fill="#fff0c4" />
                    <path className="courier-sparkle courier-star-two" d="m178 39 1.7 3.8 3.8 1.7-3.8 1.7-1.7 3.8-1.7-3.8-3.8-1.7 3.8-1.7 1.7-3.8Z" fill="#ffe2a2" />
                    <path className="courier-sparkle courier-star-three" d="m286 106 1.8 4.1 4.1 1.8-4.1 1.8-1.8 4.1-1.8-4.1-4.1-1.8 4.1-1.8 1.8-4.1Z" fill="#fff0c4" />
                    <ellipse className="courier-sack-glow" cx="228" cy="164" rx="69" ry="49" fill="url(#courier-sack-glow)" filter="url(#courier-amber-glow)" />

                    <g className="courier-sack" filter="url(#courier-soft-shadow)">
                      <path d="M194 149c5-12 16-18 29-15 11-7 25-4 31 5 13 3 22 14 23 28 6 13 2 28-10 36-16 10-49 10-69 1-16-7-22-21-17-36 1-8 5-14 13-19Z" fill="url(#courier-sack-leather)" stroke="#f0cc8a" strokeOpacity=".8" strokeWidth="2" />
                      <path d="M195 157c8-13 15-17 26-18-8 8-11 20-9 31 2 12 7 23 16 33-16-1-28-6-35-14-8-10-7-22 2-32Z" fill="url(#courier-sack-highlight)" opacity=".52" />
                      <path d="M201 162c-4 10-2 21 5 29m53-31c6 10 6 19 1 28m-42-43c9 4 22 4 33-1" fill="none" stroke="#704729" strokeOpacity=".63" strokeLinecap="round" strokeWidth="1.5" />
                      <path d="M194 149c8-9 19-12 29-8 12-7 26-4 32 3 9 2 16 7 20 15-14-5-26-6-39-3-16 4-29 3-44-7Z" fill="#a76e3c" stroke="#f2d18f" strokeWidth="2" />
                      <ellipse cx="229" cy="157" rx="33" ry="10.5" fill="url(#courier-sack-opening)" stroke="#f5cf83" strokeWidth="2.3" />
                      <ellipse cx="229" cy="157" rx="24" ry="5.8" fill="#613321" opacity=".62" />
                      {courierUnreadCount > 0 && (
                        <g className="courier-sack-peek">
                          <path d="M205 155v-13q0-2 2-2h16v15Z" fill="url(#courier-envelope-paper)" stroke="#d5a653" strokeWidth="1" />
                          <path d="m207 142 8 6 7-6" fill="none" stroke="#c58f42" strokeWidth="1" />
                          <path d="M226 154v-17q0-2 2-2h18q2 0 2 2v17Z" fill="#fff8e9" stroke="#d5a653" strokeWidth="1" />
                          <path d="m228 137 9 7 9-7" fill="none" stroke="#bf8d43" strokeWidth="1" />
                          <path d="M240 155v-11q0-2 2-2h12v13Z" fill="#f6e5c2" stroke="#d5a653" strokeWidth="1" />
                        </g>
                      )}
                      <path d="M196 151c15 8 48 10 66 1" fill="none" stroke="#ffe2a2" strokeOpacity=".9" strokeLinecap="round" strokeWidth="2.4" />
                      <path d="M197 153c12 6 19 7 31 7 13 0 23-2 33-7" fill="none" stroke="#734a2c" strokeOpacity=".72" strokeDasharray="1.3 3.2" strokeLinecap="round" strokeWidth="1.2" />
                      <path d="M191 177c17 10 48 13 76 2m-55 14c-7-2-12-5-16-9m51 12c9-3 15-7 19-13" fill="none" stroke="#f3d08e" strokeOpacity=".58" strokeLinecap="round" strokeWidth="1.3" />
                      <path d="M211 139c-7-4-10-9-8-13 5 3 10 4 15 4 8-1 15-3 21-1 5 2 9 6 10 11" fill="none" stroke="url(#courier-gold)" strokeLinecap="round" strokeWidth="2.6" />
                      <path d="M216 131c2-4 5-6 9-7 3 0 6 2 8 4l-6 5-7 1Z" fill="url(#courier-gold)" stroke="#ffe5a0" strokeWidth="1" />
                      <path className="courier-sack-mark" d="m233 174 2.4 4.7 5.2.8-3.8 3.6.9 5.1-4.7-2.4-4.7 2.4.9-5.1-3.8-3.6 5.2-.8 2.4-4.7Z" fill="#ffe9b2" opacity=".85" />
                    </g>

                    <g className="courier-santa">
                      <ellipse cx="93" cy="195" rx="71" ry="7" fill="#050a12" opacity=".24" />
                      <path d="M43 169c-3 9-1 16 7 19 8 2 16-1 21-7l-6-12Zm54 0c-2 8 1 15 9 18 8 2 16-2 20-8l-8-12Z" fill="#33231f" stroke="#d7b889" strokeWidth="1.5" />
                      <path d="M49 179c7 3 14 1 20-4m39 4c6 2 12 0 17-4" fill="none" stroke="#76513a" strokeLinecap="round" strokeWidth="2" />

                      <path d="M43 117c6-12 19-18 39-18 24 0 42 13 47 33l-4 38c-16 14-48 18-75 7-11-4-16-14-15-27l8-33Z" fill="url(#courier-suit-velvet)" stroke="#ff9182" strokeOpacity=".52" strokeWidth="1.7" />
                      <path d="M52 119c10-9 18-12 31-12-11 17-13 35-8 56 2 7 5 12 10 17-14 0-25-3-34-9-7-5-9-14-7-23l8-29Z" fill="url(#courier-suit-fold)" />
                      <path d="M107 110c11 7 18 18 20 33l-3 27c-8 7-17 11-28 13 8-15 10-31 7-48-1-9-3-17-7-24Z" fill="#7f1d1d" opacity=".34" />
                      <path d="M76 104c8 7 21 8 30 1l8 14c-10 10-31 11-44 1Z" fill="url(#courier-fur)" stroke="#fff8e8" strokeWidth="1.5" />
                      <path d="M76 104c8 7 21 8 30 1l8 14c-10 10-31 11-44 1Z" fill="url(#courier-fur-stitch)" opacity=".48" />

                      <path d="M51 159c14 8 38 11 63 1l4 14c-20 11-48 11-69 1Z" fill="#42291f" stroke="#d4a970" strokeWidth="1.3" />
                      <path d="M81 158c9 2 17 1 25-1l4 16c-9 3-18 4-27 3Z" fill="url(#courier-gold)" stroke="#fff0b3" strokeWidth="1.5" />
                      <path d="M86 162h14v9H86z" fill="#73502e" stroke="#f6d78e" strokeWidth="1" />
                      <circle cx="93" cy="166.5" r="1.5" fill="#fff0b3" />
                      <path d="M53 167c7 3 13 5 19 5m48-9-7 4" fill="none" stroke="#f88474" strokeOpacity=".7" strokeLinecap="round" strokeWidth="2" />
                      <path d="M51 177c15 6 40 9 60 2" fill="none" stroke="url(#courier-fur)" strokeLinecap="round" strokeWidth="6" />
                      <path d="M51 177c15 6 40 9 60 2" fill="none" stroke="url(#courier-fur-stitch)" strokeLinecap="round" strokeWidth="5" opacity=".6" />

                      <path d="M49 119c-12 7-19 18-22 33l-5 11c-2 6 1 11 7 12l8 1c6 0 9-4 10-9l7-21c4-8 8-12 14-15Z" fill="url(#courier-suit-velvet)" stroke="#ff9182" strokeOpacity=".5" strokeWidth="1.5" />
                      <path d="M25 158c-3 4-4 8-3 12 1 5 5 7 10 7l7-1c4-1 6-4 5-8l-2-7c-5 2-11 2-17-3Z" fill="url(#courier-fur)" stroke="#fff6e3" strokeWidth="1.5" />
                      <path d="M25 158c-3 4-4 8-3 12 1 5 5 7 10 7l7-1c4-1 6-4 5-8l-2-7c-5 2-11 2-17-3Z" fill="url(#courier-fur-stitch)" opacity=".52" />
                      <path d="M26 166c-6 0-8 5-5 10 2 4 7 5 12 3 4-1 7-5 7-9-5 1-10 0-14-4Z" fill="url(#courier-suit-velvet)" stroke="#f39279" strokeWidth="1.2" />
                      <path d="M30 170c2 2 4 3 7 2" fill="none" stroke="#ffb79b" strokeLinecap="round" strokeWidth="1.5" />

                      <g className="courier-wave-arm">
                        <path d="M119 119c11 3 20 11 25 23l11 12c4 5 2 11-3 14l-7 4c-5 2-10 0-12-5l-11-17c-7-5-13-8-19-9Z" fill="url(#courier-suit-velvet)" stroke="#ff9584" strokeOpacity=".55" strokeWidth="1.6" />
                        <path d="M145 148c5 1 10-1 14-5l5 8c2 4 0 8-4 11l-8 5c-4 2-8 0-10-4l-3-8Z" fill="url(#courier-fur)" stroke="#fff5e0" strokeWidth="1.5" />
                        <path d="M145 148c5 1 10-1 14-5l5 8c2 4 0 8-4 11l-8 5c-4 2-8 0-10-4l-3-8Z" fill="url(#courier-fur-stitch)" opacity=".48" />
                        <path d="M153 146c1-8 6-13 12-12 5 0 8 4 7 9l-2 9c-1 6-6 9-12 8-5-1-8-5-7-9Z" fill="url(#courier-skin)" stroke="#ca805e" strokeWidth="1.4" />
                        <path d="M161 145c2-2 5-2 7 0m-9 5c2-2 5-2 7 0" fill="none" stroke="#d28b69" strokeLinecap="round" strokeWidth="1.1" />
                      </g>

                      <g className="courier-head">
                        <path d="M61 70c-2-17 6-32 21-37 18-6 36 4 40 21 4 16-4 34-17 40-17 8-39-2-44-24Z" fill="url(#courier-skin)" stroke="#ffe2c4" strokeOpacity=".75" strokeWidth="1.5" />
                        <path d="M67 52c4-14 17-22 31-20 12 2 19 10 21 21-7-4-14-5-20-4-10 1-19 7-28 10Z" fill="#713b2c" />
                        <path d="M72 45c8-9 23-14 35-7" fill="none" stroke="#b36b48" strokeLinecap="round" strokeWidth="3" opacity=".58" />
                        <ellipse className="courier-cheek" cx="70" cy="75" rx="8" ry="4.2" fill="#e98d7e" opacity=".34" />
                        <ellipse className="courier-cheek" cx="111" cy="75" rx="8" ry="4.2" fill="#e98d7e" opacity=".34" />
                        <g className="courier-eyes">
                          <g className="courier-eye">
                            <ellipse cx="81" cy="68" rx="3.4" ry="4.2" fill="#fffaf0" />
                            <circle cx="82" cy="68" r="2.1" fill="#4b352a" />
                            <circle cx="82.7" cy="67.1" r=".72" fill="#fff" />
                          </g>
                          <g className="courier-eye">
                            <ellipse cx="103" cy="68" rx="3.4" ry="4.2" fill="#fffaf0" />
                            <circle cx="104" cy="68" r="2.1" fill="#4b352a" />
                            <circle cx="104.7" cy="67.1" r=".72" fill="#fff" />
                          </g>
                        </g>
                        <g className="courier-spectacles" fill="none" stroke="url(#courier-gold)" strokeWidth="2.2">
                          <circle cx="81" cy="68" r="10.3" />
                          <circle cx="103" cy="68" r="10.3" />
                          <path d="M91 67c1.8-2 3.2-2 4.8 0M70.8 66l-4-1m46.5 0 4-1" strokeLinecap="round" />
                        </g>
                        <path d="M90 73c1 3 4 4 7 2" fill="none" stroke="#c87959" strokeLinecap="round" strokeWidth="1.5" />
                        <path d="M91 78c3 2 6 2 9 0" fill="none" stroke="#9f5548" strokeLinecap="round" strokeWidth="1.6" />
                        <path d="M57 77c1 17 11 30 26 32 16 3 29-8 34-25-8 6-15 7-22 5-8-3-12-10-18-11-7-2-13 3-20-1Z" fill="url(#courier-fur)" stroke="#fff8e9" strokeWidth="1.4" />
                        <path d="M57 77c1 17 11 30 26 32 16 3 29-8 34-25-8 6-15 7-22 5-8-3-12-10-18-11-7-2-13 3-20-1Z" fill="url(#courier-fur-stitch)" opacity=".46" />
                        <path d="M62 88c5 4 10 3 14 0 5 6 12 7 17 2 5 5 12 5 17 0l4-8c-7 6-13 6-20 2-5-3-11-2-15 1-4-4-10-4-17 3Z" fill="#fffdf6" stroke="#d8cbb7" strokeWidth=".8" />
                        <path d="M76 94c2-5 6-8 11-7 4 1 6 4 9 7 3-4 7-5 11-3 4 2 5 7 3 12-3 8-11 13-19 12-8-1-15-7-17-14Z" fill="url(#courier-fur)" stroke="#fff8e9" strokeWidth="1.4" />
                        <path d="M80 99c4 2 8 2 11 0m6 1c4 2 8 1 12-1" fill="none" stroke="#cbbba3" strokeLinecap="round" strokeWidth="1" opacity=".8" />
                        <path className="courier-mouth" d="M91 84c3 2 6 2 9 0" fill="none" stroke="#9b493e" strokeLinecap="round" strokeWidth="2" />

                        <g className="courier-hat-tail">
                          <path d="M108 35c13-14 23-13 34-9 8 3 12 9 9 14-3 5-10 4-15 1-7-4-13-4-20 3Z" fill="url(#courier-suit-velvet)" stroke="#ff998b" strokeOpacity=".65" strokeWidth="1.6" />
                          <path d="M146 34c4-2 9-1 12 2 4 4 3 10-1 13-4 4-10 3-13-1-3-4-2-10 2-14Z" fill="url(#courier-fur)" stroke="#fff9ed" strokeWidth="1.4" />
                          <path d="M146 34c4-2 9-1 12 2 4 4 3 10-1 13-4 4-10 3-13-1-3-4-2-10 2-14Z" fill="url(#courier-fur-stitch)" opacity=".45" />
                        </g>
                        <path d="M59 49c2-16 13-27 29-28 15-1 27 8 31 22-8-3-16-5-23-4-11 1-21 7-37 10Z" fill="url(#courier-suit-velvet)" stroke="#ff9786" strokeOpacity=".58" strokeWidth="1.7" />
                        <path d="M69 40c7-8 16-13 27-13 8 0 14 2 19 6-12-4-20 0-28 5-6 3-12 5-20 7Z" fill="url(#courier-suit-fold)" />
                        <path d="M60 47c15-2 22-8 31-12 9-4 18-4 27 0l3 9c-10-4-19-4-28 0-10 5-19 9-32 9Z" fill="url(#courier-fur)" stroke="#fff8e8" strokeWidth="1.4" />
                        <path d="M60 47c15-2 22-8 31-12 9-4 18-4 27 0l3 9c-10-4-19-4-28 0-10 5-19 9-32 9Z" fill="url(#courier-fur-stitch)" opacity=".5" />
                        <circle cx="58" cy="48" r="6.4" fill="url(#courier-fur)" stroke="#fff9ed" strokeWidth="1.3" />
                        <circle cx="58" cy="48" r="6.4" fill="url(#courier-fur-stitch)" opacity=".48" />
                      </g>
                    </g>
                  </svg>
                  {courierCatching && <span key={courierLandingCount} className="courier-sack-ripple" aria-hidden="true" />}
                  <span className="courier-unread-badge" aria-live="polite" aria-label={`${courierUnreadCount} unread ${courierUnreadCount === 1 ? "email" : "emails"}`}>
                    <span key={courierLandingCount}>{courierUnreadCount > 99 ? "99+" : courierUnreadCount}</span>
                  </span>
                </div>
              )}
              <div
                className={`voice-orb ${recording ? "is-listening" : isPlaying ? "is-playing" : ""} ${inboxZero ? "is-inbox-zero" : ""}`}
                data-state={inboxZero ? "complete" : voiceAuraState}
                role="img"
                aria-label={inboxZero ? "Inbox zero. All clear." : recording ? "Listening for a voice command" : voiceBusy ? "Thinking about a voice command" : isPlaying ? "Reading an email aloud" : "Voice player idle"}
              >
                <svg className="voice-aura-svg" viewBox="0 0 100 100" aria-hidden="true">
                  <defs>
                    <linearGradient id="aura-line" x1="0" x2="1" y1="0" y2="1">
                      <stop offset="0%" stopColor="rgb(255 255 255 / 0.8)" />
                      <stop offset="45%" stopColor="rgb(110 231 183 / 0.65)" />
                      <stop offset="100%" stopColor="rgb(129 140 248 / 0.18)" />
                    </linearGradient>
                    <radialGradient id="aura-core">
                      <stop offset="0%" stopColor="rgb(255 255 255 / 0.46)" />
                      <stop offset="62%" stopColor="rgb(110 231 183 / 0.16)" />
                      <stop offset="100%" stopColor="rgb(99 102 241 / 0.02)" />
                    </radialGradient>
                  </defs>
                  <circle className="aura-core-fill" cx="50" cy="50" r="34" fill="url(#aura-core)" />
                  <ellipse className="aura-orbit aura-orbit-one" cx="50" cy="50" rx="41" ry="25" />
                  <ellipse className="aura-orbit aura-orbit-two" cx="50" cy="50" rx="42" ry="25" />
                  <path className="aura-current" d="M50 8 C66 22 75 29 92 50 C75 68 66 78 50 92 C34 77 25 68 8 50 C25 32 35 21 50 8Z" />
                </svg>
                <div className="voice-orb-core" aria-hidden="true">
                  <div className="orb-bars" aria-hidden="true">
                    {Array.from({ length: 7 }, (_, index) => <span key={index} />)}
                  </div>
                </div>
              </div>
            </div>
            <div className="orb-live-status" aria-live="polite">
              <p className="orb-status-line">
                {inboxZero
                  ? theme === "holiday" ? "Sack is empty! All clear." : "All clear. Quiet again."
                  : emails.length === 0
                  ? "Listening for your next email..."
                  : turnTakingState === "Speaking"
                    ? "Reading your queue aloud"
                    : turnTakingState === "Listening"
                      ? "Listening for a voice command"
                      : turnTakingState === "Thinking"
                        ? "Thinking through your request"
                        : "Ready when you are"}
              </p>
              {emails.length > 0 && !inboxZero && (
                <p className="orb-queue-counter" aria-label={`${activeQueuePosition || "No email selected"} of ${emails.length} emails`}>
                  <span className="rolling-counter" key={`${currentEmailId ?? "none"}-${emails.length}`}>
                    {activeQueuePosition || "—"}
                  </span>
                  <span> / {emails.length} in queue</span>
                </p>
              )}
            </div>
            <button
              className={`briefing-cta ${inboxZero ? "is-replay" : ""}`}
              disabled={briefingCtaDisabled}
              onClick={handleBriefingAction}
              type="button"
            >
              <span className="briefing-cta-icon" aria-hidden="true">{inboxZero ? "↻" : briefingActive && isPlaying ? "Ⅱ" : "▶"}</span>
              {briefingCtaLabel}
            </button>
            <div className="voice-command-chips" aria-label="Try a voice command">
              <span>Try saying</span>
              {VOICE_COMMANDS.map((command) => (
                <button
                  className="voice-command-chip"
                  disabled={emails.length === 0 || voiceBusy || recording}
                  key={command}
                  onClick={() => void runVoiceCommandChip(command).catch((commandError: unknown) => {
                    setError(commandError instanceof Error ? commandError.message : "Could not run that command.");
                  })}
                  type="button"
                >
                  “{command}”
                </button>
              ))}
            </div>
          </div>
        </section>

        {theme === "holiday" && (
          <div ref={holidayCourierRef} className="courier-route" aria-hidden="true">
            <div className="courier-route-rail" />
            {courierPendingPickups
              .filter((pickup) => !(courierWalker?.emailId === pickup.emailId
                && ["collecting", "to-dock", "depositing"].includes(courierWalker.phase)))
              .map((pickup) => (
                <div className="courier-pending-envelope" key={pickup.emailId} style={{ left: `${pickup.x}%` }}>
                  <svg viewBox="0 0 36 26" focusable="false">
                    <rect x="1.5" y="2.5" width="33" height="21" rx="4" fill="#fff4d8" stroke="#d5a653" strokeWidth="1.5" />
                    <path d="m3 5 15 11L33 5" fill="none" stroke="#bf8d43" strokeLinecap="round" strokeLinejoin="round" strokeWidth="1.6" />
                  </svg>
                </div>
              ))}
            <div
              className="courier-walker"
              data-direction={visibleCourier.direction}
              data-phase={visibleCourier.phase}
              data-voice-state={courierState}
              style={{ left: `clamp(3.25rem, ${visibleCourier.x}%, calc(100% - 7.5rem))` }}
            >
              <svg
                className="courier-santa-art"
                data-direction={visibleCourier.direction}
                viewBox="0 0 120 150"
                preserveAspectRatio="xMidYMax meet"
                focusable="false"
              >
                <defs>
                  <radialGradient id="santa-sack-glow">
                    <stop offset="0" stopColor="#f4d18a" stopOpacity=".58" />
                    <stop offset="1" stopColor="#f4d18a" stopOpacity="0" />
                  </radialGradient>
                  <filter id="santa-ground-blur" x="-30%" y="-100%" width="160%" height="300%">
                    <feGaussianBlur stdDeviation="2.5" />
                  </filter>
                </defs>
                <ellipse cx="60" cy="143" rx="30" ry="4" fill="#080706" opacity=".48" filter="url(#santa-ground-blur)" />
                <ellipse className="courier-sack-aura" cx="97" cy="74" rx="24" ry="32" fill="url(#santa-sack-glow)" />

                <g className="santa-sack" fill="#937c52" stroke="#1c1917" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M78 53c1-8 7-13 15-13 5 0 9 3 12 7l10 9-3 31c-7 9-24 10-35 2l-4-24c-1-5 1-9 5-12Z" />
                  <path d="M79 62c9 5 22 5 34 0M78 69c9 5 22 6 34 2" fill="none" stroke="#b7a176" strokeWidth="1.2" />
                  <path d="M81 78c8 5 18 6 27 3M85 86c8 3 15 3 22 0" fill="none" stroke="#6c5a3d" strokeWidth="1.2" />
                  <path d="M81 53c5 5 17 7 25 2l-2 8c-8 4-17 3-24-1Z" fill="#806a46" />
                  <path d="M83 52c7 4 15 4 22 0" fill="none" stroke="#1c1917" strokeWidth="2.2" />
                  <path d="M87 49c5 3 10 3 14 0" fill="none" stroke="#d9a441" strokeWidth="2" />
                </g>

                <g className="santa-leg-left" stroke="#1c1917" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M48 105c-2 8-4 18-3 25l12 1 2-16-1-10Z" fill="#842f2c" />
                  <path d="M46 129c-4 2-6 5-6 9 5 2 13 2 18 0l-1-7Z" fill="#2d2926" />
                  <path d="M43 136h14" fill="none" stroke="#46403a" strokeWidth="1" />
                </g>
                <g className="santa-leg-right" stroke="#1c1917" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M64 105c2 8 4 18 3 25l-12 1-2-16 1-10Z" fill="#a63a35" />
                  <path d="M67 129c4 2 6 5 6 9-5 2-13 2-18 0l1-7Z" fill="#2d2926" />
                  <path d="M57 136h14" fill="none" stroke="#46403a" strokeWidth="1" />
                </g>

                <g className="santa-torso" stroke="#1c1917" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M40 68c4-5 11-8 19-8s15 3 19 8l5 36c-12 8-36 8-49 0Z" fill="#a63a35" />
                  <path d="M44 69c5 5 10 6 15 6s10-2 15-6l4 30c-11 6-27 6-39 0Z" fill="#b84b42" stroke="none" />
                  <path d="M40 101c10 5 28 5 42 0l1 8c-13 6-31 6-44 0Z" fill="#211e1b" />
                  <path d="M54 101h15v12H54z" fill="#d9a441" />
                  <path d="M58 104h7v6h-7z" fill="none" stroke="#6c4a22" strokeWidth="1.5" />
                  <path d="M46 77c3 3 6 4 9 4m15-4c-3 3-6 4-9 4" fill="none" stroke="#e98372" strokeOpacity=".55" strokeWidth="1.4" />
                  <path d="M53 62c2 4 5 6 8 6s6-2 8-6" fill="none" stroke="#f5f0e6" strokeWidth="5" />
                  <path d="M48 67v8m26-8v8" fill="none" stroke="#f5f0e6" strokeWidth="4.4" />
                </g>

                <path className="santa-sack-strap" d="M72 69c8-13 13-23 17-31l9 5c-8 12-12 23-13 36" fill="none" stroke="#6e5c3c" strokeWidth="5" strokeLinecap="round" />
                <path d="M72 67c8-13 13-23 17-31" fill="none" stroke="#c1aa78" strokeWidth="1.2" strokeLinecap="round" />

                <g className="santa-arm-sack" stroke="#1c1917" strokeWidth="2.3" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M74 70c7 2 11 7 14 14l-6 5c-6-6-10-10-15-12Z" fill="#a63a35" />
                  <path d="M82 84c4 1 7 4 7 7-2 3-6 3-9 1l-4-4Z" fill="#f0b89a" />
                </g>

                <g className="santa-arm-wave" stroke="#1c1917" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M42 70c-7 1-12 6-16 13l-6-3c2-11 8-18 19-20Z" fill="#a63a35" />
                  <g className="santa-wave-hand">
                    <path d="M25 81c-2-3-4-8-3-12 1-3 4-3 5 0l1 4 1-7c1-3 4-2 4 1l-1 8 2-5c2-2 4 0 3 3-1 5-4 9-8 11Z" fill="#f0b89a" />
                    <path d="M28 80c2 3 4 4 7 4" fill="none" stroke="#d88d73" strokeWidth="1.1" />
                  </g>
                </g>

                <g className="santa-head" stroke="#1c1917" strokeWidth="2.3" strokeLinecap="round" strokeLinejoin="round">
                  <path d="M39 37c0-14 8-23 20-23 13 0 21 10 21 23 0 13-9 23-21 23S39 50 39 37Z" fill="#f0b89a" />
                  <path d="M40 42c2 8 8 14 16 15 9 1 17-4 21-13-6 4-12 5-19 4-7-1-13-4-18-6Z" fill="#f5f0e6" />
                  <path d="M44 46c-4-2-6-1-8 2 3 5 8 7 14 5m18-7c5-3 9-2 12 2-3 5-9 7-15 4Z" fill="#f5f0e6" />
                  <path d="M48 33c2-2 4-2 6 0m9 0c2-2 4-2 6 0" fill="none" stroke="#744a3d" strokeWidth="1.3" />
                  <circle className="santa-eye" cx="52" cy="37" r="1.65" fill="#1c1917" stroke="none" />
                  <circle className="santa-eye" cx="66" cy="37" r="1.65" fill="#1c1917" stroke="none" />
                  <path d="M57 38c0 3 1 5 4 5 2 0 3-1 3-2" fill="#e79a7b" stroke="#b87563" strokeWidth="1.3" />
                  <path className="santa-smile" d="M56 48c2 2 5 3 8 1" fill="none" stroke="#9f5549" strokeWidth="1.3" />
                  <ellipse className="santa-speaking-mouth" cx="60" cy="49" rx="3.1" ry="2.1" fill="#702e2b" stroke="#1c1917" strokeWidth="1" />
                  <path d="M42 28c-2-8 3-16 12-19 10-3 20 2 23 10l-6-2-5 3-8-3-8 5-5-1Z" fill="#a63a35" />
                  <path d="M40 26c10-4 24-5 37 0l-1 6c-13-3-26-2-36 2Z" fill="#f5f0e6" />
                  <path d="M40 27c10-4 24-5 37 0" fill="none" stroke="#d9d1c4" strokeWidth="1.1" />
                  <path d="M70 18c5 1 8 4 9 9 1 5-1 8-4 10" fill="none" stroke="#a63a35" strokeWidth="4" />
                  <circle cx="80" cy="29" r="5" fill="#f5f0e6" />
                  <path d="M77 26c2-2 5-2 7 1" fill="none" stroke="#d9d1c4" strokeWidth="1.2" />
                </g>

                {(visibleCourier.phase === "to-dock" || visibleCourier.phase === "depositing") && (
                  <g className="courier-carried-envelope">
                    <rect x="84" y="56" width="15" height="11" rx="2" fill="#fff4d8" stroke="#1c1917" strokeWidth="1.1" />
                    <path d="m85 58 6.5 5 6.5-5" fill="none" stroke="#bf8d43" strokeWidth="1" />
                  </g>
                )}
              </svg>
            </div>
            <div className={`courier-dock ${courierWalker?.phase === "depositing" || (courierCatching && courierWalker?.phase === "idle") ? "is-storing" : ""}`}>
              <svg viewBox="0 0 64 58" focusable="false">
                <ellipse cx="32" cy="53" rx="23" ry="4" fill="#050a12" opacity=".45" />
                <path d="M12 22c3-8 9-11 15-9 5-4 13-3 17 2 6 1 10 6 11 12l3 14c-8 8-36 9-46 1l2-14c-4-1-5-4-2-6Z" fill="#9c6a3d" stroke="#f2d394" strokeWidth="1.7" />
                <path d="M13 24c10 6 30 7 43 1m-41 4c11 5 27 6 39 1" fill="none" stroke="#f5d894" strokeOpacity=".72" strokeWidth="1.4" />
                <path d="M21 15c7 4 19 4 26 0m-16-2 2-5 5 5" fill="none" stroke="#eac272" strokeLinecap="round" strokeWidth="2" />
                <ellipse cx="33" cy="24" rx="14" ry="4" fill="#4c3021" stroke="#f3d291" strokeWidth="1.2" />
                <path d="m32 31 1.5 3 3.4.5-2.5 2.4.6 3.4-3-1.6-3 1.6.6-3.4-2.5-2.4 3.4-.5Z" fill="#ffe8a8" />
              </svg>
              <span className="courier-unread-badge"><span key={courierLandingCount}>{courierUnreadCount > 99 ? "99+" : courierUnreadCount}</span></span>
            </div>
          </div>
        )}

        {wakingServer && (
          <div className="mb-6 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900" role="status" aria-live="polite">
            Waking up server… (first load on Render free tier takes ~30–45s)
          </div>
        )}

        {forwardingConfirmation && (
          <section className="mb-6 flex flex-col gap-4 rounded-2xl border border-[#f0d99c] bg-[#fff9e9] p-4 shadow-sm sm:flex-row sm:items-center sm:justify-between" aria-label="Gmail forwarding confirmation">
            <div className="min-w-0">
              <p className="text-xs font-bold uppercase tracking-[0.14em] text-[#90702a]">Gmail forwarding confirmation</p>
              <p className="mt-1 truncate text-sm font-semibold text-[#4c4026]">{forwardingConfirmation.email.subject}</p>
              <p className="mt-1 text-xs text-[#786a4b]">Confirm this address to finish setting up automatic forwarding.</p>
            </div>
            <div className="flex shrink-0 flex-wrap gap-2">
              {forwardingConfirmation.confirmationUrl ? (
                <a
                  className="rounded-lg bg-[#8b6a20] px-3 py-2 text-sm font-semibold text-white transition hover:bg-[#735719]"
                  href={forwardingConfirmation.confirmationUrl}
                  onClick={() => markForwardingConfirmation("confirmed")}
                  rel="noopener noreferrer"
                  target="_blank"
                >
                  Confirm Forwarding
                </a>
              ) : (
                <span className="self-center text-xs text-[#786a4b]">Confirmation link not found in this message.</span>
              )}
              {forwardingConfirmation.code && (
                <button
                  className="rounded-lg border border-[#e5d6ad] bg-white/80 px-3 py-2 text-sm font-semibold text-[#6c5728] transition hover:bg-white"
                  onClick={() => void copyConfirmationCode()}
                  type="button"
                >
                  {confirmationCodeCopied ? "Copied!" : `Copy code ${forwardingConfirmation.code}`}
                </button>
              )}
              <button
                aria-label="Dismiss forwarding confirmation"
                className="rounded-lg border border-[#e5d6ad] bg-white/80 px-3 py-2 text-sm font-semibold text-[#6c5728] transition hover:bg-white"
                onClick={() => markForwardingConfirmation("dismissed")}
                type="button"
              >
                ×
              </button>
            </div>
          </section>
        )}

        {emails.length > 0 && (
          <section className="mb-8" aria-label="Private forwarding address">
            <div className="glass-panel flex flex-col gap-4 rounded-2xl border border-[#dce4dc] bg-white/90 p-5 shadow-sm sm:flex-row sm:items-center sm:justify-between">
              <div className="min-w-0">
                <p className="text-xs font-bold uppercase tracking-[0.15em] text-[#718078]">Your Private Forwarding Address</p>
                <p className="mt-2 break-all font-mono text-sm font-semibold tracking-tight text-[#243b30] sm:text-base">
                  {sessionId ? `inbox-${sessionId}@${inboundEmailDomain}` : "Preparing your private address…"}
                </p>
                <p className="mt-2 max-w-3xl text-sm leading-6 text-[#718078]">
                  Forward any email here — or add it in Gmail Settings → Forwarding and POP/IMAP — and it appears in your queue in seconds.
                </p>
              </div>
              <button
                className={`copy-button shrink-0 rounded-xl border border-[#cfe0d4] bg-[#f5faf6] px-4 py-2.5 text-sm font-semibold text-[#176f50] transition hover:bg-[#eaf5ed] disabled:cursor-wait disabled:opacity-60 ${addressCopied ? "is-copied" : ""}`}
                disabled={!sessionId}
                onClick={() => void copyForwardingAddress()}
                type="button"
                aria-live="polite"
              >
                <span className="mr-2 inline-block transition-transform" aria-hidden="true">{addressCopied ? "✓" : "⧉"}</span>
                {addressCopied ? "Copied" : "Copy"}
              </button>
            </div>
          </section>
        )}

        {emails.length > 0 && (
          <section className="mb-8 grid gap-4 sm:grid-cols-2 lg:grid-cols-4" aria-label="Inbox counts">
            {BUCKETS.map((bucket) => (
              <div key={bucket} className="glass-panel rounded-2xl border border-[#e4e9e3] bg-white/85 p-5 shadow-sm transition-transform duration-300 hover:-translate-y-0.5">
                <div className="mb-4 flex items-center justify-between">
                  <span className={`h-2.5 w-2.5 rounded-full ${bucket === "URGENT" ? "bg-amber-400 shadow-[0_0_12px_rgba(251,191,36,0.5)]" : bucket === "UNCERTAIN" ? "bg-violet-400 shadow-[0_0_12px_rgba(139,92,246,0.5)]" : bucket === "FYI" ? "bg-emerald-400 shadow-[0_0_12px_rgba(52,211,153,0.45)]" : "bg-slate-400"}`} />
                  <span className="text-xs font-medium text-[#87938c]">messages</span>
                </div>
                <p className="text-3xl font-semibold tracking-tight">{counts[bucket]}</p>
                <p className="mt-1 text-xs font-bold tracking-[0.14em] text-[#718078]">{bucket}</p>
              </div>
            ))}
          </section>
        )}

        {error && (
          <div className="mb-6 flex items-start justify-between gap-4 rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-800" role="alert">
            <span>{error}</span>
            <button aria-label="Dismiss error" className="font-bold" onClick={() => setError("")} type="button">×</button>
          </div>
        )}

        {emails.length > 0 && <section className="glass-panel mb-8 rounded-2xl border border-[#dce4dc] bg-white/90 p-5 shadow-sm sm:flex sm:items-center sm:justify-between sm:gap-6">
          <div className="mb-4 sm:mb-0">
            <p className="font-semibold">Voice command</p>
            <p className="mt-1 text-sm text-[#718078]">Say full/read full, next, draft, previous, repeat, flag, skip, summarize, or stop.</p>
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
        </section>}

        {activeEmail && !inboxZero && (
          <section className="now-playing-section" aria-label="Current email briefing">
            <article className={`now-playing-card bucket-${activeEmail.bucket.toLowerCase()}`}>
              <div className="now-playing-topline">
                <div className="min-w-0">
                  <p className="now-playing-eyebrow">{isPlaying ? "NOW PLAYING" : speechBusy ? "PREPARING YOUR BRIEFING" : "READY TO LISTEN"}</p>
                  <p className="now-playing-sender">{activeEmail.sender}</p>
                </div>
                <span className={`bucket-pill bucket-${activeEmail.bucket.toLowerCase()}`}>
                  {activeEmail.bucket === "URGENT" ? "Urgent" : activeEmail.bucket === "UNCERTAIN" ? "Uncertain" : activeEmail.bucket === "FYI" ? "FYI" : "Noise"}
                </span>
              </div>
              <p className="now-playing-subject">{activeEmail.subject}</p>
              <h2 className="now-playing-headline">{activeLanguageTranslation?.summary ?? activeEmail.summary}</h2>
              <div className="now-playing-caption-row">
                <span className={`turn-state state-${turnTakingState.toLowerCase()}`}>{turnTakingState}</span>
                <p className={`now-playing-caption ${isPlaying ? "is-speaking" : ""}`} aria-live="polite">
                  {currentCaption || "Press play to hear this email summary."}
                </p>
              </div>
              <div
                className="now-playing-progress-track"
                role="progressbar"
                aria-label="Current email playback progress"
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={Math.round(playbackProgress)}
              >
                <div className="now-playing-progress-fill" style={{ width: `${playbackProgress}%` }} />
              </div>
              {pendingDraft?.email_id === activeEmail.id && (
                <section className="pending-voice-draft" aria-live="polite" aria-label="Reply draft awaiting confirmation">
                  <div className="pending-voice-draft-heading">
                    <strong>Voice reply draft</strong>
                    <span>Awaiting confirmation</span>
                  </div>
                  <p>{pendingDraft.body}</p>
                  <small>Say “send it” to save, ask for another edit, or say “discard.” Nothing is sent.</small>
                  <small className="draft-confirmation-trust-note">Review before sending — Mailbox never sends without your OK. Voice confirmation saves a draft only.</small>
                </section>
              )}
              <div className="now-playing-footer">
                <span>{activeEmail.status === "processing" ? "Summary is processing" : `${Math.round(activeEmail.confidence * 100)}% confidence`}</span>
                <button
                  className="now-playing-play-button"
                  disabled={activeEmail.status === "processing" || activeEmail.status === "failed"}
                  onClick={togglePlayback}
                  type="button"
                >
                  <span aria-hidden="true">{isPlaying ? "Ⅱ" : "▶"}</span>
                  {isPlaying ? "Pause" : speechBusy ? "Preparing…" : "Play summary"}
                </button>
              </div>
            </article>
            {briefingActive && briefingNextEmail && (
              <p className="up-next-line" aria-live="polite">
                <span>UP NEXT</span>
                <strong>{briefingNextEmail.sender}</strong>
                <span className="up-next-subject">{briefingNextEmail.subject}</span>
              </p>
            )}
          </section>
        )}

        <section>
          {momentumTotal > 0 && (
            <div className="briefing-momentum" aria-live="polite">
              <div className="briefing-momentum-copy">
                <span className="momentum-overline">MORNING MOMENTUM</span>
                <p>About <strong>{formatDuration(estimatedTimeSavedSeconds)}</strong> reading time saved · ~{formatDuration(briefingDurationSeconds)} briefing</p>
              </div>
              <p className="briefing-cleared-counter" aria-label={`Cleared ${briefingClearedIds.length} of ${momentumTotal} emails`}>
                <span className="rolling-counter" key={`${briefingClearedIds.length}-${momentumTotal}`}>
                  {briefingClearedIds.length}
                </span>
                <span> / {momentumTotal} cleared</span>
              </p>
            </div>
          )}
          <div className="mb-4 flex items-end justify-between gap-4">
            <div>
              <p className="text-xs font-bold uppercase tracking-[0.18em] text-[#718078]">Your queue</p>
              <h1 className="mt-1 text-2xl font-semibold tracking-tight">Inbox overview</h1>
            </div>
            <div className="flex items-center gap-3">
              <p className="text-sm text-[#718078]">{emails.length} {emails.length === 1 ? "email" : "emails"}</p>
              <button
                aria-pressed={focusMode}
                className={`focus-toggle ${focusMode ? "is-active" : ""}`}
                disabled={emails.length === 0}
                onClick={() => {
                  if (!focusMode && !activeEmail && emails[0]) setCurrentEmailId(emails[0].id);
                  setFocusMode((enabled) => !enabled);
                }}
                type="button"
              >
                {focusMode ? "Exit focus" : "Focus mode"}
              </button>
            </div>
          </div>

          {emails.length === 0 && !queueLoading ? (
            <div className="glass-panel rounded-3xl border border-[#dce4dc] bg-white/90 p-6 shadow-sm sm:p-9">
              <div className="mx-auto max-w-2xl text-center">
                <span className="inline-flex rounded-full bg-[#edf6ef] px-3 py-1 text-xs font-bold tracking-wide text-[#176f50]">YOUR INBOX IS READY</span>
                <h2 className="mt-4 text-2xl font-semibold tracking-tight">A quieter inbox starts with one forward.</h2>
                <p className="mt-2 text-sm leading-6 text-[#718078]">Your messages will be prioritized, summarized, and ready to listen to as soon as they arrive.</p>
                <div className="mt-6 flex flex-col items-center justify-center gap-3 rounded-2xl bg-[#f5f8f4] p-4 sm:flex-row">
                  <p className="break-all text-left font-mono text-sm font-semibold text-[#243b30] sm:text-base">
                    {sessionId ? `inbox-${sessionId}@${inboundEmailDomain}` : "Preparing your private address…"}
                  </p>
                  <button
                    className={`copy-button shrink-0 rounded-lg border border-[#cfe0d4] bg-white px-4 py-2 text-sm font-semibold text-[#176f50] transition hover:bg-[#eaf5ed] disabled:opacity-60 ${addressCopied ? "is-copied" : ""}`}
                    disabled={!sessionId}
                    onClick={() => void copyForwardingAddress()}
                    type="button"
                  >
                    <span className="mr-1.5" aria-hidden="true">{addressCopied ? "✓" : "⧉"}</span>
                    {addressCopied ? "Copied" : "Copy address"}
                  </button>
                </div>
              </div>
              <div className="mx-auto mt-6 grid max-w-3xl gap-3 sm:grid-cols-2">
                <div className="rounded-2xl border border-[#e4e9e3] p-4">
                  <p className="text-sm font-semibold text-[#33423a]">Quick test: forward any 1 email</p>
                  <p className="mt-1 text-sm leading-5 text-[#718078]">Send one message to your private address above to see your first summary.</p>
                </div>
                <a
                  className="rounded-2xl border border-[#e4e9e3] p-4 transition hover:border-[#9db6a6] hover:bg-[#fbfdfb]"
                  href="https://mail.google.com/mail/u/0/#settings/fwdandpop"
                  rel="noopener noreferrer"
                  target="_blank"
                >
                  <p className="text-sm font-semibold text-[#33423a]">Auto-sync: add in Gmail Settings</p>
                  <p className="mt-1 text-sm leading-5 text-[#718078]">Set the address as a forwarding destination to keep new messages flowing in.</p>
                </a>
              </div>
            </div>
          ) : emails.length > 0 && (
            <>
              <nav className="queue-tabs" aria-label="Filter inbox by priority" role="tablist">
                {QUEUE_FILTERS.map((filter) => {
                  const count = filter === "ALL" ? emails.length : emails.filter((email) => email.bucket === filter).length;
                  const label = filter === "ALL" ? "All" : filter === "URGENT" ? "Urgent" : filter === "UNCERTAIN" ? "Uncertain" : filter === "FYI" ? "FYI" : "Noise";
                  return (
                    <button
                      aria-selected={activeFilter === filter}
                      className={`queue-tab ${activeFilter === filter ? "is-selected" : ""}`}
                      key={filter}
                      onClick={() => setActiveFilter(filter)}
                      role="tab"
                      type="button"
                    >
                      {label}<span>{count}</span>
                    </button>
                  );
                })}
              </nav>

              {focusMode && focusEmail && courierHiddenEmailIds.includes(focusEmail.id) ? (
                <div className="filter-empty-state" role="status">A new email is arriving in your inbox…</div>
              ) : focusMode && focusEmail ? (
                <article
                  ref={(element) => { emailCardRefs.current[focusEmail.id] = element; }}
                  className={`focus-card ${focusEmail.id === currentEmailId ? "is-active" : ""} ${focusEmail.id === flaggedActionId ? "is-flag-action" : ""}`}
                  aria-label="Focused email"
                >
                  <div className="mb-5 flex flex-wrap items-center gap-2">
                    <span className={`bucket-pill bucket-${focusEmail.bucket.toLowerCase()} rounded-full px-3 py-1 text-xs font-bold tracking-[0.13em]`}>
                      {focusEmail.bucket === "URGENT" ? "Urgent" : focusEmail.bucket === "UNCERTAIN" ? "Uncertain" : focusEmail.bucket === "FYI" ? "FYI" : "Noise"}
                    </span>
                    {focusEmail.status === "processing" && <span className="email-status-badge is-processing"><span aria-hidden="true" />Summarizing…</span>}
                    {focusEmail.status === "failed" && <span className="email-status-badge is-failed">Processing failed · Forward again</span>}
                    {focusEmail.is_new && <span className="triage-new-badge">New</span>}
                    {focusEmail.flagged && <span className="text-xs font-semibold text-amber-300">★ Flagged</span>}
                    <span className="ml-auto text-xs text-[#718078]">Focus mode · {emails.findIndex((email) => email.id === focusEmail.id) + 1} of {emails.length}</span>
                  </div>
                  <p className="truncate text-sm text-[#a1a1aa]">{focusEmail.sender}</p>
                  <h2 className="mt-2 text-2xl font-semibold tracking-tight sm:text-3xl">{focusEmail.subject}</h2>
                  <p className="focus-summary mt-6" aria-live="polite">
                    {focusTranslation?.summary ?? focusEmail.summary}
                  </p>
                  {pendingDraft?.email_id === focusEmail.id && (
                    <section className="triage-pending-draft" aria-live="polite" aria-label="Voice reply draft">
                      <div><strong>Voice reply draft</strong><span>Awaiting confirmation</span></div>
                      <p>{pendingDraft.body}</p>
                      <small>Say “Send”, “Edit”, or “Discard”</small>
                      <small className="draft-confirmation-trust-note">Review before sending — Mailbox never sends without your OK. Voice confirmation saves a draft only.</small>
                    </section>
                  )}
                  {focusTranslation && (
                    <p className="mt-3 text-xs font-medium text-emerald-300">
                      Translated · {TRANSLATION_LANGUAGES.find((language) => language.code === focusTranslation.target_language_code)?.label ?? focusTranslation.target_language_code}
                    </p>
                  )}
                  {(focusTranslation?.action_item ?? focusEmail.action_item) && (
                    <p className="mt-4 text-sm leading-6 text-[#a1a1aa]">
                      <span className="font-semibold text-zinc-200">Action:</span> {focusTranslation?.action_item ?? focusEmail.action_item}
                    </p>
                  )}
                  <div className="focus-player-controls mt-8">
                    <button aria-label="Previous email" disabled={emails.findIndex((email) => email.id === currentEmailId) <= 0} onClick={() => playAdjacentEmail(-1)} type="button"><DashboardIcon className="triage-inline-icon" name="arrowLeft" /></button>
                    <button
                      className="focus-play-button"
                      disabled={focusEmail.status === "processing" || focusEmail.status === "failed"}
                      onClick={() => {
                        if (focusEmail.id === currentEmailId) togglePlayback();
                        else void playEmail(focusEmail);
                      }}
                      type="button"
                    >
                      <DashboardIcon className="triage-inline-icon" name={focusEmail.id === currentEmailId && isPlaying ? "pause" : "play"} />{focusEmail.id === currentEmailId && isPlaying ? "Pause" : "Play summary"}
                    </button>
                    <button aria-label="Next email" disabled={emails.findIndex((email) => email.id === currentEmailId) >= emails.length - 1} onClick={() => playAdjacentEmail(1)} type="button"><DashboardIcon className="triage-inline-icon" name="arrowRight" /></button>
                    <button className="focus-flag-button" onClick={() => void toggleEmailFlag(focusEmail).catch((flagError: unknown) => setError(flagError instanceof Error ? flagError.message : "Could not update this email's flag."))} type="button">
                      {focusEmail.flagged ? "Unflag" : "Flag email"}
                    </button>
                    <button
                      className="reply-open-button"
                      disabled={focusEmail.status === "processing" || focusEmail.status === "failed"}
                      onClick={() => openReplyComposer(focusEmail)}
                      type="button"
                    >
                      <DashboardIcon className="triage-inline-icon" name="reply" />Reply
                    </button>
                  </div>
                  <div className="focus-shortcuts mt-6" aria-label="Focus mode keyboard shortcuts">
                    <span><kbd>Space</kbd> play/pause</span>
                    <span><kbd>↑</kbd><kbd>↓</kbd> previous/next</span>
                    <span><kbd>F</kbd> flag</span>
                    <span><kbd>Esc</kbd> exit focus</span>
                  </div>
                </article>
              ) : visibleFilteredEmails.length === 0 ? (
                <div className="filter-empty-state" role="status">
                  {filteredEmails.length > 0 ? "Santa is gathering your new mail…" : "No emails in this priority bucket yet."}
                </div>
              ) : (
            <div className="space-y-4">
              {visibleFilteredEmails.map((email, index) => (
                <article
                  key={`${activeFilter}-${email.id}`}
                  ref={(element) => { emailCardRefs.current[email.id] = element; }}
                  aria-current={email.id === currentEmailId ? "true" : undefined}
                  className={`queue-card scroll-mt-24 rounded-2xl border bg-white p-5 shadow-sm sm:p-6 ${email.id === currentEmailId ? "is-active" : ""} ${email.id === flaggedActionId ? "is-flag-action" : ""} ${email.id === courierLandedEmailId ? "is-courier-landing" : ""}`}
                  onPointerMove={(event) => {
                    if (event.pointerType !== "mouse") return;
                    const bounds = event.currentTarget.getBoundingClientRect();
                    event.currentTarget.style.setProperty("--spotlight-x", `${((event.clientX - bounds.left) / bounds.width) * 100}%`);
                    event.currentTarget.style.setProperty("--spotlight-y", `${((event.clientY - bounds.top) / bounds.height) * 100}%`);
                  }}
                  onPointerLeave={(event) => {
                    event.currentTarget.style.removeProperty("--spotlight-x");
                    event.currentTarget.style.removeProperty("--spotlight-y");
                  }}
                >
                  <div className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
                    <div className="min-w-0 flex-1">
                      <div className="mb-3 flex flex-wrap items-center gap-2">
                        <span className="rounded-full bg-[#f1f5f1] px-2.5 py-1 text-xs font-bold text-[#53645a]">#{index + 1}</span>
                        <span className={`bucket-pill bucket-${email.bucket.toLowerCase()} rounded-full px-2.5 py-1 text-[10px] font-bold tracking-[0.13em]`}>
                          {email.bucket === "URGENT" ? "Urgent" : email.bucket === "UNCERTAIN" ? "Uncertain" : email.bucket === "FYI" ? "FYI" : "Noise"}
                        </span>
                        {email.status === "processing" && <span className="email-status-badge is-processing"><span aria-hidden="true" />Summarizing…</span>}
                        {email.status === "failed" && <span className="email-status-badge is-failed">Processing failed · Forward again</span>}
                        {email.id === currentEmailId && <span className="text-xs font-semibold text-[#176f50]">Current</span>}
                        {email.flagged && <span className="text-xs font-semibold text-amber-300">★ Flagged</span>}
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
                        <button
                          className="reply-open-button"
                          disabled={email.status === "processing" || email.status === "failed"}
                          onClick={() => openReplyComposer(email)}
                          type="button"
                        >
                          Reply
                        </button>
                      </div>
                    </div>
                    <button
                      className="flex shrink-0 items-center justify-center gap-2 rounded-xl border border-[#cfe0d4] bg-[#f5faf6] px-4 py-2.5 text-sm font-semibold text-[#176f50] transition hover:bg-[#eaf5ed] disabled:cursor-not-allowed disabled:opacity-45"
                      disabled={email.status === "processing" || email.status === "failed"}
                      onClick={() => {
                        if (email.id === currentEmailId) togglePlayback();
                        else void playEmail(email);
                      }}
                      type="button"
                    >
                      <DashboardIcon className="triage-inline-icon" name={email.id === currentEmailId && isPlaying ? "pause" : "play"} />
                      {email.id === currentEmailId && isPlaying ? "Pause audio" : "Play audio"}
                    </button>
                  </div>
                </article>
              ))}
            </div>
              )}
            </>
          )}
        </section>
        <footer className="mt-10 border-t border-[#e1e7e1] pt-5 text-center text-xs text-[#87938c]">
          Mailbox · Voice-first triage for the messages that matter
        </footer>
      </div>
      <div className="triage-dashboard">
        <header className="triage-topbar">
          <a className="triage-brand" href="#inbox" aria-label="mailbox home">
            <span className="triage-brand-mark" aria-hidden="true">m</span>
            <span>mailbox</span>
          </a>
          <label className="triage-search">
            <svg aria-hidden="true" viewBox="0 0 24 24" fill="none"><circle cx="10.8" cy="10.8" r="6.8" stroke="currentColor" strokeWidth="1.7" /><path d="m16 16 4.2 4.2" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" /></svg>
            <input aria-label="Search inbox" onChange={(event) => setSearchQuery(event.target.value)} placeholder="Search messages…" ref={searchInputRef} value={searchQuery} />
            <kbd aria-hidden="true"><span>Ctrl</span><span>K</span></kbd>
          </label>
          <div className="triage-topbar-actions">
            <label className="triage-language-select">
              <span className="sr-only">Playback language</span>
              <select onChange={(event) => handleLanguageChange(event.target.value as PlaybackLanguage)} value={languageMode}>
                {PLAYBACK_LANGUAGES.map((language) => (
                  <option key={language.code} value={language.code}>{language.label}</option>
                ))}
              </select>
            </label>
            <label className="triage-vibe-select">
              <span className="sr-only">Voice vibe / local tone</span>
              <select
                aria-label="Voice vibe / local tone"
                onChange={(event) => {
                  const selectedVibe = event.target.value;
                  setVoiceVibe(isVoiceVibe(selectedVibe) ? selectedVibe : "executive");
                }}
                title={getVoiceVibePreset(voiceVibe).description}
                value={voiceVibe}
              >
                {VOICE_VIBE_PRESETS.map((preset) => (
                  <option key={preset.id} title={preset.description} value={preset.id}>{preset.label}</option>
                ))}
              </select>
            </label>
            <button aria-label="Clear data" className="triage-icon-button" onClick={() => setClearConfirmationOpen((open) => !open)} type="button" title="Clear data">
              <svg aria-hidden="true" viewBox="0 0 24 24" fill="none"><path d="M4 7h16M10 11v6m4-6v6M6 7l1 13h10l1-13M9 7V4h6v3" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" /></svg>
            </button>
            <button
              aria-label={`Switch to ${theme === "holiday" ? "dark" : "light"} mode`}
              className="triage-icon-button triage-theme-button"
              onClick={() => {
                const nextTheme = theme === "holiday" ? "obsidian" : "holiday";
                document.documentElement.dataset.theme = nextTheme === "obsidian" ? "dark" : "light";
                setTheme(nextTheme);
              }}
              type="button"
              title={`Switch to ${theme === "holiday" ? "dark" : "light"} mode`}
            >
              <DashboardIcon className="triage-theme-icon" name={theme === "holiday" ? "moon" : "sun"} />
            </button>
          </div>
        </header>

        {clearConfirmationOpen && (
          <section className="triage-clear-confirm" aria-label="Confirm inbox deletion">
            <p>Delete all emails for this session?</p>
            <button onClick={() => setClearConfirmationOpen(false)} type="button">Cancel</button>
            <button disabled={clearingInbox} onClick={() => void clearInboxData()} type="button">{clearingInbox ? "Clearing…" : "Clear"}</button>
          </section>
        )}
        {privacyToast && <div className="triage-toast" role="status" aria-live="polite">{privacyToast}</div>}
        {undoDraftToast && undoDraftEmailId && (
          <div className="triage-toast undo-draft-toast" role="status" aria-live="polite">
            Saved as a draft — not sent.
            <button type="button" onClick={() => void undoSavedVoiceDraft()}>Undo</button>
          </div>
        )}
        {wakingServer && <div className="triage-notice" role="status">Waking up server… (first load on Render free tier takes ~30–45s)</div>}
        {wakeWordNotice && <div className="triage-notice triage-wake-word-notice" role="status" aria-live="polite">{wakeWordNotice}</div>}
        {forwardingConfirmation && (
          <section className="triage-forwarding-alert" aria-label="Gmail forwarding confirmation">
            <div><strong>Gmail forwarding confirmation</strong><span>{forwardingConfirmation.email.subject}</span></div>
            <div className="triage-forwarding-actions">
              {forwardingConfirmation.confirmationUrl && <a href={forwardingConfirmation.confirmationUrl} onClick={() => markForwardingConfirmation("confirmed")} rel="noopener noreferrer" target="_blank">Confirm Forwarding</a>}
              {forwardingConfirmation.code && <button onClick={() => void copyConfirmationCode()} type="button">{confirmationCodeCopied ? "Copied" : `Copy code ${forwardingConfirmation.code}`}</button>}
              <button aria-label="Dismiss forwarding confirmation" onClick={() => markForwardingConfirmation("dismissed")} type="button">×</button>
            </div>
          </section>
        )}

        <div className="triage-workspace" id="inbox">
          <aside className="triage-sidebar" aria-label="Inbox navigation">
            <div className="triage-sidebar-section">
              <p className="triage-section-label">MAILBOX</p>
              <button className={`triage-nav-item ${dashboardView === "inbox" && activeFilter === "ALL" ? "is-active" : ""}`} onClick={() => chooseDashboardView("inbox")} type="button"><DashboardIcon className="triage-nav-icon icon-tone-inbox" name="inbox" /><span>All Inbox</span><b>{emails.length}</b></button>
              <p className="triage-section-label triage-category-label">TRIAGE CATEGORIES</p>
              {([
                ["URGENT", "Urgent", "urgent", "flame"],
                ["UNCERTAIN", "Check Manually", "uncertain", "eye"],
                ["FYI", "FYI", "fyi", "document"],
                ["NOISE", "Noise", "noise", "bellOff"],
              ] as const).map(([bucket, label, tone, icon]) => (
                <button className={`triage-nav-item triage-category ${activeFilter === bucket && dashboardView === "inbox" ? "is-active" : ""}`} key={bucket} onClick={() => chooseDashboardView("inbox", bucket)} type="button">
                  <DashboardIcon className={`triage-nav-icon icon-tone-${tone}`} name={icon} /><span>{label}</span><b>{counts[bucket]}</b>
                </button>
              ))}
              <p className="triage-section-label triage-category-label">YOUR WORKSPACE</p>
              <button className={`triage-nav-item ${dashboardView === "briefings" ? "is-active" : ""}`} onClick={() => chooseDashboardView("briefings")} type="button"><DashboardIcon className="triage-nav-icon icon-tone-voice" name="waveform" /><span>Voice Briefings</span></button>
              <button className={`triage-nav-item ${dashboardView === "drafts" ? "is-active" : ""}`} onClick={() => chooseDashboardView("drafts")} type="button"><DashboardIcon className="triage-nav-icon icon-tone-draft" name="pencilSparkle" /><span>AI Drafts</span><b>{draftedEmails.length}</b></button>
            </div>
            <div className="triage-private-card">
              <div className="triage-private-heading"><DashboardIcon className="triage-private-icon" name="copy" /><span>PRIVATE INBOUND</span></div>
              <p className="triage-private-address break-all">{sessionId ? `inbox-${sessionId}@${inboundEmailDomain}` : "Preparing your address…"}</p>
              <p className="triage-private-helper">Private to your queue. Rotate or pause anytime.</p>
              <div className="triage-private-actions flex w-full flex-col gap-2">
                <button className="triage-private-copy w-full justify-center whitespace-nowrap" disabled={!sessionId} onClick={() => void copyForwardingAddress()} type="button"><DashboardIcon className="triage-inline-icon" name={addressCopied ? "check" : "copy"} />{addressCopied ? "Copied" : "Copy address"}</button>
                <button className="triage-private-setup w-full justify-center whitespace-nowrap" onClick={() => { setTestEmailError(""); setSetupModalOpen(true); }} type="button">How to forward</button>
              </div>
            </div>
            <div className="triage-live-note"><span aria-hidden="true" className="triage-live-dot" />Live sync <small>Refreshes every 15 seconds</small></div>
            <button className="privacy-flow-trigger" onClick={() => setPrivacyFlowOpen(true)} type="button">Privacy &amp; Data Flow <span aria-hidden="true">→</span></button>
          </aside>

          <section className="triage-center" aria-label="Email triage queue">
            <div className="triage-center-heading">
              <div>
                <p className="triage-eyebrow">{dashboardView === "briefings" ? "LISTEN & CATCH UP" : dashboardView === "drafts" ? "READY TO SEND" : "YOUR PRIORITY QUEUE"}</p>
                <h1>{dashboardView === "briefings" ? "Voice Briefings" : dashboardView === "drafts" ? "AI Drafts" : activeFilter === "ALL" ? "Inbox" : activeFilter === "UNCERTAIN" ? "Check Manually" : activeFilter === "URGENT" ? "Urgent" : activeFilter}</h1>
              </div>
              <button className="triage-refresh-button" disabled={queueLoading || !sessionId} onClick={() => void refreshQueue().catch((refreshError: unknown) => setError(String(refreshError)))} type="button">{queueLoading ? "Refreshing…" : <><DashboardIcon className="triage-refresh-icon" name="refresh" /> Refresh</>}</button>
            </div>
            {dashboardView === "inbox" && activeFilter === "NOISE" && (
              <p className="triage-noise-note">Filtered automatically. Temporary raw content is purged on schedule.</p>
            )}
            {error && <div className="triage-error" role="alert"><span>{error}</span><button aria-label="Dismiss error" onClick={() => setError("")} type="button">×</button></div>}

            {dashboardView === "briefings" ? (
              <div className="triage-briefing-panel">
                <div className="triage-briefing-copy"><span className="triage-briefing-icon"><DashboardIcon name="play" /></span><div><strong>Your morning briefing</strong><p>{readyBriefingEmails.length} ready emails · about {formatDuration(briefingDurationSeconds)}</p></div></div>
                <button className="triage-primary-button" disabled={briefingCtaDisabled} onClick={handleBriefingAction} type="button"><DashboardIcon className="triage-inline-icon" name={briefingActive && isPlaying ? "pause" : "play"} />{briefingCtaLabel}</button>
                {briefingNextEmail && <p className="triage-up-next">Up next · {briefingNextEmail.subject}</p>}
              </div>
            ) : dashboardView === "drafts" ? (
              <div className="triage-email-list">
                {draftedEmails.length ? draftedEmails.map((email) => (
                  <article className="triage-draft-card" key={email.id}>
                    <span className="triage-prism-badge">AI DRAFT</span><strong>{replyDrafts[email.id].subject}</strong><p>{email.sender} · Reply to {email.subject}</p><div>{replyDrafts[email.id].body}</div><button onClick={() => void copyDraftReply(email)} type="button">{replyCopiedEmailId === email.id ? "Copied" : "Copy reply"}</button>
                  </article>
                )) : <div className="triage-empty-state"><span>✎</span><strong>No drafts yet</strong><p>Open an email and choose Reply / Draft to start a voice-first reply.</p></div>}
              </div>
            ) : (
              <>
                <div className="triage-queue-toolbar">
                  <div className="triage-view-toggle" role="group" aria-label="Queue view">
                    <button className={queueMode === "priority" ? "is-active" : ""} onClick={() => setQueueMode("priority")} type="button">Priority Flow</button>
                    <button className={queueMode === "unread" ? "is-active" : ""} onClick={() => setQueueMode("unread")} type="button">Unread <span>{unreadCount}</span></button>
                  </div>
                  <div className="triage-playback-actions">
                    <button
                      aria-pressed={skipNoise}
                      className={`triage-skip-noise ${skipNoise ? "is-active" : ""}`}
                      onClick={() => setSkipNoise((enabled) => !enabled)}
                      title={skipNoise ? "Noise emails are skipped in voice briefings" : "Include Noise emails in voice briefings"}
                      type="button"
                    >
                      <DashboardIcon className="triage-inline-icon" name="bellOff" />Skip Noise
                    </button>
                    <button
                      aria-pressed={wakeWordEnabled}
                      className={`triage-wake-word-toggle ${wakeWordEnabled ? "is-active" : ""}`}
                      disabled={wakeWordSupported === false}
                      onClick={toggleWakeWord}
                      title={wakeWordEnabled
                        ? "Turn off Hey Mailbox listening"
                        : wakeWordSupported === false
                          ? "Microphone audio detection is not supported in this browser"
                          : "Enable Hey Mailbox voice activation"}
                      type="button"
                    >
                      <DashboardIcon className="triage-inline-icon" name="microphone" />Wake Word
                    </button>
                    {(wakeWordEnabled || wakeWordSupported === false || Boolean(wakeWordError)) && (
                      <span
                        className={`triage-wake-word-status ${wakeVADRecording ? "is-recording" : ""} ${wakeVoiceAnimation} ${wakeWordListenerPaused ? "is-paused" : ""} ${wakeWordSupported === false ? "is-unsupported" : ""} ${wakeWordError ? "has-error" : ""}`}
                        role="status"
                        aria-live="polite"
                        title={wakeWordSupported === false
                          ? "Microphone audio detection is not supported in this browser"
                          : wakeMicMuted && wakeWordEnabled
                            ? "Mic is muted by your system or hardware"
                            : wakeWordError || (wakeWordListenerPaused ? "The wake listener pauses during playback and microphone recording" : "Listening for the wake phrase")}
                      >
                        <i />{wakeWordSupported === false ? "Mic API unsupported" : wakeVoiceStatusLabel}
                        {wakeWordError && wakeWordSupported !== false && <span className="triage-wake-word-error">· {wakeWordError}</span>}
                      </span>
                    )}
                    <button className="triage-primary-button triage-play-all" disabled={!hasBriefingItems} onClick={handleBriefingAction} type="button"><DashboardIcon className="triage-inline-icon" name={briefingActive && isPlaying ? "pause" : "play"} />Play All Voice Summaries</button>
                  </div>
                </div>
                <div className={`triage-live-voice-strip ${wakeVoiceAnimation}`} role="status" aria-live="polite">
                  <span className="triage-live-voice-state"><i aria-hidden="true" />{wakeVoiceStatusLabel}</span>
                  <span className="triage-live-voice-transcript" title={lastSaarasTranscript || "No Saaras transcript yet"}>
                    {lastSaarasTranscript ? <>Heard: “{lastSaarasTranscript}”</> : "Heard: —"}
                  </span>
                  {wakeWordEnabled && wakeMicMuted && <span className="triage-live-mic-warning">Mic is muted by your system/hardware</span>}
                  {pendingDraft && <span className="triage-live-draft-hint">Say “Send”, “Edit”, or “Discard”</span>}
                </div>
                <section className="daily-briefing-snapshot" aria-label="Daily briefing snapshot">
                  <div className="daily-briefing-copy">
                    <h2>{briefingGreeting}, here’s your inbox</h2>
                    <p aria-live="polite">{readyBriefingEmails.length} {readyBriefingEmails.length === 1 ? "email" : "emails"} ready · ~{formatDuration(briefingDurationSeconds)} voice briefing</p>
                  </div>
                  <div className="daily-briefing-metrics" aria-label="Inbox category counts">
                    {briefingMetricFilters.map(({ bucket, label, tone }) => (
                      <button
                        aria-pressed={activeFilter === bucket}
                        className={`daily-briefing-metric tone-${tone} ${activeFilter === bucket ? "is-selected" : ""}`}
                        key={bucket}
                        onClick={() => { setDashboardView("inbox"); setActiveFilter(bucket); }}
                        type="button"
                      >
                        <i aria-hidden="true" className={`daily-briefing-dot tone-${tone}`} /><span>{label}</span><b>{counts[bucket]}</b>
                      </button>
                    ))}
                  </div>
                  <button
                    className="triage-primary-button daily-briefing-play"
                    disabled={briefingCtaDisabled}
                    onClick={handleBriefingAction}
                    type="button"
                  >
                    <DashboardIcon className="triage-inline-icon" name={briefingActive && isPlaying ? "pause" : "play"} />{briefingActive ? isPlaying ? "Pause Briefing" : "Resume Briefing" : inboxZero ? "Replay Briefing" : "Play Briefing"}
                  </button>
                </section>
                <div className="triage-queue-meta"><span>{filteredDashboardEmails.length} {filteredDashboardEmails.length === 1 ? "message" : "messages"}</span><span>Sorted by priority</span></div>
                {queueLoading && emails.length === 0 ? <div className="triage-empty-state"><span className="triage-loading-dot" /><strong>Connecting to your inbox…</strong><p>Your private queue will appear here.</p></div>
                  : filteredDashboardEmails.length ? (
                    <div className="triage-email-list">
                      {filteredDashboardEmails.map((email, index) => {
                        const translated = getMatchingTranslation(translations, email.id, spokenLanguage, voiceVibe);
                        const quickActions = getQuickActions(email);
                        const deadlineAction = quickActions.find((action) => action.kind === "deadline");
                        const sensitive = isSensitiveEmail(email);
                        const previewRevealed = revealedSensitiveEmailIds.includes(email.id);
                        const previewBlurred = autoBlurSensitive && sensitive && !previewRevealed;
                        const ttlLabel = ttlNow === null ? `TTL: ${EMAIL_BODY_TTL_HOURS}h` : getEmailTtlLabel(email.received_at, ttlNow);
                        const done = doneEmailIds.includes(email.id);
                        return (
                          <article
                            aria-current={email.id === currentEmailId ? "true" : undefined}
                            className={`triage-email-card ${email.id === currentEmailId ? "is-active" : ""} ${done ? "is-done" : ""} ${previewBlurred ? "is-preview-blurred" : ""}`}
                            key={email.id}
                            ref={(element) => { emailCardRefs.current[email.id] = element; }}
                          >
                            <div className="triage-card-main">
                              <div className="triage-card-topline">
                                <span className={`triage-bucket-pill tone-${email.bucket.toLowerCase()}`}><DashboardIcon className="triage-bucket-icon" name={email.bucket === "URGENT" ? "flame" : email.bucket === "UNCERTAIN" ? "eye" : email.bucket === "FYI" ? "document" : "bellOff"} />{email.bucket === "UNCERTAIN" ? "Check manually" : email.bucket}</span>
                                {email.status === "processing" && <span className="triage-status-processing">Summarizing…</span>}
                                {email.status === "failed" && <span className="triage-status-failed">Processing failed</span>}
                                {email.is_new && <span className="triage-new-badge">New</span>}
                                {email.flagged && <span className="triage-flagged">★ Flagged</span>}
                                {sensitive && <span className="triage-sensitive-pill" title="This email may contain sensitive information"><svg aria-hidden="true" viewBox="0 0 16 16" fill="none"><rect x="3" y="7" width="10" height="7" rx="1.5" stroke="currentColor" strokeWidth="1.3" /><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" /></svg>Sensitive</span>}
                                {autoBlurSensitive && sensitive && <button aria-pressed={previewRevealed} className="triage-preview-toggle" onClick={() => setRevealedSensitiveEmailIds((current) => previewRevealed ? current.filter((id) => id !== email.id) : [...current, email.id])} type="button">{previewRevealed ? "Hide preview" : "Reveal preview"}</button>}
                                <span className="triage-ttl-badge" title="Temporary raw email content is removed after 72 hours">{ttlLabel}</span>
                                <time>{email.received_at ? email.received_at.slice(0, 16).replace("T", " ") : "Recently received"}</time>
                              </div>
                              <button className="triage-email-heading" onClick={() => { if (email.id !== currentEmailId) audioRef.current?.pause(); setCurrentEmailId(email.id); }} type="button">{email.subject}</button>
                              <p className="triage-email-sender">{email.sender}</p>
                              <p className="triage-email-summary">{translated?.summary ?? email.summary}</p>
                              {pendingDraft?.email_id === email.id && (
                                <section className="triage-pending-draft" aria-live="polite" aria-label="Voice reply draft">
                                  <div><strong>Voice reply draft</strong><span>Awaiting confirmation</span></div>
                                  <p>{pendingDraft.body}</p>
                                  <small>Say “Send”, “Edit”, or “Discard”</small>
                                  <small className="draft-confirmation-trust-note">Review before sending — Mailbox never sends without your OK. Voice confirmation saves a draft only.</small>
                                </section>
                              )}
                              {quickActions.length > 0 && (
                                <div className="triage-quick-actions" aria-label="Quick email actions">
                                  {quickActions.map((action) => {
                                    const copiedId = `${email.id}:${action.value ?? ""}`;
                                    return action.kind === "otp" ? (
                                      <button
                                        aria-label={quickActionCopiedId === copiedId ? `Copied verification code ${action.value}` : `Copy verification code ${action.value}`}
                                        className={`triage-quick-action is-otp ${quickActionCopiedId === copiedId ? "is-copied" : ""}`}
                                        key={`${action.kind}:${action.label}`}
                                        onClick={() => void copyQuickAction(email.id, action.value ?? "")}
                                        title="Copy verification code"
                                        type="button"
                                      >
                                        {quickActionCopiedId === copiedId ? <><DashboardIcon className="triage-inline-icon" name="check" />Copied!</> : action.label}
                                      </button>
                                    ) : (
                                      <span className={`triage-quick-action is-${action.kind}`} key={`${action.kind}:${action.label}`}>
                                        {action.label}
                                      </span>
                                    );
                                  })}
                                  {deadlineAction && (
                                    <button
                                      aria-label={`Add ${email.subject} to Google Calendar`}
                                      className="triage-quick-action triage-calendar-action"
                                      onClick={() => window.open(getCalendarEventUrl(email, deadlineAction.label), "_blank", "noopener,noreferrer")}
                                      title="Create a Google Calendar event"
                                      type="button"
                                    >
                                      <DashboardIcon className="triage-inline-icon" name="calendar" />Add to Calendar
                                    </button>
                                  )}
                                </div>
                              )}
                              {translated && <p className="triage-translated-label">Translated · {TRANSLATION_LANGUAGES.find((item) => item.code === translated.target_language_code)?.label ?? "Hindi"}</p>}
                              <div className="triage-card-footer"><span className="triage-prism-badge">PRISM <b>{Math.round(email.confidence * 100)}%</b></span>{email.action_item && <span className="triage-action-preview">Action · {translated?.action_item ?? email.action_item}</span>}{(translated?.deadline ?? email.deadline) && <span className="triage-deadline">Due · {translated?.deadline ?? email.deadline}</span>}</div>
                            </div>
                            <div className="triage-card-actions">
                              <button className="triage-listen-button" disabled={email.status === "processing" || email.status === "failed"} onClick={() => email.id === currentEmailId ? togglePlayback() : void playEmail(email)} type="button"><DashboardIcon className="triage-inline-icon" name={email.id === currentEmailId && isPlaying ? "pause" : "play"} />{email.id === currentEmailId && isPlaying ? "Pause" : "Listen Brief"}</button>
                              <button onClick={() => openReplyComposer(email)} disabled={email.status === "processing" || email.status === "failed"} type="button"><DashboardIcon className="triage-inline-icon" name="reply" />Reply / Draft</button>
                              <button onClick={() => done ? setDoneEmailIds((current) => current.filter((id) => id !== email.id)) : markEmailDone(email)} type="button"><DashboardIcon className="triage-inline-icon" name={done ? "refresh" : "check"} />{done ? "Undo done" : "Mark Done"}</button>
                              <button onClick={() => archiveEmail(email)} type="button"><DashboardIcon className="triage-inline-icon" name="archive" />Archive</button>
                              {languageMode !== "en-IN" && <button onClick={() => { setTargetLanguages((current) => ({ ...current, [email.id]: "hi-IN" })); void translateEmail(email); }} type="button">Translate</button>}
                            </div>
                          </article>
                        );
                      })}
                    </div>
                  ) : <div className="triage-empty-state"><span>✦</span><strong>{searchQuery ? "No matching emails" : "Your inbox is clear"}</strong><p>{searchQuery ? "Try a different sender, subject, or keyword." : "Forward an email to your private address and it will appear here, ready to triage."}</p></div>}
              </>
            )}
          </section>

          <aside className="triage-assistant" aria-label="Hands-free voice assistant">
            <div className="triage-assistant-heading"><div><p className="triage-eyebrow">MAILBOX VOICE</p><h2>Hands-free assistant</h2></div><span className={`triage-turn-state state-${turnTakingState.toLowerCase()}`}><i />{turnTakingState}</span></div>
            <div className="triage-aura-wrap">
              <div ref={voiceOrbRef} className={`voice-orb triage-aura ${recording || wakeVADRecording || (briefingActive && briefingCheckpoint === "awaiting-command") ? "is-listening" : isPlaying ? "is-playing" : ""} ${inboxZero ? "is-inbox-zero" : ""}`} data-state={inboxZero ? "complete" : voiceAuraState} role="img" aria-label={recording || wakeVADRecording || (briefingActive && briefingCheckpoint === "awaiting-command") ? "Waiting for a voice command" : isPlaying ? "Reading an email aloud" : "Voice assistant ready"}>
                <svg className="voice-aura-svg" viewBox="0 0 100 100" aria-hidden="true"><defs><linearGradient id="triage-aura-line" x1="0" x2="1" y1="0" y2="1"><stop offset="0%" stopColor="#b7a8ff" /><stop offset="100%" stopColor="#6f68d8" /></linearGradient><radialGradient id="triage-aura-core"><stop offset="0%" stopColor="#fff" stopOpacity=".9" /><stop offset="70%" stopColor="#aaa0fa" stopOpacity=".35" /><stop offset="100%" stopColor="#aaa0fa" stopOpacity="0" /></radialGradient></defs><circle className="aura-core-fill" cx="50" cy="50" r="34" fill="url(#triage-aura-core)" /><ellipse className="aura-orbit aura-orbit-one" cx="50" cy="50" rx="41" ry="25" /><ellipse className="aura-orbit aura-orbit-two" cx="50" cy="50" rx="42" ry="25" /><path className="aura-current" d="M50 8 C66 22 75 29 92 50 C75 68 66 78 50 92 C34 77 25 68 8 50 C25 32 35 21 50 8Z" /></svg>
                <div className="voice-orb-core"><div className="orb-bars">{Array.from({ length: 7 }, (_, index) => <span key={index} />)}</div></div>
              </div>
            </div>
            <p className="triage-assistant-status">{inboxZero ? "All clear. Quiet again." : recording || wakeVADRecording ? "Listening for your command…" : wakeVADBusy ? "Transcribing your command…" : voiceBusy ? "Understanding your request…" : browserSpeechBusy ? "Speaking your response…" : isPlaying ? "Reading your email summary" : briefingActive && briefingCheckpoint === "awaiting-command" ? "Waiting for your command…" : wakeWordEnabled ? "Listening for ‘Hey Mailbox’…" : "Ready when you are"}</p>
            <div className="triage-active-email"><span>ACTIVE EMAIL</span><strong>{activeEmail?.subject ?? "Select an email to begin"}</strong><p>{activeEmail?.sender ?? "Your voice queue is ready"}</p>{activeEmail && <button onClick={togglePlayback} type="button"><DashboardIcon className="triage-inline-icon" name={isPlaying ? "pause" : "play"} />{isPlaying ? "Pause summary" : "Listen to summary"}</button>}</div>
            <div className="triage-transcript"><div><strong>Live Dictation / Transcript</strong><span>{voiceResult ? voiceResult.intent : "LIVE"}</span></div><button className="triage-session-privacy-link" onClick={() => setPrivacyFlowOpen(true)} type="button">Isolated per session</button>{voiceResult && <><p className="triage-transcript-original">{voiceResult.transcript}</p><p className="triage-transcript-reply">{voiceResult.spoken_reply}</p></>}{activeEmail ? <p className="triage-transcript-reply">Spoken briefing · {currentCaption}</p> : !voiceResult ? <p className="triage-transcript-empty">Your recognized commands and translated summaries will appear here.</p> : null}</div>
            {briefingActive && briefingCheckpoint === "awaiting-command" && activeEmail && (
              <section className="triage-checkpoint" aria-label="Briefing command checkpoint" aria-live="polite">
                <p>{getBriefingCheckpointPrompt(spokenLanguage, voiceVibe)}</p>
                <div className="triage-checkpoint-actions">
                  <button disabled={speechBusy || voiceBusy} onClick={readFullBriefingEmail} type="button">Read full</button>
                  <button disabled={speechBusy || voiceBusy} onClick={nextBriefingEmail} type="button">Next</button>
                  <button disabled={speechBusy || voiceBusy} onClick={stopBriefingPlayback} type="button">Stop</button>
                </div>
                <small>Say “full”, “next”, “repeat”, “draft”, or “stop”, or use the microphone.</small>
              </section>
            )}
            <div className="triage-command-chips" aria-label="Voice command shortcuts">
              <button disabled={!emails.some((email) => email.bucket === "URGENT")} onClick={() => runAssistantChip("urgent")} type="button"><DashboardIcon className="triage-inline-icon" name="flame" />Summarize Urgent</button>
              <button disabled={!activeEmail} onClick={() => runAssistantChip("draft")} type="button"><DashboardIcon className="triage-inline-icon" name="pencilSparkle" />Draft Reply</button>
              <button disabled={!emails.length} onClick={() => runAssistantChip("next")} type="button"><DashboardIcon className="triage-inline-icon" name="arrowRight" />Next Email</button>
              <button disabled={!activeEmail} onClick={() => runAssistantChip("archive")} type="button"><DashboardIcon className="triage-inline-icon" name="archive" />Archive</button>
            </div>
          </aside>
        </div>
      </div>
      {privacyFlowOpen && (
        <div
          className="privacy-flow-backdrop"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) setPrivacyFlowOpen(false);
          }}
        >
          <section
            aria-describedby="privacy-flow-intro"
            aria-labelledby="privacy-flow-title"
            aria-modal="true"
            className="privacy-flow-dialog"
            role="dialog"
          >
            <div className="privacy-flow-heading">
              <div>
                <p className="privacy-flow-eyebrow">YOUR DATA, YOUR CONTROL</p>
                <h2 id="privacy-flow-title">Privacy &amp; Data Flow</h2>
                <p id="privacy-flow-intro">A quick look at how Mailbox handles your inbox.</p>
              </div>
              <button autoFocus className="privacy-flow-close" onClick={() => setPrivacyFlowOpen(false)} type="button">Close</button>
            </div>
            <ol className="privacy-flow-steps">
              <li><span aria-hidden="true">01</span><div><h3>Inbound Alias</h3><p>Forward only the emails you select. No main inbox password is required.</p></div></li>
              <li><span aria-hidden="true">02</span><div><h3>Per-User Isolation</h3><p>Messages and drafts are scoped strictly to your queue.</p></div></li>
              <li><span aria-hidden="true">03</span><div><h3>Voice &amp; AI Processing</h3><p>Email text and audio are processed solely to support triage, briefings, and drafts.</p></div></li>
              <li><span aria-hidden="true">04</span><div><h3>Auto-Purge &amp; Control</h3><p>Noise is filtered automatically; temporary raw email content is purged on schedule. Clear your session anytime. Saved drafts can be undone for 10 seconds; Mailbox never sends email.</p></div></li>
            </ol>
          </section>
        </div>
      )}
      {setupModalOpen && (
        <div
          className="reply-modal-backdrop setup-modal-backdrop"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget && !sendingTestEmail) setSetupModalOpen(false);
          }}
        >
          <section
            aria-labelledby="forwarding-setup-title"
            aria-modal="true"
            className="setup-modal"
            role="dialog"
          >
            <div className="setup-modal-heading">
              <div>
                <p className="reply-eyebrow">PRIVATE INBOX SETUP</p>
                <h2 id="forwarding-setup-title">Get email flowing in</h2>
                <p className="setup-modal-intro">Forward messages to your private address and they’ll be triaged in your queue.</p>
              </div>
              <button aria-label="Close forwarding setup" className="reply-close-button" disabled={sendingTestEmail} onClick={() => setSetupModalOpen(false)} type="button">×</button>
            </div>

            <div className="setup-address-row">
              <code>{sessionId ? `inbox-${sessionId}@${inboundEmailDomain}` : "Preparing your address…"}</code>
              <button disabled={!sessionId} onClick={() => void copyForwardingAddress()} type="button">{addressCopied ? "✓ Copied" : "Copy address"}</button>
            </div>

            <div className="setup-guide-tabs" role="tablist" aria-label="Email forwarding provider">
              <button aria-controls="forwarding-guide-panel" aria-selected={forwardingGuide === "gmail"} className={forwardingGuide === "gmail" ? "is-active" : ""} id="forwarding-gmail-tab" onClick={() => setForwardingGuide("gmail")} role="tab" type="button">Gmail</button>
              <button aria-controls="forwarding-guide-panel" aria-selected={forwardingGuide === "outlook"} className={forwardingGuide === "outlook" ? "is-active" : ""} id="forwarding-outlook-tab" onClick={() => setForwardingGuide("outlook")} role="tab" type="button">Outlook</button>
            </div>
            <div aria-labelledby={`forwarding-${forwardingGuide}-tab`} className="setup-guide-panel" id="forwarding-guide-panel" role="tabpanel">
              {forwardingGuide === "gmail" ? (
                <ol>
                  <li>In Gmail, open <strong>Settings → Forwarding and POP/IMAP</strong>, add your private address, and confirm it.</li>
                  <li>Use <strong>Filters and Blocked Addresses → Create a filter</strong> to choose messages to forward.</li>
                  <li>Enable <strong>Forward it to</strong> your private address. Filter for starred/important mail or specific senders to keep noise out.</li>
                </ol>
              ) : (
                <ol>
                  <li>In Outlook, open <strong>Settings → Mail → Rules → Add new rule</strong>.</li>
                  <li>Choose conditions such as sender or subject, then add the <strong>Forward to</strong> action with your private address.</li>
                  <li>Save the rule. Narrow conditions to important senders or topics if you want a quieter queue.</li>
                </ol>
              )}
            </div>

            <div className="setup-privacy-note">
              <strong>Privacy, on your terms</strong>
              <p>Temporary raw email content is removed after 72 hours. Use <strong>Clear data</strong> in the top bar to wipe this session’s inbox sooner.</p>
              <button
                aria-checked={autoBlurSensitive}
                className={`setup-sensitive-toggle ${autoBlurSensitive ? "is-enabled" : ""}`}
                onClick={() => {
                  const enabled = !autoBlurSensitive;
                  setAutoBlurSensitive(enabled);
                  window.localStorage.setItem(SENSITIVE_PREVIEW_STORAGE_KEY, String(enabled));
                  setRevealedSensitiveEmailIds([]);
                }}
                role="switch"
                type="button"
              >
                <span className="setup-sensitive-switch" aria-hidden="true"><i /></span>
                <span>Auto-blur sensitive previews</span>
                <b>{autoBlurSensitive ? "On" : "Off"}</b>
              </button>
            </div>

            <div className="setup-test-action">
              <div><strong>Want to see it work now?</strong><span>Adds a clearly labeled sample invoice through the real inbox ingestion path.</span></div>
              <button disabled={!sessionId || sendingTestEmail} onClick={() => void sendTestEmail()} type="button">{sendingTestEmail ? "Sending…" : "Send test email"}</button>
            </div>
            {testEmailError && <p className="setup-test-error" role="alert">{testEmailError}</p>}
          </section>
        </div>
      )}
      {replyModalEmail && (
        <div
          className="reply-modal-backdrop"
          onMouseDown={(event) => {
            if (event.target === event.currentTarget) closeReplyComposer();
          }}
        >
          <section
            aria-labelledby="reply-composer-title"
            aria-modal="true"
            className="reply-composer"
            role="dialog"
          >
            <div className="reply-composer-heading">
              <div className="min-w-0">
                <p className="reply-eyebrow">VOICE-TO-DRAFT REPLY</p>
                <h2 id="reply-composer-title">Reply to this email</h2>
                <p className="reply-email-context" title={replyModalEmail.subject}>
                  {replyModalEmail.sender} · {replyModalEmail.subject}
                </p>
              </div>
              <button
                aria-label="Close reply composer"
                className="reply-close-button"
                onClick={closeReplyComposer}
                type="button"
              >
                ×
              </button>
            </div>
            <p className="reply-private-note">Your note becomes a copy-ready draft. Mailbox will not send it.</p>
            <label className="reply-field-label" htmlFor="reply-intent">What should your reply say?</label>
            <textarea
              autoFocus
              className="reply-intent-field"
              id="reply-intent"
              onChange={(event) => {
                const spokenIntent = event.target.value;
                setReplyTexts((current) => ({ ...current, [replyModalEmail.id]: spokenIntent }));
                setReplyDrafts((current) => {
                  const next = { ...current };
                  delete next[replyModalEmail.id];
                  return next;
                });
                setReplyError("");
              }}
              placeholder="e.g. Tell them I'll send the deck by 5 PM"
              value={replyTexts[replyModalEmail.id] ?? ""}
            />
            <div className="reply-language-row">
              <label>
                <span className="reply-field-label">Draft language</span>
                <select
                  className="reply-select"
                  onChange={(event) => {
                    setDraftLanguages((current) => ({ ...current, [replyModalEmail.id]: event.target.value }));
                    setReplyDrafts((current) => {
                      const next = { ...current };
                      delete next[replyModalEmail.id];
                      return next;
                    });
                  }}
                  value={draftLanguages[replyModalEmail.id] ?? "en-IN"}
                >
                  {TRANSLATION_LANGUAGES.map((language) => (
                    <option key={language.code} value={language.code}>{language.label}</option>
                  ))}
                </select>
              </label>
              <label>
                <span className="reply-field-label">Dictation language</span>
                <select
                  className="reply-select"
                  disabled={Boolean(dictatingIds[replyModalEmail.id]) || replyRecordingId === replyModalEmail.id}
                  onChange={(event) => setReplyLanguages((current) => ({ ...current, [replyModalEmail.id]: event.target.value }))}
                  value={replyLanguages[replyModalEmail.id] ?? "hi-IN"}
                >
                  <option value="hi-IN">Hindi</option>
                  <option value="en-IN">English</option>
                </select>
              </label>
            </div>
            <div className="reply-composer-actions">
              <button
                aria-label={replyRecordingId === replyModalEmail.id ? "Stop reply recording" : "Dictate reply intent"}
                className={`reply-voice-button ${replyRecordingId === replyModalEmail.id ? "is-recording" : ""}`}
                disabled={Boolean(dictatingIds[replyModalEmail.id]) || recording || (replyRecordingId !== null && replyRecordingId !== replyModalEmail.id)}
                onClick={() => void recordReply(replyModalEmail)}
                type="button"
              >
                <span aria-hidden="true">{replyRecordingId === replyModalEmail.id ? "■" : "🎙"}</span>
                {dictatingIds[replyModalEmail.id]
                  ? "Transcribing…"
                  : replyRecordingId === replyModalEmail.id
                    ? "Stop recording"
                    : "Speak"}
              </button>
              <label className={`reply-upload-button ${(dictatingIds[replyModalEmail.id] || replyRecordingId !== null || recording) ? "is-disabled" : ""}`}>
                Upload audio
                <input
                  accept="audio/*"
                  className="sr-only"
                  disabled={Boolean(dictatingIds[replyModalEmail.id]) || replyRecordingId !== null || recording}
                  onChange={(event) => {
                    const file = event.target.files?.[0];
                    if (file) void uploadDictateReply(replyModalEmail, file);
                    event.currentTarget.value = "";
                  }}
                  type="file"
                />
              </label>
              <button
                className="reply-generate-button"
                disabled={!replyTexts[replyModalEmail.id]?.trim() || draftingReply || Boolean(dictatingIds[replyModalEmail.id]) || replyRecordingId !== null}
                onClick={() => void draftReply(replyModalEmail)}
                type="button"
              >
                {draftingReply ? "Drafting…" : "Draft reply"}
              </button>
            </div>
            {replyError && <p className="reply-error" role="alert">{replyError}</p>}
            {replyDrafts[replyModalEmail.id] && (
              <section className="reply-result" aria-label="Generated reply" aria-live="polite">
                <div>
                  <p className="reply-field-label">Subject</p>
                  <p className="reply-result-subject">{replyDrafts[replyModalEmail.id].subject}</p>
                </div>
                <div>
                  <p className="reply-field-label">Message</p>
                  <p className="reply-result-body">{replyDrafts[replyModalEmail.id].body}</p>
                </div>
                <button
                  className="reply-copy-button"
                  onClick={() => void copyDraftReply(replyModalEmail)}
                  type="button"
                >
                  <span aria-hidden="true">{replyCopiedEmailId === replyModalEmail.id ? "✓" : "⧉"}</span>
                  {replyCopiedEmailId === replyModalEmail.id ? "Copied" : "Copy Reply"}
                </button>
              </section>
            )}
          </section>
        </div>
      )}
      {activeEmail && !inboxZero && (
        <div className="legacy-player-shell player-shell fixed inset-x-0 bottom-0 z-40 border-t border-[#dce4dc] bg-white/95 px-3 pb-[max(0.75rem,env(safe-area-inset-bottom))] pt-3 backdrop-blur-md sm:px-6">
          <div className="player-progress-track absolute inset-x-0 top-0" role="progressbar" aria-label="Audio progress" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(playbackProgress)}>
            <div className="player-progress-fill" style={{ width: `${playbackProgress}%` }} />
          </div>
          <div className="mx-auto flex max-w-6xl items-center gap-3 sm:gap-5">
            <div className="hidden min-w-0 flex-1 sm:block">
              <p className="text-[10px] font-bold uppercase tracking-[0.14em] text-[#718078]">{isPlaying ? "Now playing" : "Selected email"}</p>
              <p className="mt-0.5 truncate text-sm font-semibold text-[#243b30]">{activeEmail.subject}</p>
            </div>
            <div className="flex shrink-0 items-center gap-2">
              <button
                aria-label="Play previous email"
                className="rounded-lg border border-[#e4e9e3] px-3 py-2 text-sm font-semibold text-[#53645a] transition hover:bg-[#f5f8f4] disabled:cursor-not-allowed disabled:opacity-40"
                disabled={emails.findIndex((email) => email.id === currentEmailId) <= 0}
                onClick={() => playAdjacentEmail(-1)}
                type="button"
              >
                <DashboardIcon className="triage-inline-icon" name="arrowLeft" /><span className="sr-only"> Previous</span>
              </button>
              <button
                aria-label={isPlaying ? "Pause audio" : "Play audio"}
                className="flex h-11 w-11 items-center justify-center rounded-full bg-[#176f50] text-lg font-bold text-white shadow-sm transition hover:bg-[#10593f]"
                disabled={activeEmail.status === "processing" || activeEmail.status === "failed"}
                onClick={togglePlayback}
                type="button"
              >
                <DashboardIcon className="triage-inline-icon" name={isPlaying ? "pause" : "play"} />
              </button>
              <button
                aria-label="Play next email"
                className="rounded-lg border border-[#e4e9e3] px-3 py-2 text-sm font-semibold text-[#53645a] transition hover:bg-[#f5f8f4] disabled:cursor-not-allowed disabled:opacity-40"
                disabled={emails.findIndex((email) => email.id === currentEmailId) >= emails.length - 1}
                onClick={() => playAdjacentEmail(1)}
                type="button"
              >
                <DashboardIcon className="triage-inline-icon" name="arrowRight" /><span className="sr-only"> Next</span>
              </button>
            </div>
            <div className={`waveform flex h-8 flex-1 items-center justify-center gap-1 sm:flex-none ${isPlaying ? "is-playing" : "is-paused"}`} aria-label={isPlaying ? "Audio playing" : "Audio paused"}>
              {Array.from({ length: 9 }, (_, index) => <span key={index} />)}
            </div>
            <button
              aria-label={`Playback speed ${playbackSpeed} times. Click to change.`}
              className="shrink-0 rounded-lg border border-[#e4e9e3] px-3 py-2 text-xs font-bold text-[#53645a] transition hover:bg-[#f5f8f4]"
              onClick={cyclePlaybackSpeed}
              type="button"
            >
              {playbackSpeed}×
            </button>
            <div className="shortcut-hint hidden items-center gap-3 lg:flex" aria-label="Keyboard shortcuts">
              <span><kbd>Space</kbd> play/pause</span>
              <span><kbd>↑</kbd><kbd>↓</kbd> navigate</span>
            </div>
          </div>
          <div className="mx-auto mt-1 max-w-6xl sm:hidden">
            <p className="truncate text-center text-xs font-medium text-[#53645a]">{activeEmail.subject}</p>
          </div>
          <div className="player-caption-row mx-auto mt-2 max-w-6xl">
            <span className={`turn-state state-${turnTakingState.toLowerCase()}`} aria-label={`Turn-taking state: ${turnTakingState}`}>
              {turnTakingState}
            </span>
            <p className={`player-caption ${isPlaying ? "is-speaking" : ""}`} aria-live="polite" title={currentCaption}>
              {currentCaption || "Ready when you are — press play to listen."}
            </p>
          </div>
        </div>
      )}
      <div className="triage-player" aria-label="Audio player">
        <div className="triage-player-progress" role="progressbar" aria-label="Audio progress" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(playbackProgress)}><span style={{ width: `${playbackProgress}%` }} /></div>
        <div className="triage-player-track">
          <div className="triage-player-title"><span>{isPlaying ? "NOW PLAYING" : "VOICE QUEUE"}</span><strong>{activeEmail?.subject ?? "Select an email to start listening"}</strong></div>
          <div className="triage-player-controls">
            <button aria-label="Previous email" disabled={emails.findIndex((email) => email.id === currentEmailId) <= 0} onClick={() => playAdjacentEmail(-1)} type="button"><DashboardIcon className="triage-inline-icon" name="arrowLeft" /></button>
            <button aria-label={isPlaying ? "Pause playback" : "Play playback"} className="triage-player-play" disabled={!activeEmail || activeEmail.status === "processing" || activeEmail.status === "failed"} onClick={togglePlayback} type="button"><DashboardIcon className="triage-inline-icon" name={isPlaying ? "pause" : "play"} /></button>
            <button aria-label="Next email" disabled={emails.findIndex((email) => email.id === currentEmailId) < 0 || emails.findIndex((email) => email.id === currentEmailId) >= emails.length - 1} onClick={() => playAdjacentEmail(1)} type="button"><DashboardIcon className="triage-inline-icon" name="arrowRight" /></button>
          </div>
          <div className={`triage-player-waveform ${isPlaying ? "is-playing" : ""}`} aria-label={isPlaying ? "Audio playing" : "Audio paused"}>{Array.from({ length: 11 }, (_, index) => <span aria-hidden="true" key={index} />)}</div>
          <button aria-label={recording ? "Stop microphone" : "Start microphone"} className={`triage-player-mic ${recording ? "is-listening" : ""}`} disabled={voiceBusy} onClick={() => void recordOrUploadCommand()} type="button"><DashboardIcon className="triage-inline-icon" name={recording ? "pause" : "microphone"} /><span className="sr-only">{recording ? "Stop microphone" : "Voice command"}</span></button>
          <button aria-label={`Playback speed ${playbackSpeed} times. Click to change.`} className="triage-player-speed" onClick={cyclePlaybackSpeed} type="button">{playbackSpeed}×</button>
          <div className="triage-engine-status"><span aria-hidden="true" className="triage-engine-dot" />Sarvam AI Engine: Saaras · 105B · Prism · Bulbul</div>
        </div>
      </div>
    </main>
  );
}