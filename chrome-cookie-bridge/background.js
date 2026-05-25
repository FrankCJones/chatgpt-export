// ChatGPT Cookie Bridge -- background service worker
//
// What this does (and only this):
//   1. Wakes up every 30 seconds via chrome.alarms.
//   2. Calls GET http://127.0.0.1:47821/need-cookies.
//        - If the listener isn't running, the fetch errors and we no-op.
//        - If `need == false`, we no-op.
//        - If `need == true`, we proceed to step 3.
//   3. Reads chatgpt.com cookies via chrome.cookies.getAll().
//   4. POSTs them as a `name=value; name=value; ...` header to /cookies.
//   5. Records last_sync_iso / last_sync_count for the popup to read.
//
// What this DOES NOT do (audit-friendly):
//   - No content scripts (so no per-page-load JS injection).
//   - No tabs / webNavigation / scripting permissions.
//   - No outbound calls except to https://chatgpt.com/* (cookie reads) and
//     http://127.0.0.1:47821/* (the bridge).
//   - No eval, no innerHTML, no JSON.parse on untrusted server responses.
//     The only payload we parse is a {"need": bool, "ts": string} object
//     from localhost; we coerce values defensively.
//
// MV3 service worker realities:
//   - The worker is terminated when idle. State across firings lives in
//     chrome.storage.local (durable) or is recomputed.
//   - chrome.alarms (NOT setInterval) is the supported wake-up mechanism.
//   - Minimum periodInMinutes in Chrome dev/release is 0.5 (30s); we use it.

const BRIDGE_HOST = "http://127.0.0.1:47821";
const COOKIE_DOMAIN_FILTER = ".chatgpt.com";
const ALARM_NAME = "cookie-bridge-poll";
const POLL_PERIOD_MIN = 0.5; // 30 seconds

// --------------------------------------------------------------- lifecycle

// Create / refresh the alarm whenever the extension is installed, updated,
// or Chrome is restarted. chrome.alarms persists across worker restarts;
// re-creating with the same name is idempotent.
chrome.runtime.onInstalled.addListener(async () => {
  await chrome.alarms.create(ALARM_NAME, {
    periodInMinutes: POLL_PERIOD_MIN,
  });
  await chrome.storage.local.set({
    install_iso: new Date().toISOString(),
    last_sync_iso: null,
    last_sync_count: 0,
    last_attempt_iso: null,
    last_listener_reachable: null,
  });
});

chrome.runtime.onStartup.addListener(async () => {
  // Defensive: in case the alarm got cleared, restore it on Chrome start.
  await chrome.alarms.create(ALARM_NAME, {
    periodInMinutes: POLL_PERIOD_MIN,
  });
});

// --------------------------------------------------------------- main loop

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name !== ALARM_NAME) return;
  await pollOnce();
});

// Popup uses runtime messaging to trigger an immediate sync attempt without
// waiting for the next 30s alarm. Returns the same status the alarm path
// would have stored, so the popup can update its UI directly.
chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg && msg.kind === "sync-now") {
    pollOnce()
      .then((status) => sendResponse({ ok: true, status }))
      .catch((err) => sendResponse({ ok: false, error: String(err) }));
    return true; // keep the channel open for the async response
  }
});

// --------------------------------------------------------------- workhorse

/**
 * One cycle: ask the listener whether it wants cookies; if so, deliver them.
 * Always updates last_attempt_iso and last_listener_reachable. Updates
 * last_sync_iso / last_sync_count only on a successful POST.
 *
 * Returns a status object the popup uses for its UI. Never throws -- network
 * errors and listener-not-running are normal and silent.
 */
async function pollOnce() {
  const status = {
    ts: new Date().toISOString(),
    listener_reachable: false,
    delivered: false,
    delivered_count: 0,
    error: null,
  };

  // Step 1: probe the listener.
  let need;
  try {
    const r = await fetch(`${BRIDGE_HOST}/need-cookies`, {
      method: "GET",
      cache: "no-store",
    });
    status.listener_reachable = true;
    if (!r.ok) {
      status.error = `need-cookies returned HTTP ${r.status}`;
      await persistAttempt(status);
      return status;
    }
    const payload = await r.json();
    need = payload && payload.need === true;
  } catch (e) {
    // Listener not running, or network issue. Both are routine; log only
    // to memory state, not console (the worker may run for hours).
    status.error = `unreachable: ${String(e).slice(0, 80)}`;
    await persistAttempt(status);
    return status;
  }

  if (!need) {
    await persistAttempt(status);
    return status;
  }

  // Step 2: read cookies. We make multiple queries and merge because
  // different filter shapes yield different subsets:
  //   - { url } applies full cookie-matching (Domain + Path + Secure)
  //     and silently excludes cookies with non-default Path, partitioned
  //     cookies, or cookies whose Domain attribute doesn't quite match.
  //   - { domain: "chatgpt.com" } is more permissive: any cookie whose
  //     domain matches or is a subdomain of chatgpt.com.
  //   - Repeating with partitionKey covers CHIPS-partitioned cookies,
  //     which Cloudflare increasingly uses for cf_clearance.
  // Empirically (Phase 1 first run) the URL-form returned 10 of ~26
  // cookies including the session token but NOT cf_clearance. The
  // domain-form fallback recovers the remainder.
  const cookies = await gatherChatGPTCookies();

  // Format as a request-style cookie header: "name=value; name=value; ...".
  // The export script already parses this format; nothing to translate.
  const header = cookies
    .map((c) => `${c.name}=${c.value}`)
    .join("; ");

  // Step 3: deliver.
  try {
    const r = await fetch(`${BRIDGE_HOST}/cookies`, {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        cookie_header: header,
        cookie_count: cookies.length,
        ts: new Date().toISOString(),
      }),
    });
    if (!r.ok) {
      status.error = `cookies POST returned HTTP ${r.status}`;
      await persistAttempt(status);
      return status;
    }
    status.delivered = true;
    status.delivered_count = cookies.length;
    await chrome.storage.local.set({
      last_sync_iso: status.ts,
      last_sync_count: cookies.length,
    });
  } catch (e) {
    status.error = `POST failed: ${String(e).slice(0, 80)}`;
  }

  await persistAttempt(status);
  return status;
}

/**
 * Collect every chatgpt.com cookie the extension has permission to see,
 * across the multiple filter shapes the chrome.cookies API exposes.
 * De-duplicates by cookie name (last write wins, but for chatgpt.com
 * we don't expect collisions across filter results).
 */
async function gatherChatGPTCookies() {
  const byName = new Map();

  async function tryQuery(filter) {
    try {
      const got = await chrome.cookies.getAll(filter);
      for (const c of got) byName.set(c.name, c);
    } catch (_e) {
      // Some filter shapes are rejected on older Chrome builds; just skip.
    }
  }

  // URL filter (full match including Path/Secure).
  await tryQuery({ url: "https://chatgpt.com/" });

  // Domain filter (more permissive; ignores Path).
  await tryQuery({ domain: "chatgpt.com" });

  // Partitioned cookies under chatgpt.com top-level. Cloudflare's
  // cf_clearance increasingly arrives partitioned, especially when a
  // page renders any iframe.
  await tryQuery({
    url: "https://chatgpt.com/",
    partitionKey: { topLevelSite: "https://chatgpt.com" },
  });

  // Last-resort sweep: pull every cookie the extension has access to,
  // and keep those whose domain attribute matches chatgpt.com. Catches
  // anything the structured filters above missed.
  try {
    const all = await chrome.cookies.getAll({});
    for (const c of all) {
      const d = c.domain || "";
      const dom = d.startsWith(".") ? d.slice(1) : d;
      if (dom === "chatgpt.com" || dom.endsWith(".chatgpt.com")) {
        byName.set(c.name, c);
      }
    }
  } catch (_e) { /* fine */ }

  return Array.from(byName.values());
}

async function persistAttempt(status) {
  await chrome.storage.local.set({
    last_attempt_iso: status.ts,
    last_listener_reachable: status.listener_reachable,
    last_error: status.error,
  });
}
