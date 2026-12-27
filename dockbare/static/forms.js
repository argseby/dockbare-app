// Form parts shared by the backup, schedule and stack dialogs, and the lists they are filled from.
import { $, $$, esc, icon, api, switchHtml, fmtBytes, formValues } from "./ui.js";

export const state = { overview: null, volumes: [], backups: [], remotes: [], schedules: [], expanded: new Set(), volFilter: "", volSearch: "" };
export async function loadRemotes() { state.remotes = await api.get("/api/remotes"); return state.remotes; }

export const isAnon = (name) => /^[0-9a-f]{64}$/.test(name);
export const sortVolumes = (vols) => [...vols].sort((a, b) => (isAnon(a.name) - isAnon(b.name)) || a.name.localeCompare(b.name));
export const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
export const ENGINES = { postgres: "PostgreSQL", mysql: "MySQL / MariaDB" };
export const METHODS = { files: "Files", sqlite: "SQLite copy", dump: "Database dump" };
export const plural = (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`;
export const remoteName = (id) => state.remotes.find((r) => r.id === id)?.name || "?";

// ---- behaviour: segmented controls and fields that only apply to some choices --------
// <div class="seg" data-seg="name"> writes a hidden input; data-when="name=a|b&other=c" shows an element
// only while every named field has one of the listed values.
export function segHtml(name, value, options, cls = "") {
  return `<div class="seg ${cls}" data-seg="${esc(name)}" role="group">${options.map(([v, label]) => `<button type="button" data-v="${esc(v)}" class="${v === value ? "active" : ""}" aria-pressed="${v === value}">${esc(label)}</button>`).join("")}<input type="hidden" name="${esc(name)}" value="${esc(value)}"></div>`;
}
export function liveForm(root, onChange) {
  const sync = () => {
    const f = formValues(root);
    $$("[data-when]", root).forEach((el) => {
      const show = el.dataset.when.split("&").every((rule) => { const [k, vals] = rule.split("="); return vals.split("|").includes(String(f[k] ?? "")); });
      el.classList.toggle("hidden", !show);
    });
    onChange && onChange(f);
  };
  $$("[data-seg] button", root).forEach((b) => b.addEventListener("click", () => {
    const seg = b.closest("[data-seg]");
    $$("button", seg).forEach((x) => { x.classList.toggle("active", x === b); x.setAttribute("aria-pressed", x === b); });
    $("input", seg).value = b.dataset.v;
    sync();
  }));
  root.addEventListener("input", sync);
  root.addEventListener("change", sync);
  sync();
  return sync;
}

export function section(title, body, help = "") {
  return `<section class="fs"><div class="fs-h"><h3>${esc(title)}</h3>${help ? `<p>${help}</p>` : ""}</div><div class="fs-c">${body}</div></section>`;
}
export function choice(name, value, checked, title, text, attrs = "") {
  return `<label class="choice"><input type="radio" name="${esc(name)}" value="${esc(value)}" ${checked ? "checked" : ""} ${attrs}><span><b>${title}</b><span class="muted small">${text}</span></span></label>`;
}

// ---- remotes and encryption ----------------------------------------------------------
export function remoteCheckList(selected, name = "remotes") {
  const rs = state.remotes.filter((r) => r.enabled);
  if (!rs.length) return `<div class="help">No remotes configured. Backups stay on this server only. <a href="#remotes">Add a remote</a>.</div>`;
  return `<div class="check-list">${rs.map((r) => `<label class="check"><input type="checkbox" name="${name}" data-multi="1" value="${esc(r.id)}" ${selected.includes(r.id) ? "checked" : ""}> ${esc(r.name)} <span class="muted small">${esc(r.type.toUpperCase())} · ${esc(r.type === "s3" ? r.config.bucket : r.config.host)}</span></label>`).join("")}</div>`;
}
export function encryptSelect(value, encOn, encDefault) {
  return `<select name="encrypt" aria-label="Encryption" ${encOn ? "" : "disabled"}><option value="" ${value == null ? "selected" : ""}>Default (${encDefault && encOn ? "encrypted" : "plain"})</option><option value="yes" ${value === true ? "selected" : ""}>Encrypted</option><option value="no" ${value === false ? "selected" : ""}>Plain</option></select>${encOn ? "" : `<div class="help">No encryption key configured (<code>DOCKBARE_ENCRYPTION_KEY</code>).</div>`}`;
}
export const readEncrypt = (v) => (v === "yes" ? true : v === "no" ? false : null);   // undefined while the select is disabled

// ---- backup method -------------------------------------------------------------------
export function methodChoices(value, engine) {
  return `<div class="choices">
    ${choice("method", "files", value === "files", "Files", "Copies the whole volume. Stop the app meanwhile, so nothing changes halfway through.")}
    ${choice("method", "sqlite", value === "sqlite", "SQLite copy", "Copies the whole volume, with a consistent snapshot of every SQLite database in it. The app keeps running.")}
    ${engine || value === "dump" ? choice("method", "dump", value === "dump", "Database dump", `Asks ${esc(ENGINES[engine] || "the database")} for a consistent export. The database keeps running.`) : ""}
  </div>`;
}
export const incrementalSwitch = (on) => `${switchHtml("incremental", on, "Store only what changed")}<div class="help">Incremental: unchanged data is shared between backups, so frequent backups of large volumes stay small. Every backup can still be restored on its own.</div>`;

// ---- when ------------------------------------------------------------------------------
export function whenFields(s, tz) {
  const iv = s.interval_seconds || 86400;
  const unit = iv % 86400 === 0 ? 86400 : iv % 3600 === 0 ? 3600 : 60;
  return `${segHtml("mode", s.mode, [["daily", "At a fixed time"], ["interval", "Every few hours or days"]], "mb")}
    <div data-when="mode=daily"><div class="form-row"><div><label class="field">Time (${esc(tz)})</label><input type="time" name="time" value="${esc(s.time || "03:00")}"></div>
      <div><label class="field">Days</label><div class="day-pick">${DAYS.map((d, i) => `<label><input type="checkbox" name="weekdays" data-multi="1" value="${i}" ${(s.weekdays || []).includes(i) ? "checked" : ""}><span>${d}</span></label>`).join("")}</div></div></div></div>
    <div data-when="mode=interval"><div class="form-row"><div><label class="field">Every</label><input type="number" name="ivn" min="1" value="${iv / unit}"></div><div><label class="field">Unit</label><select name="ivu">${[[60, "minutes"], [3600, "hours"], [86400, "days"]].map(([v, l]) => `<option value="${v}" ${unit === v ? "selected" : ""}>${l}</option>`).join("")}</select></div></div></div>`;
}
export const readWhen = (f) => ({ mode: f.mode, time: f.time, weekdays: (f.weekdays || []).map(Number), interval_seconds: (f.ivn || 1) * Number(f.ivu) });

// ---- how long to keep -------------------------------------------------------------------
const TIERS = [["keep_last", "Newest"], ["keep_daily", "Daily"], ["keep_weekly", "Weekly"], ["keep_monthly", "Monthly"], ["keep_yearly", "Yearly"]];
const TIER_DEFAULTS = { keep_last: 3, keep_daily: 7, keep_weekly: 4, keep_monthly: 6, keep_yearly: 0 };

export function retentionFields(prefix, p) {
  const tiered = p.mode === "tiered", t = tiered ? p : TIER_DEFAULTS;
  return `${segHtml(`${prefix}mode`, tiered ? "tiered" : "simple", [["tiered", "Thin out over time"], ["simple", "By age or number"]], "mb")}
    <div data-when="${prefix}mode=tiered"><div class="tiers">${TIERS.map(([k, l]) => `<div><label class="field">${l}</label><input type="number" name="${prefix}${k}" min="0" value="${t[k] || 0}"></div>`).join("")}</div>
      <div class="help">Keeps the newest backups, plus one for each of the last days, weeks, months and years.</div></div>
    <div data-when="${prefix}mode=simple"><div class="form-row"><div><label class="field">Delete after (days)</label><input type="number" name="${prefix}keep_days" min="0" step="any" value="${tiered ? 30 : +((p.keep_seconds || 0) / 86400).toFixed(4)}"></div><div><label class="field">Keep at most</label><input type="number" name="${prefix}keep_max" min="0" value="${tiered ? 0 : p.keep_max || 0}"></div></div>
      <div class="help">0 means no limit.</div></div>
    <div class="estimate small mt hidden" data-ret-preview="${prefix}"></div>`;
}
export function readRetention(f, prefix) {
  const tiered = f[`${prefix}mode`] === "tiered";
  const out = { mode: tiered ? "tiered" : "simple", keep_seconds: tiered ? 0 : Math.round((f[`${prefix}keep_days`] || 0) * 86400), keep_max: tiered ? 0 : f[`${prefix}keep_max`] || 0 };
  TIERS.forEach(([k]) => (out[k] = tiered ? f[`${prefix}${k}`] || 0 : 0));
  return out;
}
// Shows what a rule would do to the backups that exist today.
export function retentionPreview(root, prefix, volume) {
  const box = $(`[data-ret-preview="${prefix}"]`, root);
  let timer = null, last = "", seq = 0;
  return (f) => {
    const vol = volume(f), policy = readRetention(f, prefix), key = JSON.stringify([vol, policy]);
    if (!box || !vol || key === last) return;
    last = key;
    clearTimeout(timer);
    timer = setTimeout(async () => {
      const mine = ++seq;
      let html;
      try {
        const r = await api.post("/api/retention/preview", { volume: vol, policy });
        html = !r.total ? `${icon("info", "sm")} No backups yet. These rules apply after each run.`
          : !r.delete ? `${icon("check", "sm")} The next run would delete nothing (${plural(r.total, "backup")} today).`
          : `${icon("scissors", "sm")} The next run would delete <b>${r.delete}</b> of today's ${plural(r.total, "backup")} (${esc(fmtBytes(r.bytes))}).`;
      } catch (e) { html = `<span class="danger">${esc(e.message)}</span>`; }
      if (mine !== seq) return;
      box.innerHTML = html;
      box.classList.remove("hidden");
    }, 250);
  };
}
export function remoteRetentionFields(s) {
  const mode = !s.prune_remote ? "never" : s.remote_retention ? "own" : "same";
  return `<label class="field">On remotes</label>${segHtml("rr", mode, [["same", "Same rules"], ["own", "Own rules"], ["never", "Never delete"]])}
    <div class="mt" data-when="rr=own">${retentionFields("remote_", s.remote_retention || { mode: "tiered", ...TIER_DEFAULTS, keep_monthly: 12 })}</div>
    <div class="help" data-when="rr=never">Copies on remotes pile up until you delete them yourself.</div>`;
}
export function readKeep(f) {
  const { mode, ...local } = readRetention(f, "local_");
  return { retention: mode, ...local, prune_remote: f.rr !== "never", remote_retention: f.rr === "own" ? readRetention(f, "remote_") : null };
}
export const policyOf = (s) => ({ ...s, mode: s.retention });

// ---- restore -----------------------------------------------------------------------------
export function restoreSteps(keepDays, { dump = false } = {}) {
  return `<ol class="steps-list">
    <li>${icon("shield-check")}<div><b>Check the backup</b><span>It is read completely first. If it is damaged, nothing is touched.</span></div></li>
    <li data-when="safety=true">${icon("copy")}<div><b>Save the current data</b><span>Kept on this server for ${plural(keepDays, "day")}, so you can undo the restore.</span></div></li>
    <li>${icon("restore")}<div><b>Replace and restart</b><span>${dump ? "The database keeps running and gets the saved content. Other apps of the project stop meanwhile." : "Apps using the volume stop, get the restored data and start again."}</span></div></li>
  </ol>
  ${switchHtml("safety", true, "Save the current data first")}
  <div class="banner danger mt" data-when="safety=false">${icon("alert")}<div><b>This cannot be undone.</b> The current data is deleted for good.<label class="check mt-xs"><input type="checkbox" name="sure"> I understand</label></div></div>`;
}
