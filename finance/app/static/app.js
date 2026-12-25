"use strict";

// The pages the server still has: sign-in, setup, and Plaid's bank connection. Everything else is in
// the native app.

const b64u = {
  dec(s) {
    s = s.replace(/-/g, "+").replace(/_/g, "/");
    while (s.length % 4) s += "=";
    return Uint8Array.from(atob(s), (c) => c.charCodeAt(0)).buffer;
  },
  enc(buf) {
    const bytes = new Uint8Array(buf);
    let s = "";
    for (const b of bytes) s += String.fromCharCode(b);
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  },
};

async function api(path, body) {
  const r = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Finance": "1" },
    body: JSON.stringify(body || {}),
    credentials: "same-origin",
  });
  const text = await r.text();
  let data;
  try { data = JSON.parse(text); } catch { data = { detail: text }; }
  if (!r.ok) throw new Error(data.detail || data.error || r.statusText);
  return data;
}

function say(text, isError) {
  const el = document.getElementById("msg");
  if (!el) return;
  el.textContent = text || "";
  el.classList.toggle("error", !!isError);
}

// ---------- passkeys ----------

function credentialToJSON(cred) {
  const r = cred.response;
  const out = {
    id: cred.id,
    rawId: b64u.enc(cred.rawId),
    type: cred.type,
    response: { clientDataJSON: b64u.enc(r.clientDataJSON) },
    clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
  };
  if (cred.authenticatorAttachment) out.authenticatorAttachment = cred.authenticatorAttachment;
  if (r.attestationObject) {
    out.response.attestationObject = b64u.enc(r.attestationObject);
    if (r.getTransports) out.response.transports = r.getTransports();
  }
  if (r.authenticatorData) {
    out.response.authenticatorData = b64u.enc(r.authenticatorData);
    out.response.signature = b64u.enc(r.signature);
    out.response.userHandle = r.userHandle ? b64u.enc(r.userHandle) : null;
  }
  return out;
}

async function createPasskey(code, label) {
  const o = await api("/api/register/options", { code });
  o.challenge = b64u.dec(o.challenge);
  o.user.id = b64u.dec(o.user.id);
  (o.excludeCredentials || []).forEach((c) => { c.id = b64u.dec(c.id); });
  const cred = await navigator.credentials.create({ publicKey: o });
  await api("/api/register/verify", { credential: credentialToJSON(cred), label });
}

async function usePasskey() {
  const o = await api("/api/auth/options");
  o.challenge = b64u.dec(o.challenge);
  (o.allowCredentials || []).forEach((c) => { c.id = b64u.dec(c.id); });
  const cred = await navigator.credentials.get({ publicKey: o });
  await api("/api/auth/verify", { credential: credentialToJSON(cred) });
}

// Back to the screen that asked for the sign-in (/login?next=/bills), so the app shows it again.
function signedIn() {
  const next = new URLSearchParams(location.search).get("next");
  location.href = ["/bills", "/insights", "/accounts", "/search"].includes(next) ? next : "/";
}

// ---------- Plaid Link ----------

const LINK_KEY = "finance_plaid_link";

// Inside the native app, the page talks to it through this handler.
const nativeApp = () => !!(window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.finance);
const tellApp = (message) => window.webkit.messageHandlers.finance.postMessage(message);

// After Plaid finishes, tell the app (it closes the sheet and reloads). The app's /link page shows
// only errors, so after a success it closes at once; the delay leaves an error on screen for a moment.
function finishLink(delay) {
  const quiet = nativeApp() && document.body.dataset.page === "link" &&
                !document.getElementById("msg")?.classList.contains("error");
  setTimeout(() => {
    if (nativeApp()) tellApp({ link: "done" });
    else location.href = "/";
  }, quiet ? 0 : delay);
}

// Nothing was connected, or saving it failed: the app's see-through page closes on its own, after a
// moment to read an error. False outside the app.
function closeLink(delay) {
  if (!nativeApp()) return false;
  setTimeout(() => tellApp({ link: "closed" }), delay);
  return true;
}

function plaidHandler(token, extra) {
  return Plaid.create({
    token,
    ...extra,
    // The app shows its own Cancel until Plaid's box, which has one, is up.
    onEvent: (name) => { if (name === "OPEN" && nativeApp()) tellApp({ opened: true }); },
    onSuccess: async (publicToken, metadata) => {
      const state = JSON.parse(localStorage.getItem(LINK_KEY) || "{}");
      localStorage.removeItem(LINK_KEY);
      try {
        if (state.itemId) {
          const r = await api("/api/plaid/updated",
                              { item_id: state.itemId, selected: (metadata.accounts || []).length,
                                investments: !!state.investments });
          if (state.investments) {
            say("Investments added. Holdings and activity load with the next sync, in a minute or two.");
            finishLink(2500);
            return;
          }
          if (state.chooseAccounts && !r.added) {
            say("Plaid did not share any new accounts. For banks that sign in on their own site, like Chase, " +
                "the bank decides what is shared: allow the account in the bank's linked apps settings, then try again.", true);
            finishLink(9000);
            return;
          }
          say(r.added ? `Added ${r.added} account${r.added > 1 ? "s" : ""}. Transactions follow in a few minutes.`
                      : "Updated.");
          finishLink(1800);
          return;
        }
        await api("/api/plaid/exchange", { public_token: publicToken, institution: metadata.institution,
                                           investments: !!state.investments });
        say("Connected. The first transactions can take a few minutes.");
        finishLink(1500);
      } catch (e) {
        say(e.message, true);
        closeLink(4000);
      }
    },
    onExit: (err) => {
      if (err) say(err.display_message || err.error_message || "Bank connection was not completed.", true);
      if (closeLink(err ? 4000 : 0)) return;
      if (document.body.dataset.page === "oauth") setTimeout(() => { location.href = "/"; }, 2500);
    },
  });
}

// investments: on an existing connection, ask for Investments consent; on a new one, connect a
// retirement plan site for Investments only (no bank transactions).
async function openLink(itemId, chooseAccounts, investments) {
  say("");
  try {
    const { link_token } = await api("/api/plaid/link-token",
                                     { item_id: itemId || undefined, accounts: !!chooseAccounts, investments: !!investments });
    // Saved so the OAuth return page can resume the same Link session.
    localStorage.setItem(LINK_KEY, JSON.stringify({ token: link_token, itemId: itemId || null,
                                                    chooseAccounts: !!chooseAccounts, investments: !!investments }));
    plaidHandler(link_token).open();
  } catch (e) {
    say(e.message, true);
    closeLink(4000);
  }
}

// ---------- pages ----------

const pages = {
  setup() {
    const form = document.getElementById("setup-form");
    if (!form) return;
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      say("Waiting for passkey");
      try {
        await createPasskey(form.code.value, form.label.value || "Passkey");
        location.href = "/";
      } catch (e) { say(e.message, true); }
    });
  },

  login() {
    document.getElementById("signin").addEventListener("click", async () => {
      say("");
      try { await usePasskey(); signedIn(); } catch (e) { say(e.message, true); }
    });
    document.getElementById("code-form").addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const msg = document.getElementById("code-msg");
      msg.textContent = "";
      try { await api("/api/signin-code/use", { code: ev.target.code.value }); signedIn(); }
      catch (e) { msg.textContent = e.message; }
    });
  },

  // Plaid Link alone, for the app's sheet (/link?link=…&item=…).
  link() {
    const params = new URLSearchParams(location.search);
    const item = params.get("item") || null;
    const start = () => ({
      connect: () => openLink(null), invest: () => openLink(null, false, true),
      reconnect: () => openLink(item), accounts: () => openLink(item, true),
      investments: () => openLink(item, false, true),
    }[params.get("link")] || (() => say("Unknown bank action.", true)))();
    if (window.Plaid) start(); else window.addEventListener("load", start);
  },

  oauth() {
    const state = JSON.parse(localStorage.getItem(LINK_KEY) || "{}");
    if (!state.token) { say("This bank connection expired. Start again from Settings, Connections.", true); return; }
    plaidHandler(state.token, { receivedRedirectUri: window.location.href }).open();
  },
};

document.addEventListener("DOMContentLoaded", () => {
  const start = pages[document.body.dataset.page];
  if (start) start();
});
