// Popup UI logic. Reads cached state from chrome.storage.local, plus does
// a one-shot reachability probe of the listener so the user can tell at a
// glance whether the bridge is currently usable.
//
// "Sync now" sends a runtime message to the background worker, which
// performs an immediate poll cycle (instead of waiting up to 30s for the
// next alarm) and reports back the outcome.

const BRIDGE_HOST = "http://127.0.0.1:47821";

// --------------------------------------------------------------- helpers

function fmtAge(iso) {
  if (!iso) return "never";
  const ms = Date.now() - new Date(iso).getTime();
  if (ms < 60_000) return `${Math.max(1, Math.round(ms / 1000))}s ago`;
  if (ms < 3_600_000) return `${Math.round(ms / 60_000)}m ago`;
  return `${Math.round(ms / 3_600_000)}h ago`;
}

function setText(id, text, cls) {
  const el = document.getElementById(id);
  el.textContent = text;
  el.className = cls ? `v ${cls}` : "v";
}

// --------------------------------------------------------------- render

async function renderFromStorage() {
  const s = await chrome.storage.local.get([
    "last_sync_iso",
    "last_sync_count",
    "last_listener_reachable",
    "last_error",
  ]);
  setText("last-sync", fmtAge(s.last_sync_iso), s.last_sync_iso ? "ok" : "muted");
  setText(
    "last-count",
    s.last_sync_count ? String(s.last_sync_count) : "—",
    s.last_sync_count ? "ok" : "muted",
  );

  const errRow = document.getElementById("error-row");
  if (s.last_error) {
    errRow.style.display = "";
    setText("last-error", s.last_error, "err");
  } else {
    errRow.style.display = "none";
  }
}

async function probeListener() {
  setText("listener", "checking…", "muted");
  try {
    const r = await fetch(`${BRIDGE_HOST}/need-cookies`, {
      method: "GET",
      cache: "no-store",
    });
    if (r.ok) {
      setText("listener", "reachable", "ok");
    } else {
      setText("listener", `HTTP ${r.status}`, "err");
    }
  } catch (e) {
    setText("listener", "not running", "err");
  }
}

// --------------------------------------------------------------- actions

document.getElementById("sync-now").addEventListener("click", async () => {
  const btn = document.getElementById("sync-now");
  btn.disabled = true;
  btn.textContent = "Syncing…";
  try {
    const resp = await chrome.runtime.sendMessage({ kind: "sync-now" });
    if (resp && resp.ok && resp.status && resp.status.delivered) {
      btn.textContent = `Sent ${resp.status.delivered_count} cookies`;
    } else if (resp && resp.ok && resp.status && resp.status.listener_reachable) {
      btn.textContent = "Listener says no";
    } else {
      btn.textContent = "Listener unreachable";
    }
  } catch (e) {
    btn.textContent = "Error";
  }
  await renderFromStorage();
  await probeListener();
  setTimeout(() => {
    btn.disabled = false;
    btn.textContent = "Sync now";
  }, 1500);
});

// Initial render. probeListener runs in parallel with the storage read so
// the popup feels responsive even if either call is slow.
renderFromStorage();
probeListener();
