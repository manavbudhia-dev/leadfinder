"use strict";
/* LeadFinder front end: plain JS, no build step.
   Pages: find, leads, bulk, dash, auto, settings (hash routes, e.g. #/leads). */

// =====================================================================
// helpers
// =====================================================================
const $ = (id) => document.getElementById(id);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const cap = (s) => (s ? s.charAt(0).toUpperCase() + s.slice(1) : "");
const reduceMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
const debounce = (fn, ms) => { let t; const d = (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; d.cancel = () => clearTimeout(t); return d; };
const icon = (name, cls = "") => `<svg class="i ${cls}" viewBox="0 0 24 24"><use href="#i-${name}"/></svg>`;

const PROVIDERS = ["leadocean", "apollo", "prospeo", "hunter"];
const KEY_ENVS = ["LEADOCEAN_API_KEY", "REOON_API_KEY", "HUNTER_API_KEY", "PROSPEO_API_KEY", "APOLLO_API_KEY", "GOOGLE_PLACES_API_KEY", "IG_USER_ID", "IG_GRAPH_TOKEN"];
const PNAME = { leadocean: "LeadOcean", apollo: "Apollo", prospeo: "Prospeo", hunter: "Hunter", pattern: "Pattern guess", cache: "Saved", instagram: "Instagram", whatsapp: "WhatsApp", linkedin: "LinkedIn", "website-chat": "Website chat", gmaps: "Google Maps" };
const pname = (p) => PNAME[p] || cap(p || "");
const STATUS = { valid: "Verified", risky: "Unsure", not_found: "Not found", invalid: "Invalid", phone: "Phone only", social: "No email yet" };
const STAGE = { "": "New", interested: "Interested", contacted: "Contacted", replied: "Replied", closed: "Closed" };
const TEMP = { hot: "Hot", warm: "Warm", cold: "Cold" };
const AV = ["#7c6cf5", "#ec4899", "#3b82f6", "#16a34a", "#f59e0b", "#06b6d4", "#a855f7", "#ef4444"];
const avColor = (s) => AV[[...String(s)].reduce((a, c) => (a * 31 + c.charCodeAt(0)) >>> 0, 7) % AV.length];
const initials = (f, l) => ((f || "?")[0] + ((l || "")[0] || "")).toUpperCase();
const fullName = (r) => `${r.first_name || ""} ${r.last_name || ""}`.trim() || r.email || "Unknown";
const CH = { instagram: ["Instagram", "ig"], whatsapp: ["WhatsApp", "wa"], linkedin: ["LinkedIn", "li"], gmaps: ["Google Maps", "pin"] };
function company(r) {
  const d = r.domain || "", [kind, handle] = d.includes(":") ? [d.slice(0, d.indexOf(":")), d.slice(d.indexOf(":") + 1)] : ["", ""];
  if (d === "phone" || kind === "phone") return "Phone lead";
  if (kind === "instagram") return handle.startsWith("id:") ? "Instagram" : "Instagram · @" + handle;
  if (kind === "whatsapp") return "WhatsApp · +" + handle;
  if (kind === "linkedin") return "LinkedIn";
  if (kind === "gmaps") return "Google Maps";
  return d;
}
const chBadges = (r) => (r.channels || []).filter((c) => CH[c.channel] && c.url).map((c) => `<a class="ch-${c.channel}" href="${esc(c.url)}" target="_blank" rel="noopener" title="Open ${CH[c.channel][0]}" aria-label="Open ${CH[c.channel][0]}">${icon(CH[c.channel][1])}</a>`).join("");

function rel(ts) {
  if (!ts) return "";
  const d = new Date(ts.length <= 10 ? ts + "T00:00:00" : ts);
  if (isNaN(d)) return ts;
  const m = Math.round((Date.now() - d) / 60000);
  if (m < 1) return "just now";
  if (m < 60) return `${m} min ago`;
  if (m < 1440) return `${Math.floor(m / 60)} h ago`;
  if (m < 2880) return "yesterday";
  if (m < 10080) return `${Math.floor(m / 1440)} days ago`;
  return d.toLocaleDateString(undefined, { day: "numeric", month: "short", year: d.getFullYear() === new Date().getFullYear() ? undefined : "numeric" });
}

// ----- requests: every call can be cancelled, non-JSON errors read well -----
let lastBtn = null, lastBtnAt = 0;
document.addEventListener("pointerdown", (e) => { const b = e.target.closest("button.btn"); if (b) { lastBtn = b; lastBtnAt = performance.now(); } }, true);
document.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { const b = e.target.closest && e.target.closest("button.btn"); if (b) { lastBtn = b; lastBtnAt = performance.now(); } } }, true);
function markBusy() {
  const b = lastBtn && performance.now() - lastBtnAt < 400 ? lastBtn : null;
  lastBtn = null;
  if (!b) return () => {};
  b.classList.add("busy"); b.setAttribute("aria-busy", "true");
  return () => { b.classList.remove("busy"); b.removeAttribute("aria-busy"); };
}
async function api(path, opts = {}) {
  const done = opts.method && opts.method !== "GET" && !opts.quiet ? markBusy() : () => {};
  let res;
  try { res = await fetch(path, opts); }
  catch (e) { done(); if (e.name === "AbortError") throw e; throw new Error("Can’t reach the server. Check your internet and try again."); }
  done();
  if (res.status === 401) { location.href = "/login"; throw new Error("Please sign in."); }
  let body = null;
  try { body = await res.json(); } catch (e) { /* not JSON */ }
  if (!res.ok) throw new Error((body && body.error) || `Something went wrong (error ${res.status}). Try again.`);
  return body;
}
const postJson = (path, data, extra = {}) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data || {}), ...extra });

// ----- feedback -----
const TOAST_IDS = new Set(["settings-msg", "oc-msg", "rs-msg", "sch-msg", "wh-msg", "tok-msg"]);
function setMsg(el, text, kind) {
  if (!el) return;
  if (kind === "ok" && text && TOAST_IDS.has(el.id)) { el.textContent = ""; el.className = "msg"; toast(text); return; }
  el.textContent = text || "";
  el.className = "msg" + (kind ? " " + kind : "") + (el.classList.contains("pad") ? " pad" : "");
  if (text) { el.classList.remove("in-anim"); void el.offsetWidth; el.classList.add("in-anim"); }
}
function toast(text, kind = "ok", opt = {}) {
  const box = $("toasts"), t = document.createElement("div"), ms = opt.ms || 2800;
  t.className = "toast " + kind;
  t.innerHTML = `${icon(kind === "ok" ? "check" : "x")}<span></span>${opt.action ? `<button type="button">${esc(opt.action)}</button><i class="tb" style="animation-duration:${ms}ms"></i>` : ""}`;
  t.querySelector("span").textContent = text;
  box.appendChild(t);
  while (box.children.length > 3) box.firstElementChild.remove();
  let gone = false;
  const close = () => { if (gone) return; gone = true; t.classList.add("out"); setTimeout(() => t.remove(), 250); };
  const timer = setTimeout(() => { close(); if (opt.onTimeout) opt.onTimeout(); }, ms);
  if (opt.action) t.querySelector("button").addEventListener("click", () => { clearTimeout(timer); close(); opt.onAction(); });
  return close;
}
function shake(el) {
  if (!el) return;
  el.classList.remove("shake"); void el.offsetWidth; el.classList.add("shake");
  el.addEventListener("animationend", () => el.classList.remove("shake"), { once: true });
}
function countUp(el, to) {
  if (!el) return;
  to = +to || 0;
  const from = +el.dataset.n || 0; el.dataset.n = to;
  if (reduceMotion() || from === to) { el.textContent = to.toLocaleString(); return; }
  const t0 = performance.now(), d = 700;
  const step = (t) => { const k = Math.min(1, (t - t0) / d), e = 1 - Math.pow(1 - k, 3); el.textContent = Math.round(from + (to - from) * e).toLocaleString(); if (k < 1) requestAnimationFrame(step); };
  requestAnimationFrame(step);
}
function copyText(btn, text) {
  const ok = () => { btn.classList.add("copied"); setTimeout(() => btn.classList.remove("copied"), 1400); };
  if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(ok, () => fallbackCopy(text) && ok());
  else if (fallbackCopy(text)) ok();
}
function fallbackCopy(text) {
  const ta = document.createElement("textarea"); ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
  document.body.appendChild(ta); ta.select();
  let ok = false; try { ok = document.execCommand("copy"); } catch (e) { /* ignore */ }
  ta.remove(); return ok;
}
const copyBtn = (text) => `<button type="button" class="ib sm cp" data-copy="${esc(text)}" aria-label="Copy email" title="Copy">${icon("copy", "a")}${icon("check", "b")}<span class="tip">Copied</span></button>`;
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-copy]");
  if (b) { e.stopPropagation(); copyText(b, b.dataset.copy); }
});
function confirmBox(title, text, yes = "Delete") {
  return new Promise((resolve) => {
    const m = $("confirm"), prev = document.activeElement;
    $("cf-t").textContent = title; $("cf-p").textContent = text; $("cf-yes").textContent = yes;
    m.hidden = false; $("cf-no").focus();
    const end = (v) => { m.hidden = true; $("cf-yes").onclick = $("cf-no").onclick = m.onkeydown = m.onclick = null; if (prev) prev.focus(); resolve(v); };
    $("cf-yes").onclick = () => end(true); $("cf-no").onclick = () => end(false);
    m.onclick = (e) => { if (e.target === m) end(false); };
    m.onkeydown = (e) => { if (e.key === "Escape") { e.stopPropagation(); end(false); } };
  });
}
function moveKnob(seg) {
  if (!seg) return;
  const k = seg.querySelector(".seg-k"), on = seg.querySelector("button.on");
  if (!k) return;
  if (!on || !on.offsetWidth) { k.style.opacity = on ? "1" : "0"; return; }
  k.style.opacity = "1";
  k.style.width = on.offsetWidth + "px";
  k.style.transform = `translateX(${on.offsetLeft}px)`;
}
function segSelect(seg, btn) {
  $$("button", seg).forEach((b) => { b.classList.toggle("on", b === btn); if (b.hasAttribute("role")) b.setAttribute("aria-selected", String(b === btn)); });
  moveKnob(seg);
}

// =====================================================================
// theme
// =====================================================================
function applyTheme(t, save) {
  document.documentElement.dataset.theme = t;
  document.querySelector('meta[name="theme-color"]').content = t === "light" ? "#f5f6fa" : "#0b0d17";
  $("theme").setAttribute("aria-label", t === "light" ? "Switch to dark theme" : "Switch to light theme");
  const seg = $("theme-seg"), b = seg.querySelector(`[data-th="${t}"]`);
  segSelect(seg, b);
  if (save) try { localStorage.setItem("lf_theme", t); } catch (e) { /* storage blocked */ }
  if (dashCache) drawDashboard();
}
function switchTheme(t) {
  const go = () => applyTheme(t, true);
  if (document.startViewTransition && !reduceMotion()) document.startViewTransition(go); else go();
}
$("theme").addEventListener("click", () => switchTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light"));
$$("#theme-seg button").forEach((b) => b.addEventListener("click", () => switchTheme(b.dataset.th)));
matchMedia("(prefers-color-scheme: light)").addEventListener("change", (e) => {
  let saved = null; try { saved = localStorage.getItem("lf_theme"); } catch (er) { /* ignore */ }
  if (!saved) applyTheme(e.matches ? "light" : "dark");
});

// =====================================================================
// router (hash pages) + nav pill
// =====================================================================
const PAGES = ["find", "leads", "today", "maps", "insta", "bulk", "dash", "auto", "settings", "save"];
let page = null;
function moveNav() {
  const nav = $("nav"), on = nav.querySelector("a.on"), k = nav.querySelector(".nav-k");
  if (!on) { k.style.opacity = "0"; return; }
  k.style.opacity = "1";
  k.style.width = on.offsetWidth + "px"; k.style.height = on.offsetHeight + "px";
  k.style.transform = `translate(${on.offsetLeft}px, ${on.offsetTop}px)`;
}
function route() {
  const name = (location.hash.match(/^#\/(\w+)/) || [])[1];
  const next = PAGES.includes(name) ? name : "find";
  const changed = next !== page;
  page = next;
  $$(".page").forEach((p) => p.classList.toggle("on", p.dataset.page === next));
  $$("#nav a").forEach((a) => { const on = a.dataset.page === next; a.classList.toggle("on", on); if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current"); });
  moveNav();
  if (changed) window.scrollTo({ top: 0, behavior: "instant" in window ? "instant" : "auto" });
  document.title = { find: "Find email", leads: "My leads", today: "Outreach today", maps: "Google Maps", insta: "Instagram", bulk: "Bulk upload", dash: "Dashboard", auto: "Automation", settings: "Settings", save: "Save LinkedIn lead" }[next] + " · LeadFinder";
  if (next !== "leads") clearSelection();
  requestAnimationFrame(() => $$(`.page.on .seg`).forEach(moveKnob));
  ({ save: loadSave, find: loadRecent, leads: () => loadLeads(), today: loadToday, maps: loadMaps, insta: loadInsta, bulk: loadJobsList, dash: loadDashboard, auto: loadAutomation, settings: () => loadSettings().catch((e) => setMsg($("settings-msg"), e.message, "err")) })[next]();
}
const go = (name) => { if (location.hash === "#/" + name) route(); else location.hash = "#/" + name; };
window.addEventListener("hashchange", route);
window.addEventListener("resize", debounce(() => { moveNav(); $$(".seg").forEach(moveKnob); }, 80));
window.addEventListener("scroll", () => document.querySelector(".top").classList.toggle("scrolled", scrollY > 4), { passive: true });

// =====================================================================
// credits (sidebar) + alerts
// =====================================================================
function paintQuota(quota) {
  let days = null;
  quota.forEach((q) => {
    const left = Math.max(0, q.monthly_limit - q.used), pct = q.monthly_limit ? Math.min(100, (q.used / q.monthly_limit) * 100) : 0;
    $$(`[data-su="${q.provider}"]`).forEach((e) => { e.textContent = q.configured ? `${left.toLocaleString()} left` : "not set"; });
    $$(`[data-sb="${q.provider}"]`).forEach((e) => { e.style.width = pct + "%"; e.className = q.exhausted ? "out" : q.low ? "low" : ""; });
    $$(`.cr[data-p="${q.provider}"]`).forEach((e) => e.classList.toggle("off", !q.configured));
    if (q.configured && q.resets_on) { const d = Math.max(0, Math.ceil((new Date(q.resets_on) - new Date()) / 864e5)); days = days == null ? d : Math.min(days, d); }
  });
  $$("[data-reset]").forEach((e) => { e.textContent = days == null ? "–" : days; });
}
async function loadAlerts() {
  try {
    const quota = await api("/api/quota");
    paintQuota(quota);
    $("quota-alerts").innerHTML = quota.filter((q) => q.configured && (q.exhausted || q.low)).map((q) => {
      const t = q.paused_until
        ? `${pname(q.provider)} is paused until ${new Date(q.paused_until).toLocaleString()}. Using your next source meanwhile.`
        : q.exhausted ? `${pname(q.provider)} credits are used up. They reset on ${q.resets_on}. Using your next source meanwhile.`
        : `${pname(q.provider)} credits are running low: ${q.remaining} left.`;
      return `<div class="alert ${q.exhausted ? "err" : "warn"}"><span>${esc(t)}</span><a class="lnk" href="#/dash">Details</a></div>`;
    }).join("");
  } catch (e) { /* alerts are best-effort */ }
  refreshNotifs();
}

// =====================================================================
// Google Maps: search local businesses (Places API) and save them as leads
// =====================================================================
const M = { rows: [], token: "", query: "", sel: new Set(), busy: false };
async function loadMaps() {
  try {
    const u = await api("/api/places/usage");
    $("maps-usage").textContent = u.key_set ? `${u.used} of ${u.limit} searches used this month. Each search brings up to 20 businesses.`
      : "Add a Google Places API key in Settings to start.";
  } catch (e) { /* hint only */ }
  if (!M.query) setTimeout(() => $("maps-q").focus(), 50);
}
function mapsVisible() {
  const minRev = +$("maps-minrev").value, needPhone = $("maps-phone").checked, hideSaved = $("maps-hide").checked;
  return M.rows.filter((p) => (p.reviews || 0) >= minRev && (!needPhone || p.phone) && (!hideSaved || !p.saved));
}
function mapsRow(p, i) {
  const sel = M.sel.has(p.id), tel = (p.phone || "").replace(/[^\d+]/g, "");
  const bits = [esc(p.category), p.rating ? `<span class="rt">★ ${esc(p.rating)}</span> (${esc(p.reviews)})` : "No reviews", p.open ? "" : "Closed"].filter(Boolean);
  return `<div class="item mp${p.saved ? " dim" : ""}" data-id="${esc(p.id)}" style="animation-delay:${Math.min(i, 12) * 25}ms">
   <label class="ck"><input type="checkbox" class="mck"${sel ? " checked" : ""}${p.saved ? " disabled" : ""} aria-label="Select ${esc(p.name)}"><i></i></label>
   <div class="grow"><b>${esc(p.name)}${p.saved ? '<span class="sv">Saved</span>' : ""}</b>
    <small>${bits.join(" · ")}</small><small>${esc(p.address)}</small>
    <div class="lk">${tel ? `<a href="tel:${esc(tel)}">${icon("phone")}${esc(p.phone_local || p.phone)}</a>` : ""}${p.whatsapp ? `<a href="https://wa.me/${esc(p.whatsapp)}" target="_blank" rel="noopener">${icon("wa")}WhatsApp</a>` : ""}${p.website ? `<a href="${esc(p.website)}" target="_blank" rel="noopener">${icon("globe")}Website</a>` : ""}${p.maps_url ? `<a href="${esc(p.maps_url)}" target="_blank" rel="noopener">${icon("pin")}Maps</a>` : ""}</div>
   </div></div>`;
}
function renderMaps() {
  const rows = mapsVisible();
  $("maps-card").hidden = !M.rows.length;
  $("maps-list").innerHTML = rows.length ? rows.map(mapsRow).join("")
    : `<div class="empty">${M.rows.length ? "Nothing matches these filters." : ""}</div>`;
  $("maps-more").innerHTML = M.token ? '<button type="button" class="btn" id="maps-next">Load 20 more</button>' : "";
  const nx = $("maps-next"); if (nx) nx.addEventListener("click", () => mapsSearch(true));
  paintMapsSel();
}
function paintMapsSel() {
  const pickable = mapsVisible().filter((p) => !p.saved), n = M.sel.size;
  $("maps-save").disabled = !n;
  $("maps-save").querySelector("span").textContent = `Save ${n} to My leads`;
  $("maps-all").checked = pickable.length > 0 && pickable.every((p) => M.sel.has(p.id));
}
async function mapsSearch(more) {
  if (M.busy) return;
  const q = $("maps-q").value.trim();
  if (!more) { if (q.length < 3) { setMsg($("maps-msg"), "Type what and where, e.g. dental clinic in Jalandhar.", "err"); return; } M.query = q; M.token = ""; }
  M.busy = true; setMsg($("maps-msg"), "");
  if (!more) $("maps-btn").classList.add("busy");
  try {
    const r = await postJson("/api/places/search", { query: M.query, page_token: more ? M.token : "" }, { quiet: true });
    if (!more) { M.rows = []; M.sel.clear(); }
    const seen = new Set(M.rows.map((p) => p.id));
    M.rows.push(...r.places.filter((p) => !seen.has(p.id)));
    M.token = r.next_page_token || "";
    $("maps-usage").textContent = `${r.used} of ${r.limit} searches used this month. Each search brings up to 20 businesses.`;
    if (!M.rows.length) setMsg($("maps-msg"), "Google found nothing for that. Try other words.", "err");
    renderMaps();
  } catch (e) { setMsg($("maps-msg"), e.message, "err"); }
  finally { M.busy = false; $("maps-btn").classList.remove("busy"); }
}
$("maps-form").addEventListener("submit", (e) => { e.preventDefault(); mapsSearch(false); });
["maps-phone", "maps-hide", "maps-minrev"].forEach((id) => $(id).addEventListener("change", () => {
  const vis = new Set(mapsVisible().map((p) => p.id)); M.sel.forEach((id2) => { if (!vis.has(id2)) M.sel.delete(id2); }); renderMaps();
}));
$("maps-list").addEventListener("change", (e) => {
  const cb = e.target.closest(".mck"); if (!cb) return;
  const id = cb.closest(".mp").dataset.id;
  if (cb.checked) M.sel.add(id); else M.sel.delete(id);
  paintMapsSel();
});
$("maps-all").addEventListener("change", () => {
  const pick = mapsVisible().filter((p) => !p.saved);
  if ($("maps-all").checked) pick.forEach((p) => M.sel.add(p.id)); else M.sel.clear();
  renderMaps();
});
$("maps-save").addEventListener("click", async () => {
  const picked = M.rows.filter((p) => M.sel.has(p.id));
  if (!picked.length) return;
  try {
    const r = await postJson("/api/places/save", { places: picked, tag: $("maps-tag").value.trim() });
    picked.forEach((p) => { p.saved = true; }); M.sel.clear(); renderMaps(); refreshCount();
    toast(`${r.created} saved to My leads${r.skipped ? `, ${r.skipped} were already there` : ""}`);
  } catch (e) { setMsg($("maps-msg"), e.message, "err"); }
});

// =====================================================================
// Outreach today: follow -> DM next day -> follow-up after 3 days -> stop
// =====================================================================
const OT = { data: null, busy: false };
const otKey = (x) => ({ first_name: x.first_name, last_name: x.last_name, domain: x.domain });
const otFill = (tpl, x) => tpl.replaceAll("[naam]", (x.name || x.handle).split(" ")[0]);
const ago = (ts) => { if (!ts) return ""; const d = Math.floor((Date.now() - new Date(ts)) / 864e5); return d <= 0 ? "aaj" : d === 1 ? "kal" : `${d} din pehle`; };
async function loadToday() {
  if (OT.busy) return;
  OT.busy = true; setMsg($("ot-msg"), "");
  try {
    const tag = $("ot-tag").value.trim();
    OT.data = await api("/api/outreach/today" + (tag ? "?tag=" + encodeURIComponent(tag) : ""));
    if (document.activeElement !== $("ot-t1") && document.activeElement !== $("ot-t2")) {
      $("ot-t1").value = OT.data.templates.dm1; $("ot-t2").value = OT.data.templates.followup;
    }
    renderToday();
  } catch (e) { setMsg($("ot-msg"), e.message, "err"); }
  finally { OT.busy = false; }
}
function otRow(x, kind) {
  const meta = [`@${esc(x.handle)}`, x.followers != null ? `${fmtN(x.followers)} followers` : "",
    kind === "dm" ? `follow kiya ${ago(x.followed_at)}` : kind === "followup" ? `DM ${ago(x.dm_at)}` : kind === "stop" ? `follow-up ${ago(x.followup_at)}` : kind === "replied" ? `reply ${ago(x.replied_at)}` : ""].filter(Boolean).join(" · ");
  const b = (step, label, cls = "") => `<button type="button" class="btn sm ${cls}" data-step="${step}">${label}</button>`;
  const open = `<a class="btn sm" href="${esc(x.url)}" target="_blank" rel="noopener">${icon("ig")}Profile</a>`;
  const dmLink = `<a class="btn sm" href="${esc(x.dm_url)}" target="_blank" rel="noopener">${icon("send")}Open DM</a>`;
  const acts = {
    warmup: open + b("followed", "Follow + like + comment ho gaya ✓", "p"),
    dm: `<button type="button" class="btn sm" data-copy="dm1">${icon("copy")}Copy DM</button>` + dmLink + b("dm", "DM bheja ✓", "p") + b("replied", "Reply aaya"),
    followup: `<button type="button" class="btn sm" data-copy="followup">${icon("copy")}Copy follow-up</button>` + dmLink + b("followup", "Follow-up bheja ✓", "p") + b("replied", "Reply aaya"),
    replied: dmLink + b("interested", "Demo ke liye haan ✓", "p") + b("stop", "Mana kar diya"),
    stop: dmLink + b("replied", "Reply aaya") + b("stop", "Band karo", "p"),
  }[kind];
  return `<div class="ot-row" data-k="${esc(JSON.stringify(otKey(x)))}" data-kind="${kind}"><span class="av">${esc((x.name || x.handle)[0].toUpperCase())}</span>
   <div class="grow"><b>${esc(x.name || x.handle)}</b><small>${meta}</small></div><div class="ot-acts">${acts}</div></div>`;
}
function otSection(id, kind, title, hint, items, empty) {
  $(id).innerHTML = `<div class="ot-h"><span class="n">${items.length}</span><h3>${title}</h3><p>${hint}</p></div>` +
    (items.length ? items.map((x) => otRow(x, kind)).join("") : `<div class="ot-empty">${empty}</div>`);
}
function renderToday() {
  const d = OT.data, s = d.stats;
  $("ot-stats").innerHTML = [
    ["Aaj follow kiye", `${s.followed_today}<span class="mu sm"> / ${d.cap}</span>`, s.waiting_tomorrow ? `${s.waiting_tomorrow} ko kal DM` : "&nbsp;"],
    ["Aaj DM bheje", s.dm_today, `${s.followup_today} follow-up`],
    ["Replies (7 din)", s.replied_7d, s.dm_7d ? `${Math.round((s.replied_7d / s.dm_7d) * 100)}% of ${s.dm_7d} DMs` : "&nbsp;"],
    ["List mein baaki", s.pool, "abhi follow nahi kiye"],
  ].map(([k, v, sub]) => `<div class="stat"><small>${k}</small><b>${v}</b><span class="mu">${sub}</span></div>`).join("");
  otSection("ot-dm", "dm", "1. DM bhejo", "Kal follow kiye the. Copy DM dabao, [post] bharo, bhejo.", d.dm, "Aaj DM ke liye koi nahi. Jinhe aaj follow karoge, unhe kal DM karna hai.");
  otSection("ot-followup", "followup", "2. Follow-up bhejo", `DM ko ${d.followup_after_days}+ din ho gaye, reply nahi aaya`, d.followup, "Abhi koi follow-up baaki nahi.");
  otSection("ot-warmup", "warmup", "3. Follow + like + comment", "Aaj sirf pehchaan banao, DM nahi", d.warmup,
    s.followed_today >= d.cap ? `Aaj ka ${d.cap} ka target poora 🎉` : "List khaali hai. Instagram page se aur home bakers save karo.");
  otSection("ot-replied", "replied", "Reply aaya: demo bhejo", "Demo video bhejo, 7 din free offer karo", d.replied, "Abhi koi reply nahi. Lage raho 💪");
  otSection("ot-stop", "stop", "Band karo", `Follow-up ko ${d.stop_after_days}+ din, koi reply nahi`, d.stop, "");
  if (!d.stop.length) $("ot-stop").innerHTML = "";
}
["ot-dm", "ot-warmup", "ot-followup", "ot-replied", "ot-stop"].forEach((id) => $(id).addEventListener("click", async (e) => {
  const row = e.target.closest(".ot-row"); if (!row) return;
  const lead = JSON.parse(row.dataset.k);
  const all = [...OT.data.warmup, ...OT.data.dm, ...OT.data.followup, ...OT.data.replied, ...OT.data.stop];
  const x = all.find((y) => y.first_name === lead.first_name && y.last_name === lead.last_name && y.domain === lead.domain);
  const cp = e.target.closest("[data-copy]");
  if (cp) { copyText(cp, otFill(OT.data.templates[cp.dataset.copy], x)); toast("Copied. [post] wali jagah khud bharo"); return; }
  const btn = e.target.closest("[data-step]"); if (!btn) return;
  btn.disabled = true;
  try {
    await postJson("/api/outreach/mark", { lead, step: btn.dataset.step }, { quiet: true });
    row.classList.add("done");
    const step = btn.dataset.step;
    toast({ followed: "Ho gaya. Kal DM list mein aayega", dm: "DM marked. 3 din baad follow-up yaad dilayenge", followup: "Follow-up marked",
      replied: "Badhiya! Ab demo bhejo", interested: "Lead Interested mein chali gayi", stop: "Is lead ko band kar diya" }[step], "ok", {
      action: "Undo", onAction: async () => { await postJson("/api/outreach/mark", { lead, step, undo: true }, { quiet: true }); loadToday(); } });
    setTimeout(loadToday, 500);
  } catch (err) { btn.disabled = false; setMsg($("ot-msg"), err.message, "err"); }
}));
$("ot-reload").addEventListener("click", loadToday);
$("ot-tag").addEventListener("change", loadToday);
$("ot-tsave").addEventListener("click", async () => {
  try {
    const r = await postJson("/api/outreach/templates", { dm1: $("ot-t1").value, followup: $("ot-t2").value });
    OT.data && (OT.data.templates = r.templates); toast("Messages saved");
  } catch (e) { setMsg($("ot-msg"), e.message, "err"); }
});

// =====================================================================
// Instagram: look up accounts (Business Discovery) and save them as leads
// =====================================================================
const IG = { rows: [], sel: new Set(), busy: false };
const fmtN = (n) => (n == null ? "–" : n >= 10000 ? (n / 1000).toFixed(n >= 100000 ? 0 : 1) + "k" : n.toLocaleString("en-IN"));
async function loadInsta() {
  try {
    const s = await api("/api/ig/status");
    $("ig-hint").textContent = s.configured ? "Followers, posts and last post come from Instagram for Business and Creator accounts."
      : "Instagram API isn't connected yet: accounts will be saved without followers and posts. Add it in Settings.";
  } catch (e) { /* hint only */ }
  if (!IG.rows.length) setTimeout(() => $("ig-text").focus(), 50);
}
function igVisible() {
  const minF = +$("ig-minf").value, hide = $("ig-hide").checked;
  return IG.rows.filter((p) => (!hide || !p.saved) && (!minF || (p.followers || 0) >= minF));
}
function igRow(p, i) {
  const sel = IG.sel.has(p.handle);
  const pic = p.picture ? `<img class="av" src="${esc(p.picture)}" alt="" referrerpolicy="no-referrer" loading="lazy">`
    : `<span class="av">${esc((p.name || p.handle)[0].toUpperCase())}</span>`;
  const last = p.last_post_days == null ? "" : p.last_post_days === 0 ? "posted today" : `last post ${p.last_post_days}d ago`;
  const stats = p.found ? [`<b class="fw">${fmtN(p.followers)}</b> followers`, `${fmtN(p.posts)} posts`, last,
    p.avg_likes != null ? `~${fmtN(p.avg_likes)} likes` : ""].filter(Boolean).join(" · ") : `<span class="warn">${esc(p.note || "")}</span>`;
  return `<div class="item mp ig${p.saved ? " dim" : ""}" data-h="${esc(p.handle)}" style="animation-delay:${Math.min(i, 12) * 25}ms">
   <label class="ck"><input type="checkbox" class="ick"${sel ? " checked" : ""}${p.saved ? " disabled" : ""} aria-label="Select ${esc(p.handle)}"><i></i></label>
   ${pic}
   <div class="grow"><b>${esc(p.name || p.handle)}${p.saved ? '<span class="sv">Saved</span>' : ""}</b>
    <small>@${esc(p.handle)} · ${stats}</small>${p.bio ? `<small class="bio">${esc(p.bio)}</small>` : ""}
    <div class="lk"><a href="${esc(p.url)}" target="_blank" rel="noopener">${icon("ig")}Open</a>${p.website ? `<a href="${esc(p.website)}" target="_blank" rel="noopener">${icon("globe")}Website</a>` : ""}</div>
   </div></div>`;
}
function renderInsta() {
  const rows = igVisible();
  $("ig-card").hidden = !IG.rows.length;
  $("ig-list").innerHTML = rows.length ? rows.map(igRow).join("") : `<div class="empty">${IG.rows.length ? "Nothing matches these filters." : ""}</div>`;
  paintIgSel();
}
function paintIgSel() {
  const pick = igVisible().filter((p) => !p.saved), n = IG.sel.size;
  $("ig-save").disabled = !n;
  $("ig-save").querySelector("span").textContent = `Save ${n} to My leads`;
  $("ig-all").checked = pick.length > 0 && pick.every((p) => IG.sel.has(p.handle));
}
async function igLookup() {
  if (IG.busy) return;
  const text = $("ig-text").value.trim();
  if (!text) { setMsg($("ig-msg"), "Paste a handle or a profile link first.", "err"); return; }
  IG.busy = true; setMsg($("ig-msg"), ""); $("ig-btn").classList.add("busy");
  try {
    const r = await postJson("/api/ig/lookup", { text }, { quiet: true });
    IG.rows = [...r.profiles, ...IG.rows.filter((p) => !r.profiles.some((q) => q.handle === p.handle))];
    r.profiles.forEach((p) => { if (!p.saved) IG.sel.add(p.handle); });
    $("ig-text").value = "";
    if (r.invalid.length) setMsg($("ig-msg"), `Skipped (not a handle): ${r.invalid.slice(0, 5).join(", ")}`, "err");
    renderInsta();
  } catch (e) { setMsg($("ig-msg"), e.message, "err"); }
  finally { IG.busy = false; $("ig-btn").classList.remove("busy"); }
}
$("ig-form").addEventListener("submit", (e) => { e.preventDefault(); igLookup(); });
$("ig-text").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); igLookup(); } });
$("ig-paste").addEventListener("click", async () => {
  try {
    const t = (await navigator.clipboard.readText()).trim();
    if (!t) { setMsg($("ig-msg"), "Clipboard is empty. Copy a profile link in Instagram first.", "err"); return; }
    $("ig-text").value = ($("ig-text").value.trim() + "\n" + t).trim();
    igLookup();
  } catch (e) { setMsg($("ig-msg"), "This browser didn't allow reading the clipboard. Long-press the box and paste instead.", "err"); $("ig-text").focus(); }
});
["ig-hide", "ig-minf"].forEach((id) => $(id).addEventListener("change", () => {
  const vis = new Set(igVisible().map((p) => p.handle)); IG.sel.forEach((h) => { if (!vis.has(h)) IG.sel.delete(h); }); renderInsta();
}));
$("ig-list").addEventListener("change", (e) => {
  const cb = e.target.closest(".ick"); if (!cb) return;
  const h = cb.closest(".ig").dataset.h;
  if (cb.checked) IG.sel.add(h); else IG.sel.delete(h);
  paintIgSel();
});
$("ig-all").addEventListener("change", () => {
  const pick = igVisible().filter((p) => !p.saved);
  if ($("ig-all").checked) pick.forEach((p) => IG.sel.add(p.handle)); else IG.sel.clear();
  renderInsta();
});
$("ig-save").addEventListener("click", async () => {
  const picked = IG.rows.filter((p) => IG.sel.has(p.handle));
  if (!picked.length) return;
  try {
    const r = await postJson("/api/ig/save", { profiles: picked, tag: $("ig-tag").value.trim() });
    picked.forEach((p) => { p.saved = true; }); IG.sel.clear(); renderInsta(); refreshCount();
    toast(`${r.created} saved to My leads${r.skipped ? `, ${r.skipped} were already there` : ""}`);
  } catch (e) { setMsg($("ig-msg"), e.message, "err"); }
});

// =====================================================================
// settings
// =====================================================================
let settings = null;
async function loadSettings() {
  const s = await api("/api/settings");
  settings = s;
  KEY_ENVS.forEach((env) => { const i = $("key-" + env); i.value = ""; i.placeholder = s.keys[env] ? "•••••• saved — type to replace" : "Paste API key"; });
  let active = 0;
  PROVIDERS.concat(["reoon"]).forEach((p) => {
    const on = !!s.keys[p.toUpperCase() + "_API_KEY"], el = $("cs-" + p);
    if (on && p !== "reoon") active++;
    if (el) { el.className = "kst" + (on ? " on" : ""); el.textContent = on ? "Connected" : "Not set"; }
  });
  const pl = !!s.keys.GOOGLE_PLACES_API_KEY;
  $("cs-places").className = "kst" + (pl ? " on" : ""); $("cs-places").textContent = pl ? "Connected" : "Not set";
  $("lim-places").value = s.places_limit;
  [["cs-igid", "IG_USER_ID"], ["cs-igtok", "IG_GRAPH_TOKEN"]].forEach(([id, k]) => {
    const on = !!s.keys[k]; $(id).className = "kst" + (on ? " on" : ""); $(id).textContent = on ? "Connected" : "Not set";
  });
  $("src-active").textContent = `${active} source${active === 1 ? "" : "s"} on`;
  PROVIDERS.forEach((p) => { if ($("lim-" + p)) $("lim-" + p).value = s.limits[p]; });
  $("flag-pattern").checked = s.flags.pattern_guess;
  $("flag-pattern-first").checked = s.flags.pattern_first;
  $("flag-lo-reverify").checked = s.flags.leadocean_reverify;
  $("flag-push").checked = s.flags.push_valid;
  $("provider-order").value = (s.provider_order || []).join(",");
  $("rs-key").value = ""; $("rs-key").placeholder = s.notify.key_set ? "•••••• saved — type to replace" : "re_…";
  $("rs-from").value = s.notify.from || ""; $("rs-to").value = s.notify.to || "";
  $$(".rs-ev").forEach((cb) => { cb.checked = s.notify.events.includes(cb.value); });
  $("webhook-url").value = ""; $("webhook-url").placeholder = s.webhook_set ? "•••••• saved" : "https://hooks.zapier.com/…";
  const L = s.login || {}, ways = [L.google && "Google", L.email && "email code", L.password && "password"].filter(Boolean);
  $("login-status").textContent = ways.length
    ? `Sign-in with ${ways.join(", ")}. Allowed: ${(L.allowed || []).join(", ") || "nobody yet (set ALLOWED_EMAILS on the server)"}.`
    : "Sign-in is off. Set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and ALLOWED_EMAILS on the server.";
  return s;
}
$("save-settings").addEventListener("click", async () => {
  const keys = {};
  KEY_ENVS.forEach((env) => { const v = $("key-" + env).value.trim(); if (v) keys[env] = v; });
  const limits = {};
  PROVIDERS.forEach((p) => { limits[p] = $("lim-" + p).value; });
  const payload = {
    keys, limits, places_limit: $("lim-places").value,
    provider_order: $("provider-order").value.trim() || PROVIDERS.join(","),
    flags: { pattern_guess: $("flag-pattern").checked, push_valid: $("flag-push").checked, pattern_first: $("flag-pattern-first").checked, leadocean_reverify: $("flag-lo-reverify").checked },
    notify: { from: $("rs-from").value.trim(), to: $("rs-to").value.trim(), events: $$(".rs-ev").filter((c) => c.checked).map((c) => c.value) },
  };
  if ($("rs-key").value.trim()) payload.notify.api_key = $("rs-key").value.trim();
  if ($("webhook-url").value.trim()) payload.webhook_url = $("webhook-url").value.trim();
  try {
    await postJson("/api/settings", payload);
    setMsg($("settings-msg"), "Settings saved.", "ok");
    await loadSettings(); loadAlerts();
  } catch (e) { setMsg($("settings-msg"), e.message, "err"); }
});
$("wh-test").addEventListener("click", async () => {
  try {
    const v = $("webhook-url").value.trim();
    if (v) { await postJson("/api/settings", { webhook_url: v }, { quiet: true }); await loadSettings(); }
    const r = await postJson("/api/webhook/test");
    setMsg($("wh-msg"), `Test sent. Your webhook answered ${r.info}.`, "ok");
  } catch (e) { setMsg($("wh-msg"), e.message, "err"); }
});
$("hist-push").addEventListener("click", async () => {
  try {
    const r = await postJson("/api/push", {});
    setMsg($("wh-msg"), `Sent ${r.pushed} of ${r.total} verified leads` + (r.failed ? ` (${r.failed} failed)` : "") + ".", r.failed ? "warn" : "ok");
  } catch (e) { setMsg($("wh-msg"), e.message, "err"); }
});
$("rs-test").addEventListener("click", async () => {
  try { const r = await postJson("/api/notify/test", {}); setMsg($("rs-msg"), `Test alert sent (${r.info}). Save first if you just changed something.`, "ok"); }
  catch (e) { setMsg($("rs-msg"), e.message, "err"); }
});

// =====================================================================
// find one email
// =====================================================================
let findMode = "name";
$$(".find .seg button").forEach((b) => b.addEventListener("click", () => {
  findMode = b.dataset.mode;
  segSelect(b.parentElement, b);
  $("find-form").dataset.mode = findMode;
  setMsg($("single-msg"), ""); $("live-hint").hidden = true;
  (findMode === "name" ? $("first") : $("linkedin")).focus();
}));
// Enter in a name box moves to the next box instead of searching half-filled.
[["first", "last"], ["last", "domain"]].forEach(([a, b]) => $(a).addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !$(b).value.trim()) { e.preventDefault(); $(b).focus(); }
}));
$("domain").addEventListener("blur", () => { $("domain").value = $("domain").value.trim().toLowerCase().replace(/^https?:\/\//, "").replace(/^www\./, "").replace(/\/.*$/, ""); });

// Live check while typing: is this person already saved? (free, no credits)
let lookupCtl = null;
const liveLookup = debounce(async () => {
  const f = $("first").value.trim(), l = $("last").value.trim(), d = $("domain").value.trim();
  const hint = $("live-hint");
  if (lookupCtl) lookupCtl.abort();
  if (!f || !d.includes(".")) { hint.hidden = true; return; }
  lookupCtl = new AbortController();
  try {
    const r = await api(`/api/leads/lookup?${new URLSearchParams({ first: f, last: l, domain: d })}`, { signal: lookupCtl.signal });
    if (!r.found || !r.lead.email) { hint.hidden = true; return; }
    hint.innerHTML = `${icon("check")}<span>Already saved: <b>${esc(r.lead.email)}</b> · ${esc(STATUS[r.lead.status] || r.lead.status)}. No credits needed.</span><span class="sp">${copyBtn(r.lead.email)}</span>`;
    hint.hidden = false;
  } catch (e) { if (e.name !== "AbortError") hint.hidden = true; }
}, 450);
["first", "last", "domain"].forEach((id) => $(id).addEventListener("input", () => { $(id).closest(".fld").classList.remove("bad"); liveLookup(); }));
$("linkedin").addEventListener("input", () => $("linkedin").closest(".fld").classList.remove("bad"));

const RES_TEXT = {
  valid: ["Verified email", "Safe to send to."],
  risky: ["Email found, not 100% sure", "The company accepts all emails, so the inbox could not be confirmed. Send with care."],
  not_found: ["No email found", "None of your sources had this person. Check the spelling or the company website."],
};
const SEAL = {
  valid: '<path d="m12.5 20.5 5 5 10-11"/>',
  risky: '<path d="M20 12v10M20 27.5v.5"/>',
  not_found: '<path d="m15 15 10 10M25 15 15 25"/>',
};
let lastFound = null;
function renderResult(r, who) {
  const card = $("single-result"), st = r.email ? (r.status === "valid" ? "valid" : "risky") : "not_found", [title, sub] = RES_TEXT[st];
  card.className = "res " + st;
  card.innerHTML = `<svg class="seal" viewBox="0 0 40 40" aria-hidden="true"><circle cx="20" cy="20" r="17"/>${SEAL[st]}</svg>
   <div class="rb"><div class="rt">${esc(title)}${r.source ? `<span class="pill">${esc(pname(r.source))}</span>` : ""}</div>
   ${r.email ? `<div class="em">${esc(r.email)}</div>` : ""}
   <div class="rs">${esc(who ? who + " · " : "")}${esc(sub)}</div></div>
   <div class="ra">${r.email ? `<button type="button" class="btn p cp" data-copy="${esc(r.email)}">${icon("copy", "a")}${icon("check", "b")}<span>Copy</span><span class="tip">Copied</span></button>` : ""}
   ${r.email ? `<button type="button" class="btn" id="res-open">Open lead</button>` : ""}<button type="button" class="btn" id="res-new">${icon("plus")}New search</button></div>`;
  card.hidden = false;
  const o = $("res-open"); if (o) o.addEventListener("click", () => openDrawerFor(lastFound));
  $("res-new").addEventListener("click", resetFind);
}
function resetFind() {
  ["first", "last", "domain", "linkedin"].forEach((id) => { $(id).value = ""; });
  $("single-result").hidden = true; $("single-log-wrap").hidden = true; $("live-hint").hidden = true; setMsg($("single-msg"), "");
  (findMode === "name" ? $("first") : $("linkedin")).focus();
}
$("find-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  liveLookup.cancel(); $("live-hint").hidden = true;
  const ids = findMode === "li" ? ["linkedin"] : ["first", "last", "domain"];
  const empty = ids.filter((id) => !$(id).value.trim());
  if (empty.length) {
    empty.forEach((id) => { const f = $(id).closest(".fld"); f.classList.add("bad"); shake(f); });
    $(empty[0]).focus();
    setMsg($("single-msg"), findMode === "li" ? "Paste a LinkedIn profile link." : "Fill in all three boxes.", "err");
    return;
  }
  const payload = findMode === "li" ? { linkedin_url: $("linkedin").value.trim() } : { first_name: $("first").value.trim(), last_name: $("last").value.trim(), domain: $("domain").value.trim() };
  const btn = $("find-btn"), label = btn.querySelector("span");
  btn.disabled = true; label.textContent = "Searching…";
  setMsg($("single-msg"), "");
  const card = $("single-result");
  card.className = "res loading"; card.hidden = false;
  card.innerHTML = '<span class="sk c"></span><div class="rb"><span class="sk w1"></span><span class="sk w2"></span><span class="sk w3"></span></div>';
  $("single-log-wrap").hidden = true;
  try {
    const r = await postJson("/api/find", payload, { quiet: true });
    const who = r.first_name ? `${r.first_name} ${r.last_name || ""}`.trim() : findMode === "name" ? `${payload.first_name} ${payload.last_name}` : "";
    lastFound = { first_name: r.first_name || payload.first_name, last_name: r.last_name != null ? r.last_name : payload.last_name, domain: r.domain || (payload.domain || "").toLowerCase().replace(/^https?:\/\//, "").replace(/^www\./, "").replace(/\/+$/, ""), email: r.email, status: r.status, source: r.source };
    renderResult(r, who);
    $("single-log").textContent = r.log || "-"; $("single-log-wrap").hidden = false;
    loadAlerts(); refreshCount();
    loadRecent(true);
  } catch (err) {
    card.hidden = true;
    setMsg($("single-msg"), err.message, "err");
  } finally { btn.disabled = false; label.textContent = "Find email"; }
});

// ----- recently found (find page) -----
async function loadRecent(flash) {
  const box = $("recent-list");
  if (!box.children.length) box.innerHTML = skeletonRows(3);
  try {
    const rows = (await api("/api/history?limit=6")).filter((r) => !pendingDelete.has(keyOf(r)));
    rows.forEach((r) => leadIndex.set(keyOf(r), r));
    if (!rows.length) { box.innerHTML = emptyState("search", "No leads yet", "Find your first email above."); return; }
    box.innerHTML = rows.map((r, i) => `<div class="item click${flash && i === 0 ? " flash" : ""}" data-k="${esc(keyOf(r))}" style="animation-delay:${i * 30}ms" tabindex="0" role="button">
      <span class="av" style="background:${avColor(fullName(r))}">${esc(initials(r.first_name, r.last_name))}</span>
      <div class="grow"><b>${esc(fullName(r))}</b><small>${esc(r.email || company(r))}</small></div>
      <span class="st ${esc(r.status)}">${esc(STATUS[r.status] || r.status)}</span>
      ${r.email ? copyBtn(r.email) : ""}</div>`).join("");
  } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
}
$("recent-list").addEventListener("click", (e) => { const it = e.target.closest(".item"); if (it && !e.target.closest("button")) openDrawerFor(leadIndex.get(it.dataset.k)); });
$("recent-list").addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target.classList.contains("item")) openDrawerFor(leadIndex.get(e.target.dataset.k)); });

const skeletonRows = (n) => Array.from({ length: n }, () => '<div class="skr"><span class="sk c"></span><div><span class="sk w1"></span><span class="sk w3"></span></div></div>').join("");
const emptyState = (ic, title, text, action = "") => `<div class="empty">${icon(ic)}<b>${esc(title)}</b><span>${esc(text)}</span>${action}</div>`;

// =====================================================================
// my leads
// =====================================================================
const keyOf = (r) => JSON.stringify([r.first_name || "", r.last_name || "", r.domain || ""]);
const keyObj = (k) => { const [first_name, last_name, domain] = JSON.parse(k); return { first_name, last_name, domain }; };
const leadIndex = new Map();     // key -> row, for every lead shown anywhere
const pendingDelete = new Map(); // key -> row, deleted but still undoable
const L = { q: "", f: "", stage: "", channel: "", rows: [], shown: 0, sel: new Set(), ctl: null, seq: 0 };
const PAGE_SIZE = 50;

function leadsParams() {
  const p = new URLSearchParams();
  if (L.q) p.set("q", L.q);
  const [kind, val] = L.f.split(":");
  if (kind === "status") p.set("status", val);
  if (kind === "temp") p.set("temp", val);
  if (L.stage) p.set("pipeline", L.stage);
  if (L.channel) p.set("channel", L.channel);
  return p;
}
async function loadLeads(keepScroll) {
  const seq = ++L.seq, srch = $("leads-q").closest(".srch");
  if (L.ctl) L.ctl.abort();
  L.ctl = new AbortController();
  srch.classList.add("loading");
  if (!L.rows.length && !keepScroll) $("leads-list").innerHTML = skeletonRows(6);
  try {
    const rows = await api("/api/history?" + leadsParams(), { signal: L.ctl.signal });
    if (seq !== L.seq) return;
    L.rows = rows.filter((r) => !pendingDelete.has(keyOf(r)));
    L.rows.forEach((r) => leadIndex.set(keyOf(r), r));
    const keys = new Set(L.rows.map(keyOf));
    L.sel.forEach((k) => { if (!keys.has(k)) L.sel.delete(k); });
    renderLeads();
  } catch (e) {
    if (e.name !== "AbortError" && seq === L.seq) $("leads-list").innerHTML = `<div class="empty">${esc(e.message)}</div>`;
  } finally { if (seq === L.seq) srch.classList.remove("loading"); }
}
function leadRow(r, i = 0) {
  const k = keyOf(r), sel = L.sel.has(k), nm = fullName(r);
  return `<div class="lr${sel ? " sel" : ""}" data-k="${esc(k)}" tabindex="0" style="animation-delay:${Math.min(i, 12) * 25}ms">
   <label class="ck"><input type="checkbox" class="rck"${sel ? " checked" : ""} aria-label="Select ${esc(nm)}"><i></i></label>
   <div class="who"><span class="av" style="background:${avColor(nm)}">${esc(initials(r.first_name, r.last_name))}</span><div><b><span>${esc(nm)}</span>${(r.channels || []).length ? `<span class="chs">${chBadges(r)}</span>` : ""}</b><small>${esc(company(r))}${r.found_at ? " · " + esc(rel(r.found_at)) : ""}</small></div></div>
   <div class="eml">${r.email ? `<span>${esc(r.email)}</span>${copyBtn(r.email)}` : '<span class="none">No email</span>'}</div>
   <div class="meta">
    <span><span class="st ${esc(r.status)}">${esc(STATUS[r.status] || r.status || "–")}</span></span>
    <span><button type="button" class="sc ${r.temp}" data-act="score" title="Tap to change: Hot → Warm → Cold">${r.temp === "hot" ? icon("fire") : ""}${TEMP[r.temp]} <span class="mu">${r.score}</span></button></span>
    <label class="stg"><select class="rstage" aria-label="Stage">${Object.entries(STAGE).map(([v, t]) => `<option value="${v}"${(r.pipeline || "") === v ? " selected" : ""}>${t}</option>`).join("")}</select>${icon("down")}</label>
   </div>
   <div class="ra">${r.email ? `<button type="button" class="ib sm" data-act="recheck" title="Re-check email" aria-label="Re-check email">${icon("ref")}</button>` : ""}<button type="button" class="ib sm danger" data-act="delete" title="Delete" aria-label="Delete lead">${icon("trash")}</button></div>
  </div>`;
}
function renderLeads() {
  const list = $("leads-list"), n = L.rows.length;
  $("leads-count").textContent = n ? n.toLocaleString() : "";
  if (!n) {
    const filtered = L.q || L.f || L.stage || L.channel;
    list.innerHTML = filtered ? emptyState("search", "No leads match", "Try another search or filter.", '<button type="button" class="btn" id="clear-filters">Clear filters</button>')
      : emptyState("leads", "No leads yet", "Leads you find show up here.", '<a class="btn p" href="#/find">Find an email</a>');
    const c = $("clear-filters"); if (c) c.addEventListener("click", clearFilters);
    $("leads-more").innerHTML = ""; paintSelection(); return;
  }
  L.shown = Math.min(n, Math.max(PAGE_SIZE, L.shown && L.shown <= n ? L.shown : PAGE_SIZE));
  list.innerHTML = L.rows.slice(0, L.shown).map(leadRow).join("");
  paintMore(); paintSelection();
}
function paintMore() {
  const left = L.rows.length - L.shown;
  $("leads-more").innerHTML = left > 0 ? `<button type="button" class="btn" id="more-btn">Show ${Math.min(left, PAGE_SIZE)} more</button>` : "";
  const b = $("more-btn"); if (b) { b.addEventListener("click", showMore); moreObs.observe(b); }
}
function showMore() {
  const from = L.shown; L.shown = Math.min(L.rows.length, L.shown + PAGE_SIZE);
  $("leads-list").insertAdjacentHTML("beforeend", L.rows.slice(from, L.shown).map((r, i) => leadRow(r, i)).join(""));
  paintMore(); paintSelection();
}
const moreObs = new IntersectionObserver((es) => es.forEach((e) => { if (e.isIntersecting) { moreObs.unobserve(e.target); showMore(); } }), { rootMargin: "400px" });
function replaceRow(r) {
  const el = $("leads-list").querySelector(`.lr[data-k="${CSS.escape(keyOf(r))}"]`);
  if (!el) return null;
  const tmp = document.createElement("div"); tmp.innerHTML = leadRow(r);
  const nw = tmp.firstElementChild; nw.style.animation = "none";
  el.replaceWith(nw); return nw;
}
function clearFilters() {
  L.q = ""; L.f = ""; L.stage = ""; L.channel = ""; $("leads-q").value = ""; $("gsearch").value = ""; $("leads-stage").value = ""; $("leads-channel").value = "";
  $$("#leads-filter .chip").forEach((c) => c.classList.toggle("on", c.dataset.f === ""));
  loadLeads();
}
const leadsSearch = debounce(() => loadLeads(), 300);
$("leads-q").addEventListener("input", () => { L.q = $("leads-q").value.trim(); $("leads-q").closest(".srch").classList.add("loading"); leadsSearch(); });
$("leads-q").addEventListener("keydown", (e) => { if (e.key === "Escape" && $("leads-q").value) { e.stopPropagation(); $("leads-q").value = ""; L.q = ""; loadLeads(); } });
$$("#leads-filter .chip").forEach((c) => c.addEventListener("click", () => {
  L.f = c.dataset.f;
  $$("#leads-filter .chip").forEach((x) => { x.classList.toggle("on", x === c); x.setAttribute("aria-selected", String(x === c)); });
  L.shown = 0; loadLeads();
}));
$("leads-stage").addEventListener("change", () => { L.stage = $("leads-stage").value; L.shown = 0; loadLeads(); });
$("leads-channel").addEventListener("change", () => { L.channel = $("leads-channel").value; L.shown = 0; loadLeads(); });

// global search box (top bar) searches your leads live
const gSearch = debounce(() => { L.q = $("gsearch").value.trim(); $("leads-q").value = L.q; if (page !== "leads") go("leads"); else loadLeads(); }, 300);
$("gsearch").addEventListener("input", gSearch);
$("gsearch").addEventListener("keydown", (e) => { if (e.key === "Enter") { gSearch.cancel(); L.q = $("gsearch").value.trim(); $("leads-q").value = L.q; go("leads"); } });
document.addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); $("gsearch").focus(); $("gsearch").select(); }
  else if (e.key === "/" && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) { e.preventDefault(); (page === "leads" ? $("leads-q") : $("gsearch")).focus(); }
});

// one-tap actions on a row
async function saveMeta(r, change, quietly) {
  const k = keyOf(r);
  try {
    const res = await postJson("/api/leads/meta", { first_name: r.first_name, last_name: r.last_name, domain: r.domain, ...change }, { quiet: true });
    if (res.lead) { Object.assign(r, res.lead); leadIndex.set(k, r); }
    const el = replaceRow(r);
    if (el && "score" in change) { const sc = el.querySelector(".sc"); sc.classList.add("bump"); }
    if (drawerLead && keyOf(drawerLead) === k) paintDrawer(false);
    if (!quietly) toast("Saved");
    return true;
  } catch (e) { toast(e.message, "err"); replaceRow(r); return false; }
}
const NEXT_TEMP = { hot: "warm", warm: "cold", cold: "hot" };
$("leads-list").addEventListener("click", async (e) => {
  const row = e.target.closest(".lr"); if (!row) return;
  const r = leadIndex.get(row.dataset.k); if (!r) return;
  const act = e.target.closest("[data-act]");
  if (act) {
    e.stopPropagation();
    if (act.dataset.act === "score") { r.temp = NEXT_TEMP[r.temp]; saveMeta(r, { score: r.temp }, true); }
    if (act.dataset.act === "delete") deleteLeads([row.dataset.k]);
    if (act.dataset.act === "recheck") recheck(r, act);
    return;
  }
  if (e.target.closest(".ck,.stg,[data-copy],a")) return;
  openDrawerFor(r);
});
$("leads-list").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && e.target.classList.contains("lr")) openDrawerFor(leadIndex.get(e.target.dataset.k));
  if ((e.key === "Delete" || e.key === "Backspace") && e.target.classList.contains("lr")) deleteLeads([e.target.dataset.k]);
});
$("leads-list").addEventListener("change", (e) => {
  const row = e.target.closest(".lr"); if (!row) return;
  const r = leadIndex.get(row.dataset.k);
  if (e.target.classList.contains("rstage")) saveMeta(r, { pipeline: e.target.value }, true).then((ok) => ok && toast(`Moved to ${STAGE[e.target.value]}`));
  if (e.target.classList.contains("rck")) { if (e.target.checked) L.sel.add(row.dataset.k); else L.sel.delete(row.dataset.k); row.classList.toggle("sel", e.target.checked); paintSelection(); }
});
async function recheck(r, btn) {
  if (btn) btn.classList.add("busy");
  try {
    const res = await postJson("/api/reverify", { first_name: r.first_name, last_name: r.last_name, domain: r.domain }, { quiet: true });
    Object.assign(r, { email: res.email, status: res.status });
    if (page === "leads") loadLeads(true); else replaceRow(r);
    if (drawerLead === r) paintDrawer(false);
    toast(res.status === "valid" ? "Email is verified" : res.status === "risky" ? "Still unsure" : "Email no longer works", res.status === "not_found" ? "err" : "ok");
  } catch (e) { toast(e.message, "err"); } finally { if (btn) btn.classList.remove("busy"); }
}

// ----- selection + bulk bar -----
function paintSelection() {
  const n = L.sel.size, all = $("leads-all"), shown = L.rows.length;
  all.checked = n > 0 && n >= shown; all.indeterminate = n > 0 && n < shown;
  $("bulk-n").textContent = `${n} selected`;
  const on = n > 0 && page === "leads";
  $("bulkbar").classList.toggle("on", on); $("bulkbar").setAttribute("aria-hidden", String(!on));
  document.body.classList.toggle("has-bulk", on);
}
function clearSelection() {
  L.sel.clear();
  $$("#leads-list .lr.sel").forEach((r) => { r.classList.remove("sel"); r.querySelector(".rck").checked = false; });
  paintSelection();
}
$("leads-all").addEventListener("change", (e) => {
  if (e.target.checked) L.rows.forEach((r) => L.sel.add(keyOf(r))); else L.sel.clear();
  $$("#leads-list .lr").forEach((row) => { const on = L.sel.has(row.dataset.k); row.classList.toggle("sel", on); row.querySelector(".rck").checked = on; });
  paintSelection();
});
$("bulk-stage").addEventListener("change", async (e) => {
  const v = e.target.value; e.target.value = ""; if (!v) return;
  const stage = v === "__new" ? "" : v, rows = [...L.sel].map((k) => leadIndex.get(k)).filter(Boolean);
  await Promise.all(rows.map((r) => saveMeta(r, { pipeline: stage }, true)));
  toast(`${rows.length} lead${rows.length === 1 ? "" : "s"} moved to ${STAGE[stage]}`);
});
$("bulk-score").addEventListener("change", async (e) => {
  const v = e.target.value; e.target.value = ""; if (!v) return;
  const rows = [...L.sel].map((k) => leadIndex.get(k)).filter(Boolean);
  await Promise.all(rows.map((r) => saveMeta(r, { score: v }, true)));
  toast(`${rows.length} lead${rows.length === 1 ? "" : "s"} marked ${v === "auto" ? "auto score" : TEMP[v]}`);
});
$("bulkbar").addEventListener("click", (e) => {
  const b = e.target.closest("[data-bulk]"); if (!b) return;
  if (b.dataset.bulk === "clear") clearSelection();
  if (b.dataset.bulk === "delete") deleteLeads([...L.sel]);
  if (b.dataset.bulk === "export") exportRows([...L.sel].map((k) => leadIndex.get(k)).filter(Boolean));
});
function exportRows(rows) {
  const f = ["first_name", "last_name", "domain", "email", "status", "score", "pipeline", "tags", "notes", "source", "found_at"];
  const q = (v) => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
  const csv = [f.join(",")].concat(rows.map((r) => f.map((k) => q(r[k])).join(","))).join("\n");
  const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob(["﻿" + csv], { type: "text/csv" })); a.download = "leads.csv"; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  toast(`Exported ${rows.length} lead${rows.length === 1 ? "" : "s"}`);
}
$("leads-export").addEventListener("click", () => { location.href = "/api/history/export?" + leadsParams(); });

// ----- delete with undo -----
function deleteLeads(keys) {
  keys = keys.filter((k) => leadIndex.has(k) && !pendingDelete.has(k));
  if (!keys.length) return;
  keys.forEach((k) => {
    pendingDelete.set(k, leadIndex.get(k));
    L.sel.delete(k);
    $$(`[data-k="${CSS.escape(k)}"]`).forEach((el) => { el.classList.add("leaving"); setTimeout(() => el.remove(), 320); });
  });
  L.rows = L.rows.filter((r) => !pendingDelete.has(keyOf(r)));
  $("leads-count").textContent = L.rows.length ? L.rows.length.toLocaleString() : "";
  L.shown = Math.max(0, L.shown - keys.length);
  if (drawerLead && keys.includes(keyOf(drawerLead))) closeDrawer();
  paintSelection();
  if (!L.rows.length && page === "leads") setTimeout(renderLeads, 330);
  const n = keys.length;
  toast(`${n} lead${n === 1 ? "" : "s"} deleted`, "ok", {
    action: "Undo", ms: 5000,
    onAction: () => { keys.forEach((k) => pendingDelete.delete(k)); refreshViews(); toast("Restored"); },
    onTimeout: () => flushDeletes(keys),
  });
}
async function flushDeletes(batch) {
  const keys = batch.filter((k) => pendingDelete.has(k)); // undone ones are skipped
  if (!keys.length) return;
  try {
    await postJson("/api/leads/delete", { leads: keys.map(keyObj) }, { quiet: true });
    keys.forEach((k) => { pendingDelete.delete(k); leadIndex.delete(k); });
    refreshCount();
  } catch (e) { keys.forEach((k) => pendingDelete.delete(k)); toast(e.message, "err"); refreshViews(); }
}
// Leaving the page while an undo is still possible: delete them now.
addEventListener("pagehide", () => {
  if (!pendingDelete.size) return;
  navigator.sendBeacon("/api/leads/delete", new Blob([JSON.stringify({ leads: [...pendingDelete.keys()].map(keyObj) })], { type: "text/plain" }));
  pendingDelete.clear();
});
function refreshViews() { if (page === "leads") loadLeads(true); if (page === "find") loadRecent(); refreshCount(); }

async function refreshCount() {
  try {
    const s = await api("/api/stats");
    const n = Object.values(s.status_counts || {}).reduce((a, b) => a + b, 0) - pendingDelete.size;
    $("nav-count").textContent = n > 0 ? (n > 999 ? "999+" : n) : "";
  } catch (e) { /* best effort */ }
}

// =====================================================================
// lead drawer
// =====================================================================
let drawerLead = null, drawerPrev = null;
function openDrawerFor(r) {
  if (!r) return;
  const k = keyOf(r);
  drawerLead = leadIndex.get(k) || r; leadIndex.set(k, drawerLead);
  if (drawerLead.temp == null) {
    // came from a fresh search: fetch the full row (score, stage, notes)
    api("/api/history?" + new URLSearchParams({ q: drawerLead.email || drawerLead.first_name })).then((rows) => {
      const full = rows.find((x) => keyOf(x) === k);
      if (full && drawerLead && keyOf(drawerLead) === k) { Object.assign(drawerLead, full); paintDrawer(true); }
    }).catch(() => {});
  }
  drawerPrev = document.activeElement;
  paintDrawer(true);
  $("scrim").hidden = false;
  const d = $("drawer"); d.classList.add("on"); d.setAttribute("aria-hidden", "false"); d.inert = false;
  setTimeout(() => d.focus(), 50);
}
function closeDrawer() {
  if (!drawerLead) return;
  flushNotes();
  const d = $("drawer"); d.classList.remove("on"); d.setAttribute("aria-hidden", "true"); d.inert = true;
  $("scrim").hidden = true; drawerLead = null;
  if (drawerPrev && drawerPrev.isConnected) drawerPrev.focus();
}
function paintDrawer(full) {
  const r = drawerLead; if (!r) return;
  const nm = fullName(r);
  $("dr-av").textContent = initials(r.first_name, r.last_name); $("dr-av").style.background = avColor(nm);
  $("dr-name").textContent = nm;
  const co = $("dr-co"); co.textContent = company(r);
  if (r.domain && r.domain.includes(".")) co.href = "https://" + r.domain; else co.removeAttribute("href");
  $("dr-email").innerHTML = r.email ? `<span class="e">${esc(r.email)}</span><span class="st ${esc(r.status)}">${esc(STATUS[r.status] || r.status)}</span>${copyBtn(r.email)}<a class="ib sm" href="mailto:${esc(r.email)}" aria-label="Write email" title="Write email">${icon("mail")}</a>`
    : `<span class="e mu">No email yet</span><span class="st ${esc(r.status)}">${esc(STATUS[r.status] || r.status || "")}</span>`;
  const seg = $("dr-score"), sv = r.temp == null ? null : r.score_auto ? "auto" : r.temp;
  segSelect(seg, sv ? seg.querySelector(`[data-s="${sv}"]`) : null);
  $("dr-score-h").textContent = r.temp == null ? "" : `${TEMP[r.temp]} · ${r.score}/100${r.score_auto ? " (worked out from email status and stage)" : " (set by you or the website chat)"}`;
  $$("#dr-stage button").forEach((b) => b.classList.toggle("on", b.dataset.v === (r.pipeline || "")));
  if (full) {
    $("dr-tags").value = r.tags || ""; $("dr-notes").value = r.notes || ""; $("dr-saved").classList.remove("on");
  }
  const facts = [["Found by", pname(r.source) || "–"], ["Added", r.found_at ? new Date(r.found_at.length <= 10 ? r.found_at + "T00:00" : r.found_at).toLocaleString() : "–"]];
  $("dr-facts").innerHTML = facts.map(([a, b]) => `<dt>${esc(a)}</dt><dd>${esc(b)}</dd>`).join("");
  $("dr-reverify").hidden = !r.email;
  const chans = (r.channels || []).filter((c) => CH[c.channel] && c.url);
  $("dr-reach").innerHTML = chans.map((c) => `<a class="ch-${c.channel}" href="${esc(c.url)}" target="_blank" rel="noopener">${icon(CH[c.channel][1])}${c.channel === "whatsapp" ? "Chat on WhatsApp" : "Open " + CH[c.channel][0]}</a>`).join("");
  $("dr-findli").hidden = !(chans.some((c) => c.channel === "linkedin") && r.status !== "valid");
  requestAnimationFrame(() => moveKnob(seg));
}
$("dr-x").addEventListener("click", closeDrawer);
$("scrim").addEventListener("click", closeDrawer);
$("drawer").addEventListener("keydown", (e) => {
  if (e.key === "Escape") { e.stopPropagation(); closeDrawer(); }
  if (e.key === "Tab") { // keep focus inside
    const f = $$('button:not([hidden]),a[href],input,textarea,select', $("drawer")).filter((x) => x.offsetParent);
    if (!f.length) return;
    if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f[f.length - 1].focus(); }
    else if (!e.shiftKey && document.activeElement === f[f.length - 1]) { e.preventDefault(); f[0].focus(); }
  }
});
$$("#dr-score button").forEach((b) => b.addEventListener("click", () => { if (!drawerLead) return; segSelect($("dr-score"), b); saveMeta(drawerLead, { score: b.dataset.s }, true); }));
$$("#dr-stage button").forEach((b) => b.addEventListener("click", () => {
  if (!drawerLead) return;
  $$("#dr-stage button").forEach((x) => x.classList.toggle("on", x === b));
  saveMeta(drawerLead, { pipeline: b.dataset.v }, true);
}));
let notesDirty = false;
const saveNotes = debounce(async () => {
  if (!drawerLead || !notesDirty) return;
  notesDirty = false;
  const ok = await saveMeta(drawerLead, { notes: $("dr-notes").value, tags: $("dr-tags").value }, true);
  if (ok) { const s = $("dr-saved"); s.classList.add("on"); setTimeout(() => s.classList.remove("on"), 1500); }
}, 700);
function flushNotes() { if (notesDirty) { saveNotes.cancel(); notesDirty = true; const r = drawerLead; postJson("/api/leads/meta", { first_name: r.first_name, last_name: r.last_name, domain: r.domain, notes: $("dr-notes").value, tags: $("dr-tags").value }, { quiet: true }).then((res) => { if (res.lead) { Object.assign(r, res.lead); replaceRow(r); } }).catch((e) => toast(e.message, "err")); notesDirty = false; } }
["dr-notes", "dr-tags"].forEach((id) => $(id).addEventListener("input", () => { notesDirty = true; saveNotes(); }));
$("dr-reverify").addEventListener("click", () => drawerLead && recheck(drawerLead, $("dr-reverify")));
$("dr-findli").addEventListener("click", async () => {
  const r = drawerLead; if (!r) return;
  const b = $("dr-findli"); b.classList.add("busy");
  try {
    const res = await postJson("/api/leads/find-email", { first_name: r.first_name, last_name: r.last_name, domain: r.domain }, { quiet: true });
    if (!res.email) { toast("No email found for this profile", "err"); return; }
    toast(`Found ${res.email}`);
    const k = keyOf(r); leadIndex.delete(k);
    Object.assign(r, { first_name: res.first_name, last_name: res.last_name, domain: res.domain, email: res.email, status: res.status, source: res.source, temp: null });
    closeDrawer(); refreshViews(); setTimeout(() => openDrawerFor(r), 350);
  } catch (e) { toast(e.message, "err"); } finally { b.classList.remove("busy"); }
});
$("dr-delete").addEventListener("click", () => drawerLead && deleteLeads([keyOf(drawerLead)]));

// Esc: close menus / drawer
document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closeMenus(); closeDrawer(); } });

// =====================================================================
// bulk upload (CSV) + jobs
// =====================================================================
let csvFile = null, csvHeader = null, csvRawRows = null, mappedRows = null, currentJobId = null, jobTimer = null, currentJob = null;
const HEADER_SYNONYMS = {
  first_name: ["first_name", "firstname", "first", "fname", "given_name"],
  last_name: ["last_name", "lastname", "last", "lname", "surname", "family_name"],
  domain: ["domain", "company_domain", "website", "company_website", "url", "company_url", "web"],
};
const normHeader = (h) => h.trim().toLowerCase().replace(/[\s-]+/g, "_");
function autoMap(header) {
  const normed = header.map(normHeader), map = {};
  for (const t of ["first_name", "last_name", "domain"]) { const i = normed.findIndex((h) => h === t || HEADER_SYNONYMS[t].includes(h)); map[t] = i >= 0 ? i : null; }
  return map;
}
function parseCsv(text) {
  // Handles quotes, commas and line breaks inside quoted cells.
  const rows = []; let row = [], cur = "", q = false;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (q) { if (c === '"' && text[i + 1] === '"') { cur += '"'; i++; } else if (c === '"') q = false; else cur += c; }
    else if (c === '"') q = true;
    else if (c === ",") { row.push(cur); cur = ""; }
    else if (c === "\n" || c === "\r") { if (c === "\r" && text[i + 1] === "\n") i++; row.push(cur); cur = ""; if (row.some((x) => x.trim())) rows.push(row); row = []; }
    else cur += c;
  }
  row.push(cur); if (row.some((x) => x.trim())) rows.push(row);
  return rows;
}
const csvCell = (v) => { const s = v == null ? "" : String(v); return /[",\n\r]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s; };
function rowsToCsv(rows) {
  const cols = []; rows.forEach((r) => Object.keys(r).forEach((k) => { if (!cols.includes(k)) cols.push(k); }));
  return [cols.join(",")].concat(rows.map((r) => cols.map((c) => csvCell(r[c])).join(","))).join("\n");
}
function simpleTable(rows, cols, labels) {
  return `<table><tr>${cols.map((c) => `<th>${esc((labels && labels[c]) || c.replace(/_/g, " "))}</th>`).join("")}</tr>${rows.map((r) => `<tr>${cols.map((c) => `<td>${c === "status" && STATUS[r[c]] ? `<span class="st ${esc(r[c])}">${esc(STATUS[r[c]])}</span>` : esc(r[c])}</td>`).join("")}</tr>`).join("")}</table>`;
}
function applyMapping(map) {
  mappedRows = csvRawRows.map((cells) => {
    const row = { first_name: cells[map.first_name] ?? "", last_name: cells[map.last_name] ?? "", domain: cells[map.domain] ?? "" };
    csvHeader.forEach((h, i) => { const k = normHeader(h); if (!(k in row) && ![map.first_name, map.last_name, map.domain].includes(i)) row[k] = cells[i] ?? ""; });
    return row;
  });
  $("csv-mapping").hidden = true;
  setMsg($("csv-msg"), `${mappedRows.length.toLocaleString()} people ready. First few:`, "ok");
  $("csv-preview").innerHTML = `<div class="tblw">${simpleTable(mappedRows.slice(0, 5), ["first_name", "last_name", "domain"], { first_name: "First name", last_name: "Last name", domain: "Company website" })}</div>`;
  $("csv-preview").hidden = false;
  $("batch-btn").hidden = !mappedRows.length;
  $("batch-btn").querySelector("span").textContent = `Find ${mappedRows.length.toLocaleString()} emails`;
}
function showMappingPanel(map) {
  [["first", "first_name"], ["last", "last_name"], ["domain", "domain"]].forEach(([f, t]) => {
    const sel = $("map-" + f);
    sel.innerHTML = '<option value="">Choose a column</option>' + csvHeader.map((h, i) => `<option value="${i}">${esc(h)}</option>`).join("");
    if (map[t] != null) sel.value = String(map[t]);
  });
  $("csv-mapping").hidden = false;
  setMsg($("csv-msg"), "Your column names are different. Pick them below.", "warn");
}
$("map-apply").addEventListener("click", () => {
  const map = { first_name: $("map-first").value, last_name: $("map-last").value, domain: $("map-domain").value };
  if (Object.values(map).some((v) => v === "")) { setMsg($("csv-msg"), "Pick a column for all three.", "err"); return; }
  applyMapping({ first_name: +map.first_name, last_name: +map.last_name, domain: +map.domain });
});
$("csv-file").addEventListener("change", async () => {
  csvFile = $("csv-file").files[0] || null;
  csvHeader = csvRawRows = mappedRows = null;
  $("batch-btn").hidden = true; $("csv-preview").hidden = true; $("csv-mapping").hidden = true; setMsg($("csv-msg"), "");
  if (!csvFile) return;
  if (!/\.csv$/i.test(csvFile.name) && csvFile.type !== "text/csv") { setMsg($("csv-msg"), "Please choose a .csv file. In Excel or Google Sheets use File → Download → CSV.", "err"); return; }
  try {
    const rows = parseCsv((await csvFile.text()).replace(/^﻿/, ""));
    csvHeader = rows[0] || []; csvRawRows = rows.slice(1);
    if (!csvRawRows.length) { setMsg($("csv-msg"), "The file has no rows.", "err"); return; }
    if (csvRawRows.length > 10000) { setMsg($("csv-msg"), `The file has ${csvRawRows.length.toLocaleString()} rows. The limit is 10,000; split it into smaller files.`, "err"); return; }
    const map = autoMap(csvHeader);
    if (map.first_name != null && map.last_name != null && map.domain != null) applyMapping(map); else showMappingPanel(map);
  } catch (e) { setMsg($("csv-msg"), "Could not read the file: " + e.message, "err"); }
});
const dz = $("dropzone");
["dragover", "dragenter"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("drag"); }));
["dragleave", "drop"].forEach((ev) => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("drag"); }));
dz.addEventListener("drop", (e) => { if (!e.dataTransfer.files.length) return; $("csv-file").files = e.dataTransfer.files; $("csv-file").dispatchEvent(new Event("change")); });
$("batch-btn").addEventListener("click", async () => {
  if (!csvFile || !mappedRows) return;
  const btn = $("batch-btn"); btn.disabled = true;
  try {
    const form = new FormData();
    form.append("file", new File([rowsToCsv(mappedRows)], csvFile.name, { type: "text/csv" }));
    const r = await api("/api/jobs", { method: "POST", body: form });
    setMsg($("csv-msg"), `Started: ${r.total.toLocaleString()} people. You can leave this page; it keeps running.`, "ok");
    btn.hidden = true; $("csv-preview").hidden = true; $("csv-file").value = "";
    openJob(r.job_id); loadJobsList();
  } catch (e) { setMsg($("csv-msg"), e.message, "err"); } finally { btn.disabled = false; }
});
function openJob(id) {
  currentJobId = id;
  clearTimeout(jobTimer);
  $("job-panel").hidden = false;
  pollJob();
  setTimeout(() => $("job-panel").scrollIntoView({ behavior: reduceMotion() ? "auto" : "smooth", block: "start" }), 60);
}
async function pollJob() {
  if (!currentJobId) return;
  let job;
  try { job = await api("/api/jobs/" + currentJobId); } catch (e) { setMsg($("job-status"), e.message, "err"); return; }
  currentJob = job;
  const running = job.status === "running" || job.status === "queued";
  $("job-title").textContent = job.kind === "reverify" ? "Re-checking emails" : job.filename || "Bulk upload";
  $("job-badge").textContent = running ? "Running" : job.status === "paused" ? "Paused" : job.status === "done" ? "Finished" : cap(job.status);
  const pct = job.total ? (job.done / job.total) * 100 : 0;
  $("bar-fill").style.width = pct.toFixed(1) + "%";
  $("bar-fill").parentElement.classList.toggle("run", running);
  const c = { valid: 0, risky: 0, not_found: 0 }, failed = job.rows.filter((r) => r.state === "failed").length;
  job.rows.forEach((r) => { if (r.state === "done" && c[r.status] != null) c[r.status]++; });
  $("job-stats").innerHTML = `<span class="pill">${job.done.toLocaleString()} / ${job.total.toLocaleString()} done</span><span class="st valid">${c.valid} verified</span><span class="st risky">${c.risky} unsure</span><span class="st not_found">${c.not_found} not found</span>${failed ? `<span class="st invalid">${failed} failed</span>` : ""}`;
  if (running) setMsg($("job-status"), "Working… you can leave this page.", "");
  else if (job.status === "paused") setMsg($("job-status"), "Paused: " + (job.error || "sources ran out"), "err");
  else setMsg($("job-status"), failed ? `${failed} rows failed. Press Resume / retry.` : "All done.", failed ? "warn" : "ok");
  $("resume-btn").hidden = running;
  $("download-btn").hidden = !job.rows.some((r) => r.state === "done");
  const shown = job.rows.slice(0, 300).map((r) => ({ ...r, status: r.state === "pending" ? "" : r.state === "failed" ? "invalid" : r.status }));
  $("batch-table").innerHTML = simpleTable(shown, ["first_name", "last_name", "domain", "email", "status"], { first_name: "First", last_name: "Last", domain: "Company" });
  if (running) jobTimer = setTimeout(pollJob, document.hidden ? 5000 : 1500);
  else { loadJobsList(); loadAlerts(); refreshCount(); }
}
$("resume-btn").addEventListener("click", async () => {
  if (!currentJobId) return;
  try { await postJson(`/api/jobs/${currentJobId}/resume`, { include_not_found: $("retry-notfound").checked }); openJob(currentJobId); }
  catch (e) { setMsg($("job-status"), e.message, "err"); }
});
$("download-btn").addEventListener("click", () => {
  if (!currentJob) return;
  const rows = currentJob.rows.filter((r) => r.state === "done"); if (!rows.length) return;
  const cols = []; rows.forEach((r) => Object.keys(r).forEach((k) => { if (!["idx", "email_in", "extra", "state", "log", "job_id"].includes(k) && !cols.includes(k)) cols.push(k); }));
  const csv = [cols.join(",")].concat(rows.map((r) => cols.map((c) => csvCell(r[c])).join(","))).join("\n");
  const a = document.createElement("a"); a.href = URL.createObjectURL(new Blob(["﻿" + csv], { type: "text/csv" })); a.download = `results_${currentJob.id}.csv`; a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 2000);
});
async function loadJobsList() {
  const box = $("jobs-list");
  try {
    const list = await api("/api/jobs");
    if (!list.length) { box.innerHTML = emptyState("file", "No uploads yet", "Your bulk uploads will show here."); return; }
    box.innerHTML = list.slice(0, 30).map((j, i) => `<div class="item click" data-job="${esc(j.id)}" tabindex="0" role="button" style="animation-delay:${i * 25}ms">
      <span class="di" style="width:36px;height:36px;border-radius:10px">${icon(j.kind === "reverify" ? "ref" : "file")}</span>
      <div class="grow"><b>${esc(j.kind === "reverify" ? "Re-check emails" : j.filename || j.id)}</b><small>${esc(rel(j.created_at))} · ${j.done}/${j.total} done</small></div>
      <span class="st ${j.status === "done" ? "valid" : j.status === "paused" || j.status === "error" ? "not_found" : "risky"}">${esc(j.status === "done" ? "Finished" : cap(j.status))}</span></div>`).join("");
  } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
}
$("jobs-list").addEventListener("click", (e) => { const it = e.target.closest("[data-job]"); if (it) openJob(it.dataset.job); });
$("jobs-list").addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target.dataset.job) openJob(e.target.dataset.job); });

// =====================================================================
// dashboard
// =====================================================================
let dashCache = null;
const fmtDay = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const niceMax = (m) => [4, 5, 10, 20, 40, 50, 100, 200, 500, 1000, 2000, 5000].find((x) => x >= m) || Math.ceil(m / 1000) * 1000;
const rangeDays = () => { const n = +$("rng").value || 30, out = []; for (let i = n - 1; i >= 0; i--) { const d = new Date(); d.setDate(d.getDate() - i); out.push(fmtDay(d)); } return out; };
function drawDaily(stats) {
  const days = rangeDays(), tot = {}, ok = {};
  stats.daily.forEach((r) => { tot[r.found_at] = (tot[r.found_at] || 0) + r.c; if (r.status === "valid") ok[r.found_at] = (ok[r.found_at] || 0) + r.c; });
  const v = days.map((d) => tot[d] || 0), w = days.map((d) => ok[d] || 0), max = niceMax(Math.max(1, ...v));
  const W = 600, H = 170, L0 = 34, n = days.length, step = (W - L0) / n, bw = Math.max(2, step * 0.62);
  const grid = [0, 1, 2, 3, 4].map((i) => { const y = 8 + (i * H) / 4; return `<path class="gl" d="M${L0} ${y}H${W}"/><text x="0" y="${y + 4}">${Math.round(max - (i * max) / 4)}</text>`; }).join("");
  const labels = [0, 1, 2, 3, 4, 5].map((i) => { const j = Math.round((i * (n - 1)) / 5), d = days[j]; return `<text x="${L0 + j * step + (i === 5 ? bw : 0)}" y="${H + 26}"${i === 5 ? ' text-anchor="end"' : ""}>${MON[+d.slice(5, 7) - 1]} ${+d.slice(8)}</text>`; }).join("");
  const bars = v.map((x, i) => {
    const x0 = L0 + i * step, h1 = (x / max) * H, h2 = (w[i] / max) * H;
    return `<g><title>${days[i]}: ${x} found, ${w[i]} verified</title><rect class="b1 gr" x="${x0}" y="${8 + H - h1}" width="${bw}" height="${h1}" rx="2" style="animation-delay:${i * 8}ms"/><rect class="b2 gr" x="${x0}" y="${8 + H - h2}" width="${bw}" height="${h2}" rx="2" style="animation-delay:${i * 8}ms"/></g>`;
  }).join("");
  $("chart-daily").innerHTML = `<svg viewBox="0 0 ${W} ${H + 32}" role="img" aria-label="Leads per day">${grid}${bars}${labels}</svg>`;
}
function drawFunnel(stats) {
  const sc = stats.status_counts || {}, pc = stats.pipeline_counts || {};
  const total = Object.values(sc).reduce((a, b) => a + b, 0);
  const steps = [["All leads", total], ["Verified", sc.valid || 0], ["Interested", ["interested", "contacted", "replied", "closed"].reduce((a, k) => a + (pc[k] || 0), 0)], ["Contacted", ["contacted", "replied", "closed"].reduce((a, k) => a + (pc[k] || 0), 0)], ["Replied", (pc.replied || 0) + (pc.closed || 0)], ["Closed", pc.closed || 0]];
  $("funnel").innerHTML = steps.map(([t, n]) => `<div class="fr"><span>${t}</span><i class="bar"><i style="width:0" data-w="${total ? Math.max(n ? 2 : 0, (n / total) * 100) : 0}"></i></i><b>${n.toLocaleString()}</b></div>`).join("");
  requestAnimationFrame(() => requestAnimationFrame(() => $$("#funnel [data-w]").forEach((e) => { e.style.width = e.dataset.w + "%"; })));
}
function renderQuotaTable(quota) {
  const rows = quota.filter((q) => PROVIDERS.includes(q.provider));
  $("quota-table").innerHTML = `<table><tr><th>Source</th><th>Used</th><th>Limit</th><th>Left</th><th>Usage</th><th>Resets</th><th>Status</th></tr>${rows.map((q) => {
    const pct = q.monthly_limit ? Math.round((q.used / q.monthly_limit) * 100) : 0;
    const st = !q.configured ? ["", "No key"] : q.paused_until ? ["not_found", "Paused"] : q.exhausted ? ["not_found", "Used up"] : q.low ? ["risky", "Low"] : ["valid", "Active"];
    return `<tr><td><b>${esc(pname(q.provider))}</b></td><td>${q.used}</td><td>${q.monthly_limit}</td><td>${q.remaining}</td><td><div style="display:flex;gap:10px;align-items:center;min-width:140px"><i class="bar" style="flex:1"><i class="${q.exhausted ? "out" : q.low ? "low" : ""}" style="width:${Math.min(100, pct)}%"></i></i>${pct}%</div></td><td>${esc(q.paused_until ? new Date(q.paused_until).toLocaleString() : q.resets_on)}</td><td><span class="st ${st[0]}">${st[1]}</span></td></tr>`;
  }).join("")}</table>`;
}
function drawDashboard() {
  if (!dashCache) return;
  const { quota, stats } = dashCache, sc = stats.status_counts || {}, tc = stats.temp_counts || {};
  const total = Object.values(sc).reduce((a, b) => a + b, 0), valid = sc.valid || 0;
  const rows = quota.filter((q) => PROVIDERS.includes(q.provider) && q.configured);
  const used = rows.reduce((a, q) => a + q.used, 0), lim = rows.reduce((a, q) => a + q.monthly_limit, 0);
  const week = rangeDays().slice(-7), wk = stats.daily.filter((r) => week.includes(r.found_at)).reduce((a, r) => a + r.c, 0);
  countUp($("st-total"), total); $("st-week").textContent = `${wk} in the last 7 days`;
  countUp($("st-valid"), valid); $("st-rate").textContent = `${total ? Math.round((valid / total) * 100) : 0}% of searches`;
  countUp($("st-hot"), tc.hot || 0); $("st-warm").textContent = `${tc.warm || 0} warm`;
  countUp($("st-used"), used); $("st-lim").textContent = lim.toLocaleString();
  $("st-bar").style.width = (lim ? Math.min(100, (used / lim) * 100) : 0) + "%";
  drawDaily(stats); drawFunnel(stats);
}
$("rng").addEventListener("change", drawDashboard);
async function loadDashboard() {
  try {
    const [quota, stats] = await Promise.all([api("/api/quota"), api("/api/stats")]);
    dashCache = { quota, stats };
    renderQuotaTable(quota); drawDashboard(); paintQuota(quota);
  } catch (e) { $("quota-table").innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
}
$("lo-sync").addEventListener("click", async () => {
  const out = $("lo-account");
  setMsg(out, "Checking LeadOcean…");
  try {
    const r = await api("/api/leadocean/account"), flat = [];
    const walk = (o, pre) => Object.entries(o || {}).forEach(([k, v]) => {
      if (v && typeof v === "object" && !Array.isArray(v)) { if (pre.split(".").length < 2) walk(v, pre + k + "."); }
      else if (!Array.isArray(v) && /plan|used|remaining|limit|reset|status|period/i.test(k)) flat.push(`${pre}${k}: ${v}`);
    });
    walk(r.account, "");
    if (r.quota_state) flat.unshift(`quota: ${r.quota_state}` + (r.quota_reset ? ` (resets ${r.quota_reset})` : ""));
    setMsg(out, "LeadOcean — " + (flat.slice(0, 10).join(" · ") || "connected"), "ok");
  } catch (e) { setMsg(out, e.message, "err"); }
});

// =====================================================================
// automation: schedules, outreach, tokens
// =====================================================================
async function loadAutomation() {
  loadSchedules(); loadTokens(); paintConnections();
  try {
    const s = settings || (await loadSettings());
    setPlat(s.outreach.provider);
    $("oc-campaign").value = s.outreach.campaign || "";
    $("oc-key").value = ""; $("oc-key").placeholder = s.outreach.key_set ? "•••••• saved" : "API key";
    setTog(!!s.outreach.enabled);
  } catch (e) { /* shown on settings page */ }
}
function setTog(on) { $("oc-enabled").classList.toggle("on", on); $("oc-enabled").setAttribute("aria-checked", String(on)); }
function setPlat(p) { $("oc-provider").value = p || "instantly"; $$(".plat").forEach((b) => b.classList.toggle("on", b.dataset.prov === $("oc-provider").value)); }
$$(".plat").forEach((b) => b.addEventListener("click", () => setPlat(b.dataset.prov)));
$("oc-enabled").addEventListener("click", async () => {
  const on = !$("oc-enabled").classList.contains("on");
  setTog(on);
  try { await postJson("/api/settings", { outreach: { enabled: on } }, { quiet: true }); settings = null; toast(on ? "Auto-send is on" : "Auto-send is off"); }
  catch (e) { setTog(!on); setMsg($("oc-msg"), e.message, "err"); }
});
$("oc-save").addEventListener("click", async () => {
  const payload = { outreach: { provider: $("oc-provider").value, campaign: $("oc-campaign").value.trim(), enabled: $("oc-enabled").classList.contains("on") } };
  if ($("oc-key").value.trim()) payload.outreach.api_key = $("oc-key").value.trim();
  try { await postJson("/api/settings", payload); settings = null; setMsg($("oc-msg"), "Outreach settings saved.", "ok"); loadAutomation(); }
  catch (e) { setMsg($("oc-msg"), e.message, "err"); }
});
$("oc-push").addEventListener("click", async () => {
  try { const r = await postJson("/api/outreach/push", {}); setMsg($("oc-msg"), r.info || "Sent.", "ok"); }
  catch (e) { setMsg($("oc-msg"), e.message, "err"); }
});
async function loadSchedules() {
  const box = $("sch-list");
  try {
    const rows = await api("/api/schedules");
    box.innerHTML = rows.map((r) => `<div class="item" data-id="${esc(r.id)}">
      <div class="grow"><b>${esc(r.name || "Schedule")}</b><small>Every ${esc(r.interval_hours)} h · ${r.last_run ? "last run " + esc(rel(r.last_run)) : "not run yet"}</small></div>
      <button type="button" class="tog${r.enabled ? " on" : ""}" role="switch" aria-checked="${!!r.enabled}" aria-label="Schedule on" data-a="tog"><i></i></button>
      <button type="button" class="ib sm" data-a="run" title="Run now" aria-label="Run now">${icon("play")}</button>
      <button type="button" class="ib sm danger" data-a="del" title="Delete" aria-label="Delete schedule">${icon("trash")}</button></div>`).join("");
  } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
}
$("sch-list").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-a]"); if (!b) return;
  const id = b.closest(".item").dataset.id;
  try {
    if (b.dataset.a === "tog") { const on = !b.classList.contains("on"); b.classList.toggle("on", on); await postJson("/api/schedules/" + id, { enabled: on }, { quiet: true }); toast(on ? "Schedule on" : "Schedule paused"); }
    if (b.dataset.a === "run") { const r = await postJson(`/api/schedules/${id}/run`, {}, { quiet: true }); toast("Run started"); go("bulk"); openJob(r.job_id); }
    if (b.dataset.a === "del" && await confirmBox("Delete this schedule?", "It stops running. Leads already found stay.")) { await api("/api/schedules/" + id, { method: "DELETE" }); toast("Schedule deleted"); loadSchedules(); }
  } catch (err) { setMsg($("sch-msg"), err.message, "err"); loadSchedules(); }
});
$("sch-add").addEventListener("click", async () => {
  const url = $("sch-url").value.trim();
  if (!url) { const f = $("sch-url").closest(".fld"); f.classList.add("bad"); shake(f); $("sch-url").focus(); return; }
  try {
    await postJson("/api/schedules", { name: $("sch-name").value.trim(), csv_url: url, interval_hours: $("sch-interval").value, sheet_id: $("sch-sheet").value.trim() });
    setMsg($("sch-msg"), "Schedule added.", "ok");
    $("sch-name").value = $("sch-url").value = $("sch-sheet").value = "";
    loadSchedules();
  } catch (e) { setMsg($("sch-msg"), e.message, "err"); }
});
$("sch-url").addEventListener("input", () => $("sch-url").closest(".fld").classList.remove("bad"));
async function loadTokens() {
  const box = $("tok-list");
  try {
    const rows = await api("/api/tokens");
    box.innerHTML = rows.map((r) => `<div class="item" data-id="${esc(r.id)}">${icon("key")}<div class="grow"><b>${esc(r.name || "Token")}</b><small>Created ${esc(rel(r.created_at))} · ${r.last_used ? "used " + esc(rel(r.last_used)) : "never used"}</small></div><button type="button" class="btn sm danger" data-a="rev">Revoke</button></div>`).join("");
  } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
}
$("tok-list").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-a=rev]"); if (!b) return;
  if (!(await confirmBox("Revoke this token?", "Scripts using it will stop working right away.", "Revoke"))) return;
  try { await api("/api/tokens/" + b.closest(".item").dataset.id, { method: "DELETE" }); toast("Token revoked"); loadTokens(); }
  catch (err) { setMsg($("tok-msg"), err.message, "err"); }
});
$("tok-create").addEventListener("click", async () => {
  try {
    const r = await postJson("/api/tokens", { name: $("tok-name").value.trim() });
    $("tok-show").querySelector("code").textContent = r.token; $("tok-show").hidden = false;
    $("tok-copy").dataset.copy = r.token;
    setMsg($("tok-msg"), "Copy it now. It won’t be shown again.", "warn");
    $("tok-name").value = ""; loadTokens();
  } catch (e) { setMsg($("tok-msg"), e.message, "err"); }
});

// =====================================================================
// menus, notifications, account
// =====================================================================
const LS_READ = "lf_notif_read";
let notifs = [], openFresh = new Set();
const NS = { read: new Set(), dismissed: new Set() };
try { JSON.parse(localStorage.getItem(LS_READ) || "[]").forEach((id) => NS.read.add(id)); } catch (e) { /* storage blocked */ }
const visibleNotifs = () => notifs.filter((n) => !NS.dismissed.has(n.id));
function cacheRead() { try { localStorage.setItem(LS_READ, JSON.stringify([...NS.read].slice(-300))); } catch (e) { /* storage blocked */ } }
async function loadNotifState() {
  try {
    const st = await api("/api/notifications/state");
    st.read.forEach((id) => NS.read.add(id));
    st.dismissed.forEach((id) => { NS.dismissed.add(id); NS.read.add(id); });
  } catch (e) { /* offline: keep local cache */ }
}
function pushNotifState(state, ids) {
  if (!ids.length) return;
  ids.forEach((id) => { NS.read.add(id); if (state === "dismissed") NS.dismissed.add(id); });
  cacheRead();
  fetch("/api/notifications/state", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ state, ids }) }).catch(() => {});
}
function closeMenus() {
  ["notif", "umenu"].forEach((id) => { $(id).hidden = true; });
  $("bell").setAttribute("aria-expanded", "false"); $("usr").setAttribute("aria-expanded", "false");
}
function toggleMenu(id, btn) {
  const open = $(id).hidden;
  closeMenus();
  $(id).hidden = !open; btn.setAttribute("aria-expanded", String(open));
  if (open && id === "notif") {
    openFresh = new Set(visibleNotifs().filter((n) => !NS.read.has(n.id)).map((n) => n.id));
    renderNotifs(); pushNotifState("read", [...openFresh]); paintBell();
  }
}
function paintBell() {
  const unread = visibleNotifs().filter((n) => !NS.read.has(n.id)).length, b = $("bell-n"), prev = +(b.dataset.n || 0);
  b.dataset.n = unread; b.textContent = unread > 9 ? "9+" : unread;
  if (unread > prev) shake($("bell"));
  if (!unread && prev && !b.classList.contains("hidden")) { b.classList.add("bye"); setTimeout(() => { b.classList.remove("bye"); b.classList.add("hidden"); }, 200); }
  else b.classList.toggle("hidden", !unread);
  $("bell").setAttribute("aria-label", unread ? `Notifications, ${unread} unread` : "Notifications");
}
function renderNotifs() {
  const box = $("notif-list"), vis = visibleNotifs();
  $("notif-all").hidden = !vis.length;
  if (!vis.length) { box.innerHTML = '<div class="nz">You’re all caught up.</div>'; return; }
  box.innerHTML = vis.map((n) => `<div class="ni ${openFresh.has(n.id) || !NS.read.has(n.id) ? "u" : ""}" data-id="${esc(n.id)}"><button type="button" class="ni-go"><span class="lv ${n.lvl}"></span><span><b>${esc(n.t)}</b><span class="d">${esc(n.d)}</span></span></button><button type="button" class="ni-x" aria-label="Dismiss">${icon("x")}</button></div>`).join("");
}
$("notif-list").addEventListener("click", (e) => {
  const row = e.target.closest(".ni"); if (!row) return;
  const n = notifs.find((x) => x.id === row.dataset.id); if (!n) return;
  e.stopPropagation();
  if (e.target.closest(".ni-x")) { row.classList.add("gone"); pushNotifState("dismissed", [n.id]); setTimeout(() => { renderNotifs(); paintBell(); }, 200); return; }
  pushNotifState("read", [n.id]); paintBell(); closeMenus();
  if (n.go === "settings") go("settings");
  if (n.go === "job") { go("bulk"); openJob(n.job); }
});
$("notif-all").addEventListener("click", (e) => {
  e.stopPropagation();
  $$("#notif-list .ni").forEach((r) => r.classList.add("gone"));
  pushNotifState("dismissed", visibleNotifs().map((n) => n.id));
  setTimeout(() => { renderNotifs(); paintBell(); }, 200);
});
let meLoaded = false;
async function loadMe(authOn) {
  $("so").hidden = !authOn; $("so-note").hidden = authOn;
  if (meLoaded) return;
  try {
    const me = await api("/api/me"); meLoaded = true;
    if (!me.email) return;
    const nm = me.name || me.email.split("@")[0];
    document.querySelector("#usr .av").textContent = nm.split(/[\s._-]+/).filter(Boolean).slice(0, 2).map((x) => x[0].toUpperCase()).join("") || "U";
    document.querySelector("#usr .un").textContent = nm;
    $("u-head").innerHTML = `${esc(nm)}<small>${esc(me.email)}</small>`;
  } catch (e) { /* keep default */ }
}
async function refreshNotifs() {
  const [s, q, jobs] = (await Promise.allSettled([api("/api/settings"), api("/api/quota"), api("/api/jobs"), loadNotifState()])).map((r) => (r.status === "fulfilled" ? r.value : null));
  const list = [];
  if (s) {
    settings = s; loadMe(!!s.auth);
    if (!s.auth) list.push({ id: "auth-off", lvl: "warn", t: "Sign-in is turned off", d: "Anyone with the link can use the app. Set GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and ALLOWED_EMAILS on the server." });
    if (!s.keys.LEADOCEAN_API_KEY) list.push({ id: "no-leadocean", lvl: "warn", t: "Add your LeadOcean key", d: "It’s the main source; others are backup.", go: "settings" });
    if (!s.keys.REOON_API_KEY && ["APOLLO", "PROSPEO", "HUNTER"].some((p) => s.keys[p + "_API_KEY"])) list.push({ id: "no-reoon", lvl: "warn", t: "Add your Reoon key", d: "Emails from backup sources can’t be checked without it.", go: "settings" });
  }
  (q || []).filter((x) => x.configured).forEach((x) => {
    if (x.paused_until) list.push({ id: `q-${x.provider}-pause-${x.paused_until}`, lvl: "err", t: `${pname(x.provider)} paused`, d: `Back ${new Date(x.paused_until).toLocaleString()}. Using the next source.`, go: "settings" });
    else if (x.exhausted) list.push({ id: `q-${x.provider}-out-${x.resets_on}`, lvl: "err", t: `${pname(x.provider)} credits used up`, d: `Resets ${x.resets_on}. Using the next source.`, go: "settings" });
    else if (x.low) list.push({ id: `q-${x.provider}-low-${x.resets_on}`, lvl: "warn", t: `${pname(x.provider)} credits running low`, d: `${x.remaining} left of ${x.monthly_limit}.`, go: "settings" });
  });
  (jobs || []).slice(0, 5).forEach((x) => {
    const name = x.filename || x.id;
    if (x.status === "done") list.push({ id: `j-${x.id}-done`, lvl: "ok", t: "Bulk upload finished", d: `${name}: ${x.done}/${x.total} done.`, go: "job", job: x.id });
    else if (x.status === "paused" || x.status === "error") list.push({ id: `j-${x.id}-${x.status}`, lvl: "err", t: x.status === "paused" ? "Bulk upload paused" : "Bulk upload failed", d: `${name}${x.error ? ": " + x.error : ""}`, go: "job", job: x.id });
  });
  notifs = list; paintBell();
  if (!$("notif").hidden) renderNotifs();
}
$("bell").addEventListener("click", (e) => { e.stopPropagation(); toggleMenu("notif", $("bell")); });
$("usr").addEventListener("click", (e) => { e.stopPropagation(); toggleMenu("umenu", $("usr")); });
document.addEventListener("click", (e) => { if (!e.target.closest(".menu")) closeMenus(); });
$("umenu").addEventListener("click", (e) => { if (e.target.closest("a")) closeMenus(); });
$("so").addEventListener("click", async () => { try { await fetch("/api/logout", { method: "POST" }); } finally { location.href = "/login"; } });

// Live refresh: when you come back to the tab, and every minute while it is open.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  refreshNotifs(); refreshCount();
  if (page === "leads" && !drawerLead && !L.sel.size) loadLeads(true);
});
setInterval(() => { if (document.visibilityState === "visible") { refreshNotifs(); refreshCount(); } }, 60000);

// =====================================================================
// leads from other apps: Autopilot (Instagram + WhatsApp) and LinkedIn
// =====================================================================
const BOOKMARKLET = (origin) => "javascript:" + encodeURIComponent(`(()=>{var u=location.href.split(/[?#]/)[0];if(!/linkedin\\.com\\/(in|sales\\/lead|company)\\//.test(u)){alert('Open a LinkedIn profile first, then click Save to LeadFinder.');return}var g=function(s){var e=document.querySelector(s);return e?e.innerText.trim():''};var n=g('main h1')||g('h1');var t=g('main .text-body-medium')||g('.text-body-medium');window.open('${origin}/#/save?'+new URLSearchParams({li:u,name:n,title:t}),'_blank')})()`);
function paintConnections() {
  $("lf-origin").textContent = location.origin;
  $("lf-origin-copy").dataset.copy = location.origin;
  $("bookmarklet").href = BOOKMARKLET(location.origin);
  api("/api/tokens").then((rows) => {
    const t = rows.find((x) => /autopilot/i.test(x.name || ""));
    const router = settings && settings.leads_hook_set ? " Leads go through your n8n Lead Router (Google Sheet + Telegram alerts)." : "";
    $("ap-state").textContent = (!t ? "Not connected yet." : t.last_used ? `Connected. Autopilot last sent a lead ${rel(t.last_used)}.` : "Key created. Waiting for the first lead from Autopilot.") + router;
  }).catch(() => {});
}
$("bookmarklet").addEventListener("click", (e) => { e.preventDefault(); toast("Drag this button to your bookmarks bar", "ok"); });
$("ap-key").addEventListener("click", async () => {
  try {
    const r = await postJson("/api/tokens", { name: "Autopilot" });
    $("ap-show").querySelector("code").textContent = r.token; $("ap-copy").dataset.copy = r.token; $("ap-show").hidden = false;
    toast("Key created. Copy it now; it won’t be shown again.");
    loadTokens(); paintConnections();
  } catch (e) { toast(e.message, "err"); }
});
$("li-paste").addEventListener("keydown", (e) => { if (e.key === "Enter") openSave($("li-paste").value.trim()); });
$("li-paste").addEventListener("paste", () => setTimeout(() => openSave($("li-paste").value.trim()), 0));
function openSave(url) {
  if (!/linkedin\.com\/(in|sales\/lead|company)\//i.test(url)) { toast("Paste a LinkedIn profile link", "err"); return; }
  $("li-paste").value = "";
  location.hash = "#/save?" + new URLSearchParams({ li: url });
}

// ----- the Save LinkedIn lead page (opened by the bookmark) -----
let saveData = null;
function loadSave() {
  const q = new URLSearchParams((location.hash.split("?")[1] || ""));
  const url = q.get("li") || "";
  saveData = { url, name: (q.get("name") || "").replace(/\s+/g, " ").trim(), title: (q.get("title") || "").replace(/\s+/g, " ").trim() };
  if (!url) { go("auto"); return; }
  if (!saveData.name) { const slug = (url.match(/\/in\/([^/?#]+)/) || [])[1] || ""; saveData.name = decodeURIComponent(slug).replace(/-[0-9a-f]{6,}$/i, "").replace(/[-_]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase()); }
  const [f, l] = [saveData.name.split(" ")[0], saveData.name.split(" ").slice(1).join(" ")];
  $("sv-av").textContent = initials(f, l); $("sv-av").style.background = avColor(saveData.name);
  $("sv-name").textContent = saveData.name || "LinkedIn profile"; $("sv-title").textContent = saveData.title;
  $("sv-url").textContent = url.replace(/^https?:\/\/(www\.)?/, ""); $("sv-url").href = url;
  $("sv-name-in").value = saveData.name; $("sv-title-in").value = saveData.title;
  $("sv-result").innerHTML = ""; setMsg($("sv-msg"), "");
  $("sv-find").hidden = $("sv-save").hidden = false;
}
async function saveLinkedIn(findEmail) {
  const name = $("sv-name-in").value.trim();
  if (!name) { const f = $("sv-name-in").closest(".fld"); f.classList.add("bad"); shake(f); return; }
  try {
    const r = await postJson("/api/leads/inbound", { channel: "linkedin", source: "linkedin", linkedin_url: saveData.url, name, headline: $("sv-title-in").value.trim(), stage: "new" });
    let lead = r.lead, found = null;
    if (findEmail && lead.status !== "valid") {
      setMsg($("sv-msg"), "Saved. Looking for the email…");
      try { found = await postJson("/api/leads/find-email", { first_name: lead.first_name, last_name: lead.last_name, domain: lead.domain }, { quiet: true }); }
      catch (e) { setMsg($("sv-msg"), `Saved, but the email search failed: ${e.message}`, "warn"); }
      if (found && found.email) lead = { ...lead, first_name: found.first_name, last_name: found.last_name, domain: found.domain, email: found.email, status: found.status };
    }
    $("sv-find").hidden = $("sv-save").hidden = true;
    if (!$("sv-msg").classList.contains("warn")) setMsg($("sv-msg"), r.created ? "Saved to your leads." : "Already in your leads — updated.", "ok");
    const st = lead.email ? (lead.status === "valid" ? "valid" : "risky") : findEmail ? "not_found" : "valid";
    $("sv-result").innerHTML = `<div class="res ${st}"><svg class="seal" viewBox="0 0 40 40" aria-hidden="true"><circle cx="20" cy="20" r="17"/>${SEAL[st]}</svg><div class="rb">
      <div class="rt">${lead.email ? "Email found" : findEmail ? "No email found yet" : "Lead saved"}</div>${lead.email ? `<div class="em">${esc(lead.email)}</div>` : ""}
      <div class="rs">${lead.email ? esc(STATUS[lead.status] || "") : findEmail ? "You can try again later from the lead’s details." : "Find the email any time from the lead’s details."}</div></div>
      <div class="ra">${lead.email ? `<button type="button" class="btn p cp" data-copy="${esc(lead.email)}">${icon("copy", "a")}${icon("check", "b")}<span>Copy</span><span class="tip">Copied</span></button>` : ""}<button type="button" class="btn" id="sv-open">Open lead</button><button type="button" class="btn" id="sv-close">Back to LinkedIn</button></div></div>`;
    $("sv-open").onclick = () => { go("leads"); setTimeout(() => openDrawerFor(lead), 300); };
    $("sv-close").onclick = () => { window.close(); setTimeout(() => go("leads"), 200); };
    refreshCount();
  } catch (e) { setMsg($("sv-msg"), e.message, "err"); }
}
$("sv-find").addEventListener("click", () => saveLinkedIn(true));
$("sv-save").addEventListener("click", () => saveLinkedIn(false));
$("sv-name-in").addEventListener("input", () => $("sv-name-in").closest(".fld").classList.remove("bad"));

// =====================================================================
// start
// =====================================================================
$("drawer").inert = true;
applyTheme(document.documentElement.dataset.theme || "dark");
route();
loadAlerts();
refreshCount();
if (document.fonts) document.fonts.ready.then(() => { moveNav(); $$(".seg").forEach(moveKnob); });
