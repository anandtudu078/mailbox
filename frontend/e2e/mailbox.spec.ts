import { expect, test, type Page } from "@playwright/test";

const sessionId = "e2e-guest-0001";

const emails = [
  {
    id: "email-urgent",
    session_id: sessionId,
    user_id: "e2e-user",
    sender: "Asha Mehta <asha@example.test>",
    subject: "Confirm the interview slot",
    body_clean: "Please confirm the interview slot by noon today.",
    summary: "Confirm the interview slot by noon today.",
    spoken_summary: "Confirm the interview slot by noon today.",
    bucket: "URGENT",
    confidence: 0.98,
    action_item: "Confirm the slot",
    deadline: "Today at noon",
    queue_rank: 1,
    flagged: false,
    is_read: false,
    status: "ready",
    received_at: "2026-12-29T10:00:00Z",
  },
  {
    id: "email-manual",
    session_id: sessionId,
    user_id: "e2e-user",
    sender: "Ravi Kumar <ravi@example.test>",
    subject: "Review the invoice details",
    body_clean: "Please review the invoice before approving it.",
    summary: "The invoice needs a manual review before approval.",
    spoken_summary: "The invoice needs a manual review before approval.",
    bucket: "UNCERTAIN",
    confidence: 0.62,
    action_item: "Review the invoice",
    deadline: null,
    queue_rank: 2,
    flagged: false,
    is_read: false,
    status: "ready",
    received_at: "2026-12-29T09:00:00Z",
  },
  {
    id: "email-fyi",
    session_id: sessionId,
    user_id: "e2e-user",
    sender: "BESCOM <billing@example.test>",
    subject: "Your electricity bill is ready",
    body_clean: "Your electricity bill is ready to review.",
    summary: "Your electricity bill is ready to review.",
    spoken_summary: "Your electricity bill is ready to review.",
    bucket: "FYI",
    confidence: 0.95,
    action_item: null,
    deadline: null,
    queue_rank: 3,
    flagged: false,
    is_read: false,
    status: "ready",
    received_at: "2026-12-29T08:00:00Z",
  },
  {
    id: "email-noise",
    session_id: sessionId,
    user_id: "e2e-user",
    sender: "CityCart <offers@example.test>",
    subject: "Weekly shopping offers",
    body_clean: "See this week's shopping offers.",
    summary: "This promotional message can be skipped.",
    spoken_summary: "This promotional message can be skipped.",
    bucket: "NOISE",
    confidence: 0.99,
    action_item: null,
    deadline: null,
    queue_rank: 4,
    flagged: false,
    is_read: false,
    status: "ready",
    received_at: "2026-12-29T07:00:00Z",
  },
];

const forwardingConfirmationEmail = {
  id: "gmail-forwarding-confirmation",
  session_id: sessionId,
  user_id: "e2e-user",
  sender: "Gmail Team <forwarding-noreply@google.com>",
  subject: "Gmail Forwarding Confirmation",
  body_clean: "Confirm forwarding by opening https://mail.google.com/mail/u/0/#settings/fwdandpop?c=confirm-123.",
  summary: "Confirm forwarding for your Mailbox address.",
  spoken_summary: "Confirm forwarding for your Mailbox address.",
  bucket: "URGENT",
  confidence: 0.99,
  action_item: "Confirm forwarding",
  deadline: null,
  queue_rank: 0,
  flagged: false,
  is_read: false,
  status: "ready",
  received_at: "2026-12-29T11:00:00Z",
} as const;

const corsHeaders = {
  "access-control-allow-origin": "*",
  "access-control-allow-methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
  "access-control-allow-headers": "authorization, content-type, x-voice-turn-id, x-voice-language, x-voice-request-id, x-voice-stage, x-request-id",
};

function jsonResponse(data: unknown, status = 200) {
  return {
    status,
    headers: { ...corsHeaders, "content-type": "application/json" },
    body: JSON.stringify(data),
  };
}

async function installApiMocks(page: Page, queueItems: typeof emails = emails) {
  let queueRequests = 0;
  let fullAudioRequests = 0;
  const briefingPrefetches: string[] = [];

  await page.addInitScript(() => {
    if (sessionStorage.getItem("mailbox-e2e-initialized") !== "true") {
      localStorage.clear();
      sessionStorage.clear();
      sessionStorage.setItem("mailbox-e2e-initialized", "true");
    }
    const testWindow = window as Window & {
      __e2eAudioCreations?: number;
      __e2eAudioPlayCalls?: number;
      __e2eAudioPauseCalls?: number;
      __e2eSpeechSynthesisCalls?: number;
      __e2eCreatedAudioUrls?: string[];
      __e2eRevokedAudioUrls?: string[];
    };
    testWindow.__e2eAudioCreations = 0;
    testWindow.__e2eAudioPlayCalls = 0;
    testWindow.__e2eAudioPauseCalls = 0;
    testWindow.__e2eSpeechSynthesisCalls = 0;
    testWindow.__e2eCreatedAudioUrls = [];
    testWindow.__e2eRevokedAudioUrls = [];

    const NativeAudio = window.Audio;
    window.Audio = new Proxy(NativeAudio, {
      construct(target, args, newTarget) {
        testWindow.__e2eAudioCreations = (testWindow.__e2eAudioCreations ?? 0) + 1;
        return Reflect.construct(target, args, newTarget);
      },
    });

    const nativeCreateObjectUrl = URL.createObjectURL.bind(URL);
    URL.createObjectURL = (object) => {
      const url = nativeCreateObjectUrl(object);
      testWindow.__e2eCreatedAudioUrls?.push(url);
      return url;
    };
    const nativeRevokeObjectUrl = URL.revokeObjectURL.bind(URL);
    URL.revokeObjectURL = (url) => {
      testWindow.__e2eRevokedAudioUrls?.push(url);
      nativeRevokeObjectUrl(url);
    };

    HTMLMediaElement.prototype.play = function play() {
      testWindow.__e2eAudioPlayCalls = (testWindow.__e2eAudioPlayCalls ?? 0) + 1;
      this.dispatchEvent(new Event("play"));
      window.setTimeout(() => this.dispatchEvent(new Event("ended")), 35);
      return Promise.resolve();
    };
    const nativePause = HTMLMediaElement.prototype.pause;
    HTMLMediaElement.prototype.pause = function pause() {
      testWindow.__e2eAudioPauseCalls = (testWindow.__e2eAudioPauseCalls ?? 0) + 1;
      nativePause.call(this);
    };

    if (window.speechSynthesis) {
      window.speechSynthesis.speak = () => {
        testWindow.__e2eSpeechSynthesisCalls = (testWindow.__e2eSpeechSynthesisCalls ?? 0) + 1;
      };
    }
  });

  page.on("request", (request) => {
    const pathname = new URL(request.url()).pathname;
    if (/\/inbox\/[^/]+\/briefing\/?$/.test(pathname)) briefingPrefetches.push(pathname);
  });

  await page.route(/\/(?:auth|inbox|voice|dictate)\//, async (route) => {
    if (route.request().method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers: corsHeaders });
      return;
    }
    await route.fulfill(jsonResponse({ ok: true }));
  });
  await page.route("**/auth/session*", (route) => route.fulfill(jsonResponse({}, 401)));
  await page.route("**/auth/guest", (route) => route.fulfill(jsonResponse({
    access_token: "playwright-guest-token",
    token_type: "bearer",
    expires_at: "2027-01-01T00:00:00Z",
    user_id: "e2e-user",
    session_id: sessionId,
    is_guest: true,
    demo_inbox: true,
  })));
  await page.route("**/inbox/queue*", async (route) => {
    if (route.request().method() === "GET") queueRequests += 1;
    await route.fulfill(jsonResponse({
      groups: {
        URGENT: queueItems.filter((email) => email.bucket === "URGENT"),
        UNCERTAIN: queueItems.filter((email) => email.bucket === "UNCERTAIN"),
        FYI: queueItems.filter((email) => email.bucket === "FYI"),
        NOISE: queueItems.filter((email) => email.bucket === "NOISE"),
      },
      cursor: { cursor_index: 0, current_email_id: null },
      session: { last_briefed_at: null },
      inbound_email_domain: "example.test",
    }));
  });
  await page.route("**/inbox/briefing/started*", (route) => route.fulfill(jsonResponse({
    last_briefed_at: "2026-12-29T12:00:00Z",
  })));
  await page.route("**/dictate/**", async (route) => {
    if (route.request().method() === "GET" && new URL(route.request().url()).searchParams.get("full") === "true") {
      fullAudioRequests += 1;
    }
    await route.fulfill({
      status: 200,
      headers: { ...corsHeaders, "content-type": "audio/mpeg" },
      body: "mock-bulbul-audio",
    });
  });
  await page.route("**/voice/speech*", (route) => route.fulfill({
    status: 200,
    headers: { ...corsHeaders, "content-type": "audio/wav" },
    body: "mock-bulbul-prompt",
  }));
  await page.route("**/voice/cue/**", (route) => route.fulfill({
    status: 200,
    headers: { ...corsHeaders, "content-type": "audio/mpeg" },
    body: "mock-bulbul-cue",
  }));
  await page.route("**/inbox/draft-reply*", (route) => route.fulfill(jsonResponse({
    subject: "Re: Confirm the interview slot",
    recipient: "asha@example.test",
    body: "Thanks, I’ll confirm the interview slot by noon.",
  })));

  await page.goto("/");
  await expect(page.locator(".triage-email-card")).toHaveCount(queueItems.length);

  return {
    queueRequests: () => queueRequests,
    fullAudioRequests: () => fullAudioRequests,
    briefingPrefetches,
  };
}

test("briefing pauses for commands, reuses one Bulbul player, and completes only on the final Next", async ({ page }) => {
  const mocks = await installApiMocks(page);

  await page.getByRole("button", { name: "Play All Voice Summaries" }).click();
  const checkpoint = page.getByRole("region", { name: "Briefing command checkpoint" });
  await expect(checkpoint).toBeVisible();
  await expect(page.locator(".triage-active-email strong")).toHaveText("Confirm the interview slot");
  await expect(page.locator(".triage-assistant-status")).toHaveText("Waiting for your command…");

  const queueRequestsAtCheckpoint = mocks.queueRequests();
  await page.waitForTimeout(300);
  expect(mocks.queueRequests()).toBe(queueRequestsAtCheckpoint);
  expect(mocks.briefingPrefetches).toEqual([]);

  await checkpoint.getByRole("button", { name: "Read full" }).click();
  await expect.poll(mocks.fullAudioRequests).toBe(1);
  await expect(checkpoint).toBeVisible();

  await checkpoint.getByRole("button", { name: "Next" }).click();
  await expect(checkpoint).toBeVisible();
  await expect(page.locator(".triage-active-email strong")).toHaveText("Review the invoice details");

  await checkpoint.getByRole("button", { name: "Next" }).click();
  await expect(checkpoint).toBeVisible();
  await expect(page.locator(".triage-active-email strong")).toHaveText("Your electricity bill is ready");
  await checkpoint.getByRole("button", { name: "Next" }).click();
  await expect(page.locator(".triage-assistant-status")).toHaveText("All clear. Quiet again.");

  const audioState = await page.evaluate(() => {
    const testWindow = window as Window & {
      __e2eAudioCreations?: number;
      __e2eAudioPlayCalls?: number;
      __e2eAudioPauseCalls?: number;
      __e2eSpeechSynthesisCalls?: number;
      __e2eCreatedAudioUrls?: string[];
      __e2eRevokedAudioUrls?: string[];
    };
    return {
      creations: testWindow.__e2eAudioCreations,
      plays: testWindow.__e2eAudioPlayCalls,
      pauses: testWindow.__e2eAudioPauseCalls,
      browserSpeech: testWindow.__e2eSpeechSynthesisCalls,
      createdUrls: testWindow.__e2eCreatedAudioUrls?.length,
      revokedUrls: testWindow.__e2eRevokedAudioUrls?.length,
    };
  });
  expect(audioState.creations).toBe(1);
  expect(audioState.plays).toBeGreaterThan(3);
  expect(audioState.pauses).toBeGreaterThan(0);
  expect(audioState.browserSpeech).toBe(0);
  expect(audioState.createdUrls).toBeGreaterThan(3);
  expect(audioState.revokedUrls).toBeGreaterThan(3);
});

test("Stop exits the active per-email checkpoint", async ({ page }) => {
  await installApiMocks(page);

  await page.getByRole("button", { name: "Play All Voice Summaries" }).click();
  const checkpoint = page.getByRole("region", { name: "Briefing command checkpoint" });
  await expect(checkpoint).toBeVisible();
  await checkpoint.getByRole("button", { name: "Stop" }).click();
  await expect(checkpoint).toHaveCount(0);
  await expect(page.locator(".triage-assistant-status")).not.toHaveText("Waiting for your command…");
});

test("triage, search, Skip Noise, themes, and 400x678 layout stay usable", async ({ page }) => {
  await page.setViewportSize({ width: 400, height: 678 });
  await installApiMocks(page);

  const checkManually = page.locator(".triage-nav-item").filter({ hasText: "Check Manually" });
  await checkManually.click();
  await expect(page.locator(".triage-email-card")).toHaveCount(1);
  await expect(page.locator(".triage-email-card").first()).toContainText("Review the invoice details");

  await page.locator(".triage-nav-item").filter({ hasText: "FYI" }).click();
  await expect(page.locator(".triage-email-card").first()).toContainText("Your electricity bill is ready");
  await page.locator(".triage-nav-item").filter({ hasText: "Noise" }).click();
  await expect(page.locator(".triage-email-card").first()).toContainText("Weekly shopping offers");
  await page.getByRole("button", { name: "Skip Noise" }).click();

  await page.locator(".triage-nav-item").filter({ hasText: "All Inbox" }).click();
  await page.getByRole("textbox", { name: "Search inbox" }).fill("electricity");
  await expect(page.locator(".triage-email-card")).toHaveCount(1);
  await expect(page.locator(".triage-email-card").first()).toContainText("Your electricity bill is ready");

  await page.getByRole("button", { name: "Switch to light mode" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await page.getByRole("button", { name: "Switch to dark mode" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");

  await page.getByRole("textbox", { name: "Search inbox" }).fill("");
  const manualPill = page.locator(".triage-bucket-pill").filter({ hasText: "Check manually" });
  await page.locator(".triage-nav-item").filter({ hasText: "Check Manually" }).click();
  await expect(manualPill).toBeVisible();
  const pillWidth = await manualPill.evaluate((element) => ({
    clientWidth: element.clientWidth,
    scrollWidth: element.scrollWidth,
  }));
  expect(pillWidth.scrollWidth).toBeLessThanOrEqual(pillWidth.clientWidth + 1);

  const copyAddress = page.locator(".triage-private-actions .triage-private-copy");
  await expect(copyAddress).toBeVisible();
  const copyLayout = await copyAddress.evaluate((element) => ({
    clientWidth: element.clientWidth,
    scrollWidth: element.scrollWidth,
    right: element.getBoundingClientRect().right,
  }));
  expect(copyLayout.scrollWidth).toBeLessThanOrEqual(copyLayout.clientWidth + 1);
  expect(copyLayout.right).toBeLessThanOrEqual(400);
  const viewportWidth = await page.evaluate(() => document.documentElement.scrollWidth);
  expect(viewportWidth).toBeLessThanOrEqual(400);
});

test("reply composer creates a draft without sending mail", async ({ page }) => {
  await installApiMocks(page);

  const firstEmail = page.locator(".triage-email-card").first();
  await firstEmail.getByRole("button", { name: "Reply / Draft" }).click();
  const composer = page.getByRole("dialog", { name: "Reply to this email" });
  await expect(composer).toBeVisible();
  await composer.getByRole("textbox").fill("Thanks, I’ll confirm by noon.");
  await composer.getByRole("button", { name: "Draft reply" }).click();
  await expect(page.getByRole("region", { name: "Generated reply" })).toContainText(
    "Thanks, I’ll confirm the interview slot by noon.",
  );
});

test("Gmail forwarding confirmation stays dismissed after confirming and refreshing", async ({ page }) => {
  await installApiMocks(page, [...emails, forwardingConfirmationEmail]);
  await page.context().route("https://mail.google.com/**", (route) => route.fulfill({
    status: 200,
    contentType: "text/html",
    body: "<title>Gmail forwarding confirmed</title>",
  }));

  const banner = page.getByRole("region", { name: "Gmail forwarding confirmation" }).first();
  await expect(banner).toBeVisible();
  const popupPromise = page.waitForEvent("popup");
  await banner.getByRole("link", { name: "Confirm Forwarding" }).click();
  const popup = await popupPromise;
  await expect.poll(() => popup.url()).toContain("mail.google.com");
  await popup.close();

  await expect(page.getByRole("region", { name: "Gmail forwarding confirmation" })).toHaveCount(0);
  await page.locator(".triage-dashboard").getByRole("button", { name: "Refresh" }).click();
  await expect(page.getByRole("region", { name: "Gmail forwarding confirmation" })).toHaveCount(0);
  await expect(page.locator(".triage-nav-item").filter({ hasText: "Urgent" }).locator("b").last()).toHaveText("1");

  await page.reload();
  await expect(page.locator(".triage-email-card")).toHaveCount(5);
  await expect(page.getByRole("region", { name: "Gmail forwarding confirmation" })).toHaveCount(0);
  await page.locator(".triage-nav-item").filter({ hasText: "Urgent" }).last().click();
  await expect(page.locator(".triage-email-card")).toHaveCount(1);
  await expect(page.locator(".triage-email-card")).not.toContainText("Gmail Forwarding Confirmation");
});

test("Gmail forwarding confirmation can be manually dismissed across refresh", async ({ page }) => {
  await installApiMocks(page, [...emails, forwardingConfirmationEmail]);

  await page.getByRole("region", { name: "Gmail forwarding confirmation" }).first()
    .getByRole("button", { name: "Dismiss forwarding confirmation" }).click();
  await expect(page.getByRole("region", { name: "Gmail forwarding confirmation" })).toHaveCount(0);
  await page.reload();
  await expect(page.locator(".triage-email-card")).toHaveCount(5);
  await expect(page.getByRole("region", { name: "Gmail forwarding confirmation" })).toHaveCount(0);
});