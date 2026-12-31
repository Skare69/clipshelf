/* clipshelf web app — admin panel: users, invitations, collections, LLM, screening. */
"use strict";

import { ICONS, S, api, banner, confirmDialog, el, fmtDate, icon, onEnter, out, sensitive, toast, vhead } from "./core.js";
import { renderToc } from "./panels.js";

const errNode = e => el("p", { class: "err", text: e.message });
const showNote = (node, ok, text) => { node.className = ok ? "hint" : "err"; node.textContent = text; node.hidden = false; };
// A head written as "#Joined" is a number or date column: right-aligned, tabular.
const table = (heads, rows) => el("div", { class: "tablewrap" }, el("table", {},
  el("thead", {}, el("tr", {}, ...heads.map(h => h.startsWith("#")
    ? el("th", { class: "num", text: h.slice(1) }) : el("th", { text: h })))),
  el("tbody", {}, ...rows)));
/* ---------- admin ---------- */
async function renderAdmin() {
  if (!S.me?.user.is_app_admin) return;
  vhead.replaceChildren(el("div", { class: "vhead" }, el("div", { class: "vtitle" }, el("h1", { text: "Admin" }),
    el("div", { class: "vsub", text: "Accounts, invitations, shared collections, and the model endpoint for this server." }))));
  const wrap = el("div", {}, el("p", { class: "hint", role: "status", text: "Loading…" }));
  out.replaceChildren(wrap);
  renderToc();
  const [users, invs, cols, llm, scr] = await Promise.allSettled([
    api("/api/admin/users"), api("/api/admin/invitations"),
    api("/api/admin/collections"), api("/api/admin/llm"), api("/api/admin/screening")
  ]);
  wrap.replaceChildren();
  wrap.append(adminUsers(users.status === "fulfilled" ? users.value.users : null,
    users.status === "rejected" ? users.reason : null));
  wrap.append(adminInvitations(invs.status === "fulfilled" ? invs.value.invitations : null,
    invs.status === "rejected" ? invs.reason : null));
  wrap.append(adminCollections(cols.status === "fulfilled" ? cols.value.collections : null,
    cols.status === "rejected" ? cols.reason : null));
  wrap.append(adminLlm(llm.status === "fulfilled" ? llm.value.llm : null,
    llm.status === "rejected" ? llm.reason : null,
    scr.status === "fulfilled" ? scr.value.screening : null,
    scr.status === "rejected" ? scr.reason : null));
}
function adminUsers(users, err) {
  const p = el("section", { class: "panel" }, el("h2", { text: "Accounts" }));
  if (err) return p.append(errNode(err)), p;
  const rows = (users || []).map(u => {
    const acts = el("div", { class: "acts" });
    const toggle = el("button", { class: "btn small", type: "button",
      text: u.is_active ? "Disable" : "Re-enable" });
    toggle.addEventListener("click", async () => {
      const vals = await confirmDialog({
        head: (u.is_active ? "Disable" : "Re-enable") + " " + u.email + "?",
        text: u.is_active
          ? "Access and sessions are revoked; identity, content, memberships and ownership are preserved. Re-enabling allows fresh login."
          : "The old password is invalidated; sign-in needs a fresh reset link (Recover). Previously revoked sessions stay revoked.",
        ok: u.is_active ? "Disable" : "Re-enable", danger: u.is_active });
      if (!vals) return;
      try { await sensitive(`/api/admin/users/${u.id}/status`, { active: !u.is_active }); renderAdmin(); }
      catch (e) { if (e.status !== 401 && !e.cancelled) banner("err", e.message, { sticky: true }); }
    });
    const rec = el("button", { class: "btn small", type: "button", text: "Recover" });
    rec.addEventListener("click", async () => {
      const vals = await confirmDialog({
        head: "Exceptional recovery for " + u.email + "?",
        text: "Use only when password AND mailbox access are both lost. This creates a reset link that grants full control of the account — handle it like a key. Sessions are invalidated; MFA is never removed.",
        ok: "Create reset link",
        fields: [{ name: "reauth_password", label: "Your current password", type: "password", required: true }] });
      if (!vals) return;
      try {
        const j = await sensitive(`/api/admin/users/${u.id}/recover`, vals);
        await confirmDialog({ head: "Reset link created",
          text: "Copy it now and deliver it through a trusted channel. It is not emailed.",
          ok: "Done", danger: false,
          fields: [{ name: "url", label: "Reset link (copy it now)", value: j.reset_url }] });
      } catch (e) { if (e.status !== 401 && !e.cancelled) banner("err", e.message, { sticky: true }); }
    });
    acts.append(toggle, rec);
    return el("tr", {},
      el("td", {}, el("b", { text: u.email }),
        u.is_app_admin ? el("span", { class: "badge ink", text: "Admin", style: "margin-left:8px" }) : null),
      el("td", { text: u.is_verified ? "Yes" : "No" }),
      el("td", { class: "num", text: fmtDate(u.date_joined) }),
      el("td", {}, el("span", { class: "badge " + (u.is_active ? "ok" : "err"),
        text: u.is_active ? "Active" : "Disabled" })),
      el("td", {}, acts));
  });
  p.append(table(["Email", "Verified", "#Joined", "Status", ""], rows));
  p.append(el("p", { class: "hint", text: "Recovery uses the framework's reset tokens under the same account id and never removes MFA. Disabling never deletes content." }));
  return p;
}
function adminInvitations(invs, err) {
  const p = el("section", { class: "panel" }, el("h2", { text: "Invitations" }));
  if (err) return p.append(errNode(err)), p;
  const form = el("form", { class: "field" },
    el("label", { for: "invEmail", text: "Invite by email" }),
    el("div", { class: "row" },
      el("input", { type: "email", id: "invEmail", required: true, class: "grow", autocomplete: "off" }),
      el("button", { class: "btn primary", type: "submit", text: "Create invitation" })));
  form.addEventListener("submit", async ev => {
    ev.preventDefault();
    const email = form.querySelector("input").value.trim();
    try {
      const j = await sensitive("/api/admin/invitations", { email });
      const url = j.invitation?.url;
      await confirmDialog({ head: "Invitation created for " + email,
        text: "Copy the link now and deliver it yourself — this is the only time it is shown (tokens are stored hashed). If it is lost, create a new invitation; used and expired ones never block a fresh link.",
        ok: "Done", danger: false,
        fields: url ? [{ name: "url", label: "Invitation link (copy it now)", value: url }] : [] });
      renderAdmin();
    } catch (e) { if (e.status !== 401 && !e.cancelled) banner("err", e.message, { sticky: true }); }
  });
  const rows = (invs || []).map(v => {
    const status = v.used_at ? "Used" : (new Date(v.expires_at) < new Date() ? "Expired" : "Pending");
    return el("tr", {},
      el("td", { text: v.email }),
      el("td", { class: "num", text: fmtDate(v.created_at) }),
      el("td", { class: "num", text: fmtDate(v.expires_at) }),
      el("td", {}, el("span", { class: "badge " + ({ Used: "", Expired: "err", Pending: "ok" }[status]), text: status })));
  });
  p.append(form,
    rows.length ? table(["Email", "#Created", "#Expires", "Status"], rows) : "",
    el("p", { class: "hint", text: "Invitations are single-use, expiring links; the recipient picks their own password and verifies the email. SMTP is not involved. The full link is shown only once, at creation." }));
  return p;
}
function adminCollections(cols, err) {
  const p = el("section", { class: "panel" }, el("h2", { text: "Shared collections" }));
  if (err) return p.append(errNode(err)), p;
  if (!(cols || []).length) return p.append(el("p", { class: "hint", text: "No shared collections exist. Personal collections are never listed here." })), p;
  p.append(table(["Collection", "Owner", "#Members", "Succession"], (cols || []).map(c => {
      const activeMembers = (c.members || []).filter(m => m.is_active && m.id !== c.owner.id);
      const sel = el("select", { "aria-label": "New owner for " + c.name },
        ...activeMembers.map(m => el("option", { value: m.id, text: m.email })));
      const btn = el("button", { class: "btn small", type: "button", text: "Transfer" });
      if (c.owner.is_active || !activeMembers.length)
        btn.disabled = true,
        btn.title = c.owner.is_active ? "Disable the owner account first." : "No active member to transfer to.";
      btn.addEventListener("click", async () => {
        const vals = await confirmDialog({
          head: `Transfer “${c.name}”?`,
          text: `Ownership moves to the selected active member. The previous owner stays a member. Personal collections are never transferable.`,
          ok: "Transfer ownership",
          fields: [{ name: "reauth_password", label: "Your current password", type: "password", required: true }] });
        if (!vals) return;
        try {
          await sensitive(`/api/admin/collections/${c.id}/transfer`, { owner_id: sel.value, ...vals });
          toast("Ownership transferred."); renderAdmin();
        } catch (e) { if (e.status !== 401 && !e.cancelled) banner("err", e.message, { sticky: true }); }
      });
      return el("tr", {},
        el("td", { text: c.name }),
        el("td", {}, c.owner.email, " ",
          el("span", { class: "badge " + (c.owner.is_active ? "ok" : "err"),
            text: c.owner.is_active ? "Active" : "Disabled" })),
        el("td", { class: "num", text: String((c.members || []).length + 1) }),
        el("td", {}, el("div", { class: "acts" }, sel, btn)));
    })),
    el("p", { class: "hint", text: "Succession requires a disabled owner and an existing active member. The admin never gains content access through a transfer." }));
  return p;
}
/* Base URLs are stable; model names are not, so those are fetched, never hardcoded.
   Vision is required — the capability check sends an image. */
const LLM_PROVIDERS = [
  { id: "", label: "Custom / OpenAI-compatible", url: "" },
  { id: "openai", label: "OpenAI", url: "https://api.openai.com/v1" },
  { id: "anthropic", label: "Anthropic", url: "https://api.anthropic.com/v1" },
  { id: "gemini", label: "Google Gemini", url: "https://generativelanguage.googleapis.com/v1beta/openai" },
  { id: "openrouter", label: "OpenRouter", url: "https://openrouter.ai/api/v1" },
  { id: "groq", label: "Groq", url: "https://api.groq.com/openai/v1" },
  { id: "mistral", label: "Mistral", url: "https://api.mistral.ai/v1" },
  { id: "xai", label: "xAI", url: "https://api.x.ai/v1" },
  { id: "zai", label: "Z.AI (GLM)", url: "https://api.z.ai/api/paas/v4" },
  { id: "zai-coding", label: "Z.AI Coding Plan (GLM)", url: "https://api.z.ai/api/coding/paas/v4" },
  { id: "ollama", label: "Ollama (local)", url: "http://localhost:11434/v1", local: true },
  { id: "llamacpp", label: "llama.cpp (local)", url: "http://localhost:8080/v1", local: true },
  { id: "lmstudio", label: "LM Studio (local)", url: "http://localhost:1234/v1", local: true },
  { id: "vllm", label: "vLLM (local)", url: "http://localhost:8000/v1", local: true },
];
/* Number inputs accept exponent notation ("6e3" is 6000), which parseInt
   truncates (parseInt("6e3") === 6, so the clamp would send 500). valueAsNumber
   keeps the real number; empty or non-numeric input is NaN and falls back. */
const inputNumber = (input, fallback) =>
  Number.isFinite(input.valueAsNumber) ? input.valueAsNumber : fallback;
function adminLlm(llm, err, scr, scrErr) {
  const p = el("section", { class: "panel" }, el("h2", { text: "Model endpoint" }));
  if (err) return p.append(errNode(err)), p;
  const base = el("input", { type: "url", id: "llmBase", value: llm.base_url || "", placeholder: "https://llm.example.internal/v1" });
  let modelCtl = el("input", { type: "text", id: "llmModel", class: "grow",
    value: llm.model || "", placeholder: "model name" });
  const modelValue = () => modelCtl.value.trim();
  const textModel = () => {
    const input = el("input", { type: "text", id: "llmModel", class: "grow",
      value: modelValue(), placeholder: "model name" });
    modelCtl.replaceWith(input); modelCtl = input;
  };
  const showModels = list => {
    const current = modelValue();
    const custom = el("option", { text: "Type a name instead…" });
    const sel = el("select", { id: "llmModel", class: "grow" },
      el("option", { value: "", text: "Choose a model…", disabled: true }),
      ...[...new Set([current, ...list].filter(Boolean))].map(m => el("option", { value: m, text: m })),
      custom);
    sel.value = current;
    let picked = current;   // the restore point when the admin escapes to free text
    sel.addEventListener("change", () => {
      if (sel.selectedOptions[0] !== custom) { picked = sel.value; return; }
      sel.value = picked; textModel(); modelCtl.focus();
    });
    modelCtl.replaceWith(sel); modelCtl = sel;
  };
  const load = el("button", { class: "btn", type: "button", text: "Load models" });
  const conc = el("input", { type: "number", id: "llmConc", min: 1, max: 8, value: llm.concurrency ?? 2 });
  const outTok = el("input", { type: "number", id: "llmOutTok", min: 500, max: 8000, value: llm.output_tokens ?? 4000 });
  /* No step attribute: the browser's default step 1 lets any integer in the
     range pass native validation (step 100 refused 4096 and friends with only
     a tooltip). The typed value must reach the server unclamped. */
  const outTokErr = el("p", { class: "err", hidden: true });
  const key = el("input", { type: "password", id: "llmKey", placeholder: llm.has_api_key ? "Saved — leave blank to keep" : "No key set (optional for local endpoints)", autocomplete: "new-password" });
  const clear = el("input", { type: "checkbox", id: "llmClearKey" });
  const withKey = b => { if (clear.checked) b.api_key = ""; else if (key.value) b.api_key = key.value; return b; };
  const provider = el("select", { id: "llmProvider" }, ...LLM_PROVIDERS.map(o => el("option", { value: o.id, text: o.label })));
  const known = LLM_PROVIDERS.find(o => o.url && (llm.base_url || "").replace(/\/+$/, "") === o.url);
  provider.value = known ? known.id : "";
  const localHint = el("p", { class: "help", hidden: !known?.local,
    text: "Clipshelf runs in a container, so localhost is the container itself — use the host's address." });
  provider.addEventListener("change", () => {
    const o = LLM_PROVIDERS.find(x => x.id === provider.value) || {};
    if (o.url) base.value = o.url;
    localHint.hidden = !o.local;
    key.value = "";
    if (modelCtl.tagName === "SELECT") textModel();
  });
  base.addEventListener("input", () => { if (modelCtl.tagName === "SELECT") textModel(); });
  outTok.addEventListener("input", () => { outTokErr.hidden = true; });
  const note = el("p", { class: "hint", hidden: true });
  const check = el("button", { class: "btn", type: "button", text: "Check connection" });
  const setCheck = s => {
    check.disabled = s === "busy";
    check.className = "btn" + (s === "ok" ? " done" : "");
    if (s === "busy") check.replaceChildren(el("span", { class: "spin" }), "Checking…");
    else if (s === "ok") check.replaceChildren(icon(ICONS.check), "Connection works");
    else check.replaceChildren("Check connection");
  };
  setCheck(llm.verified_at ? "ok" : "idle");
  const form = el("form", {},
    el("div", { class: "field" }, el("label", { for: "llmProvider", text: "Provider" }), provider,
      el("p", { class: "help", text: "Presets fill the base URL. Any OpenAI-compatible endpoint works; vision is required." })),
    el("div", { class: "field" }, el("label", { for: "llmBase", text: "Base URL" }), base, localHint),
    el("div", { class: "field" }, el("label", { for: "llmModel", text: "Model" }),
      el("div", { class: "row" }, modelCtl, load),
      el("p", { class: "help", text: "Load models asks the endpoint which models it has and turns this into a list to pick from." })),
    el("div", { class: "field" }, el("label", { for: "llmConc", text: "Concurrent requests" }), conc),
    el("div", { class: "field" }, el("label", { for: "llmOutTok", text: "Max output tokens" }), outTok, outTokErr,
      el("p", { class: "help", text: "Reasoning models think before they answer and need more tokens. Raise this when captures fail at the output limit. Allowed range: 500 to 8000." })),
    el("div", { class: "field" }, el("label", { for: "llmKey", text: "API key" }), key,
      el("p", { class: "help", text: "Write-only: never returned by the server. Leave blank to keep a key for this endpoint; changing the URL clears it." })),
    el("div", { class: "field" },
      el("label", { class: "check", for: "llmClearKey" }, clear, "Clear the saved key")),
    el("div", { class: "acts" },
      el("button", { class: "btn primary", type: "submit", text: "Save settings" }),
      check),
    note);
  form.addEventListener("input", () => setCheck("idle"));
  form.addEventListener("change", () => setCheck("idle"));
  load.addEventListener("click", async () => {
    load.disabled = true; load.textContent = "Loading…";
    try {
      const b = withKey({ base_url: base.value.trim() });
      const list = (await sensitive("/api/admin/llm/models", b)).models || [];
      if (base.value.trim() !== b.base_url) return;
      if (list.length) showModels(list);
      else if (modelCtl.tagName === "SELECT") textModel();
      showNote(note, list.length, list.length
        ? `${list.length} models offered — pick one in the Model box.`
        : "The endpoint listed no models; type the name instead.");
    } catch (e) { if (e.status !== 401 && !e.cancelled) showNote(note, false, e.message); }
    finally { load.disabled = false; load.textContent = "Load models"; }
  });
  const typedOutTok = () => inputNumber(outTok, 4000);
  const outTokValue = () => Math.min(8000, Math.max(500, typedOutTok()));
  const body = () => ({ base_url: base.value.trim(), model: modelValue(),
    concurrency: Math.min(8, Math.max(1, inputNumber(conc, 1))),
    output_tokens: outTokValue() });
  form.addEventListener("submit", async ev => {
    ev.preventDefault();
    const b = withKey(body());
    try { await sensitive("/api/admin/llm", b); key.value = ""; clear.checked = false;
      toast("Interpretation settings saved."); renderAdmin(); }
    catch (e) { if (e.status !== 401 && !e.cancelled) banner("err", e.message, { sticky: true }); }
  });
  check.addEventListener("click", async () => {
    /* The probe clamps a typed value into the allowed range; surface that
       instead of hiding it (a clamped probe does not tell what Save will store). */
    const typed = typedOutTok();
    const clamped = outTokValue();
    outTokErr.hidden = clamped === typed;
    outTokErr.textContent = clamped === typed ? ""
      : `Check used ${clamped} — the allowed range is 500 to 8000.`;
    const b = withKey({ base_url: base.value.trim(), model: modelValue(),
      output_tokens: clamped });
    const before = [base.value.trim(), modelValue(), key.value, conc.value, outTok.value, clear.checked].join("\n");
    note.hidden = true;
    setCheck("busy");
    try {
      const j = await sensitive("/api/admin/llm/check", b);
      if ([base.value.trim(), modelValue(), key.value, conc.value, outTok.value, clear.checked].join("\n") !== before)
        setCheck("idle");
      else if (j.check?.ok) setCheck("ok");
      else { setCheck("idle"); showNote(note, false, j.check?.message || "check failed"); }
    } catch (e) {
      setCheck("idle");
      if (e.status !== 401 && !e.cancelled) showNote(note, false, e.message);
    }
  });
  p.append(form,
    el("p", { class: "hint", text: "One admin-managed endpoint serves every capture, including Personal collections. The key stays server-side." }));
  if (scrErr) return p.append(errNode(scrErr)), p;
  const sKey = el("input", { type: "password", id: "scrKey", autocomplete: "new-password",
    placeholder: scr?.has_api_key ? "saved key present"
      : scr?.env_fallback ? "using TYPESAFE_API_KEY from the environment" : "API key" });
  const sClear = el("input", { type: "checkbox", id: "scrClearKey" });
  const sBody = () => sClear.checked ? { api_key: "" } : sKey.value ? { api_key: sKey.value } : {};
  const sNote = el("p", { class: "hint", hidden: true });
  const sTest = el("button", { class: "btn", type: "button", text: "Test" });
  const sForm = el("form", {},
    el("div", { class: "field" }, el("label", { for: "scrKey", text: "API key" }), sKey,
      el("p", { class: "help", text: "Optional guard rail against prompt injection in captured pages. Without a key, interpretation runs unguarded." })),
    el("div", { class: "field" },
      el("label", { class: "check", for: "scrClearKey" }, sClear, "Clear the saved key")),
    el("div", { class: "acts" },
      el("button", { class: "btn primary", type: "submit", text: "Save" }),
      sTest),
    sNote);
  sForm.addEventListener("submit", async ev => {
    ev.preventDefault();
    try { await sensitive("/api/admin/screening", sBody()); sKey.value = ""; sClear.checked = false;
      toast("Screening settings saved."); renderAdmin(); }
    catch (e) { if (e.status !== 401 && !e.cancelled) showNote(sNote, false, e.message); }
  });
  sTest.addEventListener("click", async () => {
    sNote.hidden = true;
    try {
      const j = await sensitive("/api/admin/screening/check", sBody());
      showNote(sNote, j.ok, (j.ok ? "Screening check passed: " : "Screening check failed: ") + j.message);
    } catch (e) { if (e.status !== 401 && !e.cancelled) showNote(sNote, false, e.message); }
  });
  p.append(el("fieldset", {}, el("legend", { text: "Screening (TypeSafe)" }), sForm));
  return p;
}


onEnter("admin", renderAdmin);

export { adminInvitations, adminLlm, inputNumber };
