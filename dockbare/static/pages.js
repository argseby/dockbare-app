// Pages: dashboard, volumes & backups, schedules (+ shared backup / restore / prune dialogs)
import { $, $$, esc, icon, api, toast, modal, confirmDialog, taskLogModal, fmtBytes, fmtTime, ago, timeEl, bind, formValues, busy, switchHtml, emptyState, downloadUrl, applyWidths, progressPct, progressText, remoteBadge, sparkline, fileInput, keepFocus } from "./ui.js";
import { state, loadRemotes, sortVolumes, isAnon, ENGINES, METHODS, plural, remoteName, segHtml, liveForm, section, remoteCheckList, encryptSelect, readEncrypt, methodChoices, incrementalSwitch, whenFields, readWhen, retentionFields, retentionPreview, remoteRetentionFields, readKeep, policyOf, restoreSteps } from "./forms.js";
import { stackDialog } from "./stacks.js";
export { state, loadRemotes, sortVolumes };

// ------------------------------------------------------------------ dialogs
export async function backupDialog(preselect = []) {
  const [volumes] = await Promise.all([api.get("/api/volumes"), loadRemotes()]);
  const ov = state.overview || (await api.get("/api/overview"));
  const encOn = ov.encryption.configured;
  const vols = sortVolumes(volumes.filter((v) => !v.missing));
  const body = `
    <div class="form-group"><label class="field">Volumes</label>
      <div class="search mb">${icon("search", "sm")}<input type="search" placeholder="Filter volumes…" data-action="filter"></div>
      <div class="check-list" data-vols>${vols.map((v) => `<label class="check" data-name="${esc(v.name.toLowerCase())}"><input type="checkbox" name="volumes" data-multi="1" value="${esc(v.name)}" ${preselect.includes(v.name) ? "checked" : ""}> <span class="ellipsis">${esc(v.name)}</span> ${v.containers.length ? `<span class="muted small">${esc(v.containers.map((c) => c.name).join(", "))}</span>` : ""}</label>`).join("")}</div>
      <div class="flex small mt"><a href="#" data-action="all">Select all</a> · <a href="#" data-action="none">None</a> <span class="muted grow right" data-count></span></div>
      <div class="estimate small mt" data-estimate></div>
    </div>
    <div class="form-group"><label class="field">Upload to remotes</label>${remoteCheckList(state.remotes.filter((r) => r.enabled).map((r) => r.id))}</div>
    <div class="form-row">
      <div><label class="field">Method</label><select name="method"><option value="">As in the volume's schedule, otherwise files</option><option value="files">Files</option><option value="sqlite">SQLite copy (app keeps running)</option><option value="dump" data-dump>Database dump (database keeps running)</option></select><div class="help hidden" data-dump-help>A dump is only possible when every selected volume belongs to a PostgreSQL, MySQL or MariaDB container.</div></div>
      <div><label class="field">Size</label><select name="incremental"><option value="">As in the volume's schedule, otherwise complete</option><option value="no">Complete archive</option><option value="yes">Only what changed (incremental)</option></select></div>
    </div>
    <div class="form-row mt">
      <div><label class="field">Encryption</label>${encryptSelect(null, encOn, ov.encryption.default)}</div>
      <div data-when="method=|files"><label class="field">Containers</label>${switchHtml("stop_containers", true, "Stop the app while copying files")}<div class="help">Guarantees a consistent copy.</div></div>
    </div>`;
  const m = modal({ title: "Create backup", body, size: "wide", footer: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-action="go">${icon("play")} Start backup</button>` });
  const sizes = {};
  let estTimer = null;
  const estimate = async () => {
    const sel = $$("input[name=volumes]:checked", m.el).map((i) => i.value);
    const box = $("[data-estimate]", m.el);
    if (!sel.length) { box.innerHTML = ""; return; }
    const missing = sel.filter((v) => !(v in sizes)).slice(0, 25);
    if (missing.length) {
      box.innerHTML = `${icon("loader", "spin sm")} measuring ${missing.length} volume(s)…`;
      try { const r = await api.get(`/api/volumes/estimate?volumes=${encodeURIComponent(missing.join(","))}`); r.items.forEach((it) => (sizes[it.volume] = it)); } catch (e) { box.innerHTML = `<span class="danger">${esc(e.message)}</span>`; return; }
    }
    const rows = sel.map((v) => sizes[v]).filter(Boolean);
    const raw = rows.reduce((a, r) => a + (r.bytes || 0), 0), est = rows.reduce((a, r) => a + (r.estimated || 0), 0);
    const unknown = rows.filter((r) => r.bytes == null).length;
    box.innerHTML = `${icon("hard-drive", "sm")} <b>${esc(fmtBytes(raw))}</b> of data in ${sel.length} volume(s) → about <b>${esc(fmtBytes(est))}</b> per backup${unknown ? ` <span class="muted">(${unknown} could not be measured)</span>` : ""} <span class="muted">· compression from ${rows.some((r) => r.ratio_source === "history") ? "your previous backups" : "a default 60% ratio"}</span>`;
    $$("[data-vols] label", m.el).forEach((l) => { const v = l.querySelector("input").value; const sz = sizes[v]; const tag = l.querySelector(".vsize") || l.appendChild(Object.assign(document.createElement("span"), { className: "muted small vsize" })); tag.textContent = sz ? (sz.bytes == null ? "?" : `${fmtBytes(sz.bytes)} → ~${fmtBytes(sz.estimated)}`) : ""; });
  };
  const dumpable = () => {
    const sel = $$("input[name=volumes]:checked", m.el).map((i) => i.value);
    const ok = sel.length > 0 && sel.every((v) => vols.find((x) => x.name === v)?.engine);
    const opt = $("[data-dump]", m.el), method = $("select[name=method]", m.el);
    opt.disabled = !ok;
    if (!ok && method.value === "dump") method.value = "";
    $("[data-dump-help]", m.el).classList.toggle("hidden", ok || !vols.some((x) => x.engine));
  };
  const count = () => { dumpable(); $("[data-count]", m.el).textContent = `${$$("input[name=volumes]:checked", m.el).length} selected`; clearTimeout(estTimer); estTimer = setTimeout(estimate, 300); };
  bind(m.el, {
    filter: (el) => { const q = el.value.toLowerCase(); $$("[data-vols] label", m.el).forEach((l) => l.classList.toggle("hidden", !l.dataset.name.includes(q))); },
    all: () => { $$("[data-vols] label:not(.hidden) input", m.el).forEach((i) => (i.checked = true)); count(); },
    none: () => { $$("[data-vols] input", m.el).forEach((i) => (i.checked = false)); count(); },
    go: async (btn) => {
      const f = formValues(m.el);
      if (!f.volumes?.length) return toast("Select at least one volume", "warning");
      await busy(btn, async () => {
        const r = await api.post("/api/backups", { volumes: f.volumes, remotes: f.remotes || [], encrypt: readEncrypt(f.encrypt), stop_containers: f.stop_containers, method: f.method || null, incremental: f.incremental ? f.incremental === "yes" : null });
        toast(`${plural(r.tasks.length, "backup")} started`, "success");
        m.close();
      }).catch((e) => toast(e.message, "error"));
    },
  });
  $("[data-vols]", m.el).addEventListener("change", count);
  count();
  liveForm(m.el);
}

export async function restoreDialog(backup) {
  const [all, settings] = await Promise.all([api.get("/api/volumes"), api.get("/api/settings")]);
  const dump = backup.meta?.kind === "dump", undo = backup.source === "safety";
  // a dump goes back through a running database of the same kind, files fit into any volume
  const volumes = sortVolumes(all.filter((v) => !v.missing && (!dump || v.engine)));
  const known = volumes.some((v) => v.name === backup.volume);
  const body = `
    <dl class="kv mb"><dt>Backup</dt><dd><b>${esc(backup.volume)}</b>, ${esc(fmtTime(backup.created_at))} <span class="muted">(${esc(ago(backup.created_at))})</span></dd><dt>Content</dt><dd>${dump ? "database dump" : "files"}${backup.meta?.raw_bytes ? `, ${esc(fmtBytes(backup.meta.raw_bytes))}` : ""}${backup.encrypted ? ", encrypted" : ""}</dd></dl>
    ${backup.meta?.stack ? `<div class="banner info">${icon("layers")}<div>This backup is part of a backup of the stack <b>${esc(backup.meta.stack)}</b>. Restoring one volume alone can leave the app inconsistent. <a href="#stacks" data-close>Restore the whole stack</a></div></div>` : ""}
    <div class="form-group"><label class="field">Restore into</label><select name="volume">${known ? "" : `<option value="">Choose a volume</option>`}${volumes.map((v) => `<option value="${esc(v.name)}" ${v.name === backup.volume ? "selected" : ""}>${esc(v.name)}${v.containers.length ? ` (${esc(v.containers.map((c) => c.name).join(", "))})` : ""}</option>`).join("")}</select>
    ${known ? "" : `<div class="help">${dump ? `No running database uses <b>${esc(backup.volume)}</b>. Start its container first.` : `Volume <b>${esc(backup.volume)}</b> does not exist on this host. <a href="#recovery" data-close>Recovery</a> can create it.`}</div>`}</div>
    ${restoreSteps(settings.general.safety_keep_days, { dump })}`;
  const m = modal({ title: undo ? "Undo restore" : "Restore backup", body, footer: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-action="go">${icon("restore")} Restore</button>` });
  liveForm(m.el);
  bind(m.el, {
    go: async (btn) => {
      const f = formValues(m.el);
      if (!f.volume) return toast("Choose a volume to restore into", "warning");
      if (!f.safety && !f.sure) return toast("Confirm that the current data may be deleted for good", "warning");
      await busy(btn, async () => {
        const r = await api.post("/api/backups/restore", { path: backup.path, volume: f.volume, safety: f.safety });
        m.close(); taskLogModal(r.task.id);
      }).catch((e) => toast(e.message, "error"));
    },
  });
}

export async function pruneDialog(volume) {
  await loadRemotes();
  const body = `
    <p class="muted small">Delete old backups of <b>${esc(volume)}</b>. The newest backup is always kept.</p>
    <div class="form-row cols-3">
      <div><label class="field">Older than (days)</label><input type="number" name="days" min="0" value="30"></div>
      <div><label class="field">Older than (hours)</label><input type="number" name="hours" min="0" value="0"></div>
      <div><label class="field">Keep at most</label><input type="number" name="keep_max" min="0" value="0" placeholder="0 = unlimited"></div>
    </div>
    <div class="form-group mt">${switchHtml("delete_remote", false, "Also delete on remotes")}</div>
    <div class="mt"><div class="muted small" data-summary>Preview…</div><div class="log mt" data-preview></div></div>`;
  const m = modal({ title: "Prune backups", body, footer: `<button class="btn" data-close>Cancel</button><button class="btn btn-danger" data-action="go" disabled>${icon("scissors")} Delete</button>` });
  const preview = async () => {
    const f = formValues(m.el);
    const keep_seconds = (f.days || 0) * 86400 + (f.hours || 0) * 3600;
    try {
      const r = await api.post("/api/prune", { volume, keep_seconds, keep_max: f.keep_max || 0, dry_run: true });
      $("[data-summary]", m.el).textContent = `${r.deleted.length} backup(s) would be deleted, freeing ${fmtBytes(r.bytes)}; ${r.kept} kept.`;
      $("[data-preview]", m.el).textContent = r.deleted.map((d) => `${d.filename}  ${fmtBytes(d.size)}  ${fmtTime(d.created_at)}`).join("\n") || "Nothing matches.";
      $("[data-action=go]", m.el).disabled = r.deleted.length === 0;
    } catch (e) { $("[data-summary]", m.el).textContent = e.message; }
  };
  $$("input", m.el).forEach((i) => i.addEventListener("input", preview));
  preview();
  bind(m.el, {
    go: async (btn) => {
      const f = formValues(m.el);
      await busy(btn, async () => {
        const r = await api.post("/api/prune", { volume, keep_seconds: (f.days || 0) * 86400 + (f.hours || 0) * 3600, keep_max: f.keep_max || 0, delete_remote: f.delete_remote });
        toast(`Deleted ${r.deleted.length} backup(s), freed ${fmtBytes(r.bytes)}`, "success"); m.close(); window.dispatchEvent(new Event("dockbare:refresh"));
      }).catch((e) => toast(e.message, "error"));
    },
  });
}

export async function uploadDialog(preselect = "") {
  const volumes = sortVolumes((await api.get("/api/volumes")).filter((v) => !v.missing));
  const body = `<p class="muted small">Upload an existing <code>.tar.gz</code> or <code>.tar.gz.enc</code> backup into the local backup store.</p>
    <div class="form-group"><label class="field">Volume</label><select name="volume">${volumes.map((v) => `<option value="${esc(v.name)}" ${v.name === preselect ? "selected" : ""}>${esc(v.name)}</option>`).join("")}</select></div>
    <div class="form-group"><label class="field">File</label>${fileInput("file", ".gz,.enc,application/gzip")}</div>
    <div class="progress hidden" data-prog><div data-w="0"></div></div>`;
  const m = modal({ title: "Upload backup file", body, footer: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-action="go">${icon("upload")} Upload</button>` });
  bind(m.el, {
    go: async (btn) => {
      const file = $("input[type=file]", m.el).files[0];
      if (!file) return toast("Choose a file", "warning");
      const fd = new FormData(); fd.append("volume", $("select[name=volume]", m.el).value); fd.append("file", file);
      $("[data-prog]", m.el).classList.remove("hidden");
      await busy(btn, () => new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open("POST", "/api/backups/upload");
        xhr.setRequestHeader("X-Requested-With", "Dockbare");
        xhr.upload.onprogress = (e) => { if (e.lengthComputable) { $("[data-prog] div", m.el).style.width = `${Math.round((e.loaded / e.total) * 100)}%`; } };
        xhr.onload = () => { try { const d = JSON.parse(xhr.responseText); xhr.status < 300 ? resolve(d) : reject(new Error(d.error || "Upload failed")); } catch { reject(new Error("Upload failed")); } };
        xhr.onerror = () => reject(new Error("Upload failed"));
        xhr.send(fd);
      })).then(() => { toast("Backup uploaded", "success"); m.close(); window.dispatchEvent(new Event("dockbare:refresh")); }).catch((e) => toast(e.message, "error"));
    },
  });
}

async function pushDialog(backup) {
  await loadRemotes();
  const m = modal({ title: `Upload ${backup.filename} to remotes`, body: `<div class="form-group">${remoteCheckList([])}</div>`, footer: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-action="go">${icon("cloud-upload")} Upload</button>` });
  bind(m.el, { go: async (btn) => { const f = formValues(m.el); if (!f.remotes?.length) return toast("Select a remote", "warning"); await busy(btn, async () => { const r = await api.post("/api/backups/push", { path: backup.path, remotes: f.remotes }); m.close(); taskLogModal(r.task.id); }).catch((e) => toast(e.message, "error")); } });
}

async function backupEventsDialog(backup) {
  const m = modal({ title: `History of ${backup.filename}`, size: "wide", body: `<div class="muted">Loading…</div>`, footer: `<button class="btn" data-close>Close</button>` });
  try {
    const ev = await api.get(`/api/backups/events?path=${encodeURIComponent(backup.path)}`);
    $(".modal-c", m.el).innerHTML = ev.length ? `<div class="events">${ev.map(eventRow).join("")}</div>` : emptyState("No events recorded for this file.", "activity");
  } catch (e) { $(".modal-c", m.el).innerHTML = `<div class="banner danger">${esc(e.message)}</div>`; }
}

export function eventRow(e) {
  return `<div class="event level-${esc(e.level)}"><span class="dot"></span><div><div>${esc(e.message)}</div><div class="kind">${esc(e.kind)}${e.volume ? " · " + esc(e.volume) : ""}</div></div><div class="time" title="${esc(fmtTime(e.ts))}">${esc(ago(e.ts))}</div></div>`;
}

export function taskCard(t, compact = false) {
  const pct = progressPct(t);
  const meta = t.status === "running" || t.status === "queued" ? (progressText(t) || t.status) : t.status === "success" ? ("done" + (t.result?.size ? " · " + fmtBytes(t.result.size) : "") + (t.finished ? " · " + ago(t.finished) : "")) : (t.error || t.status);
  return `<div class="task" data-task="${esc(t.id)}"><div class="t">${t.status === "running" ? icon("loader", "spin sm") : t.status === "success" ? icon("circle-check", "sm") : icon("circle-x", "sm")}<span class="ellipsis grow">${esc(t.title)}</span><span class="meta" title="${esc(meta)}">${esc(meta)}</span></div>
    <div class="progress ${t.status === "success" ? "ok" : t.status === "failure" ? "bad" : ""} ${pct == null && t.status === "running" ? "indeterminate" : ""}"><div data-w="${pct == null ? (t.status === "running" ? 40 : 100) : pct}"></div></div></div>`;
}

// --------------------------------------------------------------- dashboard
// Everything that needs a decision, worst first. Each entry says what is wrong and offers the way to fix it.
function attention(o) {
  const out = [];
  const add = (level, ic, title, text = "", actions = "") => out.push({ level, ic, title, text, actions });
  const link = (href, label) => `<a class="btn btn-sm" href="${href}">${esc(label)}</a>`;
  if (!o.docker.ok) add("danger", "alert", "Docker is not reachable", `${esc(o.docker.error || "")} Make sure <code>/var/run/docker.sock</code> is mounted.`);
  const down = o.uptime?.down || [];
  if (down.length) add("danger", "radar", `${plural(down.length, "container")} down`, esc(down.join(", ")), link("#uptime", "Uptime"));
  (o.peers || []).filter((p) => p.enabled && (p.alert_active || p.ok === false)).forEach((p) => add("danger", "heart-pulse", `Peer ${esc(p.name)} is down`, esc(p.error || ""), link("#peers", "Peers")));
  o.remotes.filter((r) => r.enabled && r.health?.ok === false).forEach((r) => add("danger", "server", `Remote ${esc(r.name)} is unreachable`, esc(r.health.message || ""), link("#remotes", "Remotes")));
  const rt = o.restore_tests;
  (rt?.failing || []).forEach((t) => add("danger", "shield-alert", `The backup of ${esc(t.volume)} did not pass its restore test`, `${esc(t.error || "")}${t.remote ? ` (copy on ${esc(t.remote)})` : ""}`, link("#tests", "Restore tests")));
  (o.retries || []).forEach((r) => add("warn", "refresh", `${r.kind === "upload" ? "Upload" : r.kind === "stack" ? "Stack backup" : "Backup"} of ${esc(r.name)} failed`, `${esc(r.error || "")} <span class="nowrap">Next try ${r.due * 1000 > Date.now() ? esc(ago(r.due)) : "now"}.</span>`, link("#activity", "Activity")));
  // volumes of the same compose project belong together
  const groups = new Map();
  (o.coverage?.unprotected || []).forEach((v) => { const k = v.project ? `p:${v.project}` : `v:${v.volume}`; groups.set(k, [...(groups.get(k) || []), v]); });
  const open = [...groups.values()];
  open.slice(0, 6).forEach((vs) => {
    const v = vs[0];
    if (vs.length > 1) add("warn", "layers", `${esc(v.project)}: ${vs.length} volumes without a backup schedule`, esc(vs.map((x) => x.volume).join(", ")), `<button class="btn btn-sm" data-action="protectStack" data-project="${esc(v.project)}">Protect</button><button class="btn btn-sm btn-ghost" data-action="ignore" data-vol="${esc(vs.map((x) => x.volume).join(","))}">Ignore</button>`);
    else add("warn", v.engine ? "database" : "box", `${esc(v.volume)} has no backup schedule`, `Used by ${esc(v.containers.join(", "))}${v.engine ? ` (${esc(ENGINES[v.engine] || v.engine)})` : ""}`, `<button class="btn btn-sm" data-action="protect" data-vol="${esc(v.volume)}">Protect</button><button class="btn btn-sm btn-ghost" data-action="ignore" data-vol="${esc(v.volume)}">Ignore</button>`);
  });
  if (open.length > 6) add("warn", "box", `${open.length - 6} more without a backup schedule`, "", link("#schedules", "Show all"));
  (o.security || []).forEach((w) => add("warn", "shield-alert", esc(w)));
  if (!o.remotes.length) add("info", "cloud-upload", "Backups exist on this server only", "If the server is lost, they are lost too. Add an S3, SFTP or FTP remote for a second copy.", link("#remotes", "Add remote"));
  if (rt && !rt.enabled && o.backups.count) add("info", "shield-check", "Backups are not tested automatically", "Restore tests regularly prove that your backups can be read and unpacked.", `<button class="btn btn-sm" data-action="testsOn">Turn on</button>`);
  const rank = { danger: 0, warn: 1, info: 2 };
  return out.sort((a, b) => rank[a.level] - rank[b.level]);
}

function heroCard(o, items, nextRun) {
  const worst = items[0]?.level;
  const issues = items.filter((i) => i.level !== "info").length;
  const [cls, ic, title] = worst === "danger" ? ["danger", "shield-alert", `${plural(issues, "problem")} to look at`] : worst === "warn" ? ["warn", "shield-alert", `${plural(issues, "thing")} to look at`] : o.backups.count ? ["ok", "shield-check", "Your data is protected"] : ["info", "shield", "No backups yet"];
  const facts = [`${plural(o.volumes.protected, "volume")} backed up, ${o.volumes.scheduled} on a schedule`, nextRun ? `next backup ${ago(nextRun)}` : "no active schedule"];
  return `<div class="card hero hero-${cls} mb"><div class="hero-h"><span class="hero-ic">${icon(ic)}</span><div class="grow"><h2>${title}</h2><div class="muted">${esc(facts.join(" · "))}</div></div></div>
    ${items.length ? `<div class="todo">${items.map((i) => `<div class="todo-row ${i.level}">${icon(i.ic)}<div class="grow"><b>${i.title}</b>${i.text ? `<div class="muted small">${i.text}</div>` : ""}</div>${i.actions ? `<div class="todo-act">${i.actions}</div>` : ""}</div>`).join("")}</div>` : ""}</div>`;
}

export const dashboard = {
  title: "Dashboard",
  actions: () => `<button class="btn" data-action="sync">${icon("refresh")} Sync remotes</button><button class="btn btn-primary" data-action="backup">${icon("plus")} Back up now</button>`,
  async render(el) {
    const seq = (this._seq = (this._seq || 0) + 1);
    const [o, sched, stacks] = await Promise.all([api.get("/api/overview"), api.get("/api/schedules"), api.get("/api/stacks").catch(() => ({ schedules: [] }))]);
    if (seq !== this._seq) return;
    state.overview = o;
    const running = o.tasks.filter((t) => ["running", "queued"].includes(t.status));
    const recent = o.tasks.filter((t) => !["running", "queued"].includes(t.status)).slice(0, 5);
    const upcoming = [...sched.map((s) => ({ ...s, label: s.volume, ic: "box" })), ...stacks.schedules.map((s) => ({ ...s, label: s.name, ic: "layers" }))].filter((s) => s.enabled && s.next_run).sort((a, b) => a.next_run - b.next_run).slice(0, 8);
    const remotesOk = o.remotes.filter((r) => r.enabled && r.health?.ok).length, remotesOn = o.remotes.filter((r) => r.enabled).length;
    const peers = o.peers || [], up = o.uptime || null, rt = o.restore_tests, fc = o.forecast;
    const proven = rt ? Object.keys(rt.proven).length : 0;
    el.innerHTML = `${heroCard(o, attention(o), o.next_run)}
      <div class="kpis kpis-4 mb">
        <a class="card stat" href="#volumes"><div class="label">${icon("hard-drive", "sm")} Backups</div><div class="value">${o.backups.count}</div><div class="sub">${esc(fmtBytes(o.backups.bytes))} on disk${o.disk.free != null ? `, ${esc(fmtBytes(o.disk.free))} free` : ""}</div>${fc ? `<div class="sub" title="Projected with the current schedules and retention${fc.unknown.length ? `; no size known yet for ${esc(fc.unknown.join(", "))}` : ""}">about ${esc(fmtBytes(fc.projected))} in ${fc.days} days${fc.unknown.length ? " or more" : ""}</div>` : ""}</a>
        <a class="card stat" href="#tests"><div class="label">${icon("shield-check", "sm")} Restore tested</div><div class="value">${proven} <span class="muted">/ ${rt ? rt.volumes : 0}</span></div><div class="sub">${rt?.last ? `last test ${esc(ago(rt.last.ts))}` : "never tested"}</div><div class="sub">${rt?.enabled ? `next ${esc(ago(rt.next_run))}` : "automatic tests are off"}</div></a>
        <a class="card stat" href="#remotes"><div class="label">${icon("server", "sm")} Remotes reachable</div><div class="value">${remotesOk} <span class="muted">/ ${remotesOn}</span></div><div class="sub">${!o.remotes.length ? "none configured" : o.sync.enabled ? `sync every ${o.sync.interval_minutes} min` : "sync is off"}</div></a>
        <a class="card stat" href="#settings/environment"><div class="label">${icon(o.encryption.configured ? "lock" : "unlock", "sm")} Encrypted</div><div class="value">${o.backups.encrypted} <span class="muted">/ ${o.backups.count}</span></div><div class="sub">${o.encryption.configured ? `key <span class="mono">${esc(o.encryption.fingerprint)}</span>` : "no key configured"}</div></a>
      </div>
      <div class="grid cols-2 mb">
        <div class="card"><div class="card-h"><h2>Tasks</h2>${running.length ? `<div class="actions"><span class="badge info">${running.length} running</span></div>` : ""}</div><div class="card-c">
          ${running.length || recent.length ? `<div class="stack">${running.map((t) => taskCard(t)).join("")}${recent.map((t) => taskCard(t)).join("")}</div>` : emptyState("No tasks yet. Start a backup to see its progress here.", "activity")}</div></div>
        <div class="card"><div class="card-h"><h2>Upcoming</h2><div class="actions"><a class="btn btn-sm btn-ghost" href="#schedules">Schedules ${icon("arrow-right", "sm")}</a></div></div><div class="card-c">
          ${upcoming.length ? `<div class="list">${upcoming.map((s) => `<div>${icon(s.ic, "sm")}<span class="grow ellipsis">${esc(s.label)}</span><span class="muted small hide-sm">${esc(s.interval_str)}</span><span class="nowrap" title="${esc(fmtTime(s.next_run))}">${esc(ago(s.next_run))}</span></div>`).join("")}</div>` : emptyState("No active schedules.", "calendar")}</div></div>
      </div>
      <div class="grid cols-2">
        <div class="card"><div class="card-h"><h2>Recent activity</h2><div class="actions"><a class="btn btn-sm btn-ghost" href="#activity">All ${icon("arrow-right", "sm")}</a></div></div><div class="card-c">${o.recent_events.length ? `<div class="events">${o.recent_events.map(eventRow).join("")}</div>` : emptyState("Nothing happened yet.", "activity")}</div></div>
        <div class="stack gap-lg">
          <div class="card"><div class="card-h"><h2>Storage, last 30 days</h2><div class="actions muted small">${esc(fmtBytes(o.backups.bytes))}</div></div><div class="card-c">${sparkline(o.storage_history)}</div></div>
          ${o.remotes.length ? `<div class="card"><div class="card-h"><h2>Remotes</h2><div class="actions"><a class="btn btn-sm btn-ghost" href="#remotes">Manage ${icon("arrow-right", "sm")}</a></div></div><div class="card-c"><div class="pills">${o.remotes.map((r) => remoteBadge(r)).join("")}</div>${o.sync.enabled ? `<div class="help mt">Next sync ${esc(ago(o.sync.next_run))}</div>` : ""}</div></div>` : ""}
          ${up ? `<div class="card"><div class="card-h"><h2>Uptime</h2><div class="actions"><a class="btn btn-sm btn-ghost" href="#uptime">Details ${icon("arrow-right", "sm")}</a></div></div><div class="card-c"><div class="flex flex-wrap"><span class="badge ${up.down.length ? "danger" : "ok"}">${icon(up.down.length ? "x" : "check", "sm")} ${up.down.length ? `${up.down.length} down` : "all up"}</span><span class="muted small">${up.monitored} of ${plural(up.total, "container")} monitored, ${plural(up.incidents_24h, "incident")} in 24 h</span></div></div></div>` : ""}
          ${peers.length ? `<div class="card"><div class="card-h"><h2>Peers</h2><div class="actions"><a class="btn btn-sm btn-ghost" href="#peers">Manage ${icon("arrow-right", "sm")}</a></div></div><div class="card-c"><div class="pills">${peers.map((p) => `<span class="badge ${!p.enabled ? "outline" : p.alert_active || p.ok === false ? "danger" : p.ok ? (p.problems.length ? "warn" : "ok") : ""}" title="${esc(p.error || p.problems.join("; ") || (p.checked_at ? "checked " + ago(p.checked_at) : "not checked yet"))}">${icon(p.alert_active || p.ok === false ? "x" : p.ok ? (p.problems.length ? "alert" : "check") : "clock", "sm")} ${esc(p.name)}</span>`).join("")}</div></div></div>` : ""}
        </div>
      </div>`;
    applyWidths(el);
    $$(".card [data-task]", el).forEach((c) => c.addEventListener("click", () => taskLogModal(c.dataset.task)));
    bind(el, coverageActions(() => this.render(el)));
  },
  onAction: { backup: () => backupDialog(), sync: async (btn) => busy(btn, async () => { const r = await api.post("/api/remotes/sync", {}); taskLogModal(r.task.id); }).catch((e) => toast(e.message, "error")) },
};

// "Protect", "Ignore" and "Turn on" work the same on the dashboard and the schedules page.
function coverageActions(rerender) {
  const setIgnored = async (vols, ignored) => { for (const v of vols) await api.post("/api/coverage/ignore", { volume: v, ignored }); };
  return {
    protect: (b) => scheduleDialog(b.dataset.vol).then((ch) => ch && rerender()),
    protectStack: (b) => stackDialog({ project: b.dataset.project }).then((ch) => ch && rerender()),
    ignore: async (b) => {
      const vols = b.dataset.vol.split(",");
      const what = vols.length > 1 ? `<b>${vols.length} volumes</b> (${esc(vols.join(", "))})` : `<b>${esc(vols[0])}</b>`;
      if (!(await confirmDialog({ title: "No backup needed?", text: `Dockbare will stop reminding you about ${what}. You can change this on the Schedules page.`, confirmLabel: "Ignore" }))) return;
      try { await setIgnored(vols, true); rerender(); } catch (e) { toast(e.message, "error"); }
    },
    unignore: async (b) => { try { await setIgnored([b.dataset.vol], false); rerender(); } catch (e) { toast(e.message, "error"); } },
    testsOn: async (b) => busy(b, async () => { const r = await api.put("/api/restore-tests", { enabled: true }); toast(`Restore tests are on. First run ${ago(r.next_run)}.`, "success"); rerender(); }).catch((e) => toast(e.message, "error")),
  };
}

// ----------------------------------------------------------------- volumes
export const volumes = {
  title: "Volumes",
  actions: () => `<button class="btn" data-action="upload">${icon("upload")} Upload file</button><button class="btn btn-primary" data-action="backup">${icon("plus")} Back up now</button>`,
  async render(el) {
    const seq = (this._seq = (this._seq || 0) + 1);
    const [vols, backups] = await Promise.all([api.get("/api/volumes"), api.get("/api/backups"), loadRemotes()]);
    state.volumes = vols; state.backups = backups;
    const byVol = {}; backups.forEach((b) => (byVol[b.volume] ||= []).push(b));
    const q = state.volSearch.toLowerCase();
    const anonCount = vols.filter((v) => isAnon(v.name)).length;
    vols.sort((a, b) => (isAnon(a.name) - isAnon(b.name)) || ((b.backup_count > 0) - (a.backup_count > 0)) || ((b.containers.length > 0) - (a.containers.length > 0)) || a.name.localeCompare(b.name));
    const filtered = vols.filter((v) => (state.showAnon || !isAnon(v.name) || v.backup_count || v.schedule) && (!q || v.name.toLowerCase().includes(q) || v.containers.some((c) => c.name.toLowerCase().includes(q))) &&
      (state.volFilter === "" || (state.volFilter === "protected" && v.backup_count) || (state.volFilter === "unprotected" && !v.backup_count) || (state.volFilter === "scheduled" && (v.schedule || v.stack)) || (state.volFilter === "unscheduled" && !v.schedule && !v.stack && !v.missing) || (state.volFilter === "missing" && v.missing)));
    if (seq !== this._seq) return;
    el.innerHTML = `
      <div class="flex flex-wrap mb">
        <div class="search grow">${icon("search", "sm")}<input type="search" placeholder="Search volumes or containers…" value="${esc(state.volSearch)}" data-action="search" data-on="input"></div>
        <div class="seg">${[["", "All"], ["protected", "Backed up"], ["unprotected", "No backup"], ["scheduled", "Scheduled"], ["unscheduled", "No schedule"], ["missing", "Volume gone"]].map(([k, l]) => `<button class="${state.volFilter === k ? "active" : ""}" data-action="filter" data-v="${k}">${l}</button>`).join("")}</div>
        <span class="muted small nowrap">${filtered.length} of ${vols.length - (state.showAnon ? 0 : anonCount)}</span>
      </div>
      ${anonCount ? `<div class="flex mb small muted"><label class="check"><input type="checkbox" data-action="anon" ${state.showAnon ? "checked" : ""}> Show ${plural(anonCount, "unnamed volume")} that Docker created on its own</label></div>` : ""}
      ${filtered.length ? filtered.map((v) => volCard(v, byVol[v.name] || [])).join("") : emptyState(vols.length ? "No volumes match." : "No Docker volumes found.", "box")}`;
    applyWidths(el);
    $$(".vol-h", el).forEach((h) => h.addEventListener("keydown", (e) => { if (e.target === h && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); h.click(); } }));
    bind(el, {
      search: (i) => { state.volSearch = i.value; clearTimeout(this._t); this._t = setTimeout(() => keepFocus(el, () => this.render(el)), 200); },
      filter: (b) => { state.volFilter = b.dataset.v; this.render(el); },
      anon: (i) => { state.showAnon = i.checked; this.render(el); },
      toggle: (h, e) => { if (e.target.closest(".act")) return; const n = h.dataset.vol; state.expanded.has(n) ? state.expanded.delete(n) : state.expanded.add(n); this.render(el); },
      backupVol: (b) => backupDialog([b.dataset.vol]),
      measure: async (a) => { const box = $(`[data-usage="${CSS.escape(a.dataset.vol)}"]`, el); box.innerHTML = `· ${icon("loader", "spin sm")} measuring…`; try { const r = await api.get(`/api/volumes/estimate?volumes=${encodeURIComponent(a.dataset.vol)}`); const it = r.items[0]; box.innerHTML = it.bytes == null ? "· size unknown" : `· ${esc(fmtBytes(it.bytes))} of data on the volume → about ${esc(fmtBytes(it.estimated))} per backup`; } catch (e) { box.innerHTML = `· ${esc(e.message)}`; } },
      prune: (b) => pruneDialog(b.dataset.vol),
      uploadVol: (b) => uploadDialog(b.dataset.vol),
      schedule: (b) => scheduleDialog(b.dataset.vol).then(() => this.render(el)),
      restore: (b) => restoreDialog(findBackup(b.dataset.path)),
      verify: async (b) => { try { const r = await api.post("/api/backups/verify", { path: b.dataset.path }); taskLogModal(r.task.id); } catch (e) { toast(e.message, "error"); } },
      push: (b) => pushDialog(findBackup(b.dataset.path)),
      events: (b) => backupEventsDialog(findBackup(b.dataset.path)),
      download: (b) => { const bk = findBackup(b.dataset.path); if (!bk.encrypted) return (location.href = downloadUrl(bk.path)); const m = modal({ title: "Download", body: `<p>This backup is encrypted. Download it as stored, or let Dockbare decrypt it on the fly.</p>`, footer: `<a class="btn" href="${downloadUrl(bk.path)}" data-close>${icon("lock")} Encrypted (.enc)</a><a class="btn btn-primary" href="${downloadUrl(bk.path, true)}" data-close>${icon("unlock")} Decrypted (.tar.gz)</a>` }); },
      del: async (b) => {
        const bk = findBackup(b.dataset.path);
        const synced = Object.values(bk.uploads || {}).some((u) => u.status === "synced");
        const ok = await confirmDialog({ title: "Delete backup", text: `Delete the backup of <b>${esc(bk.volume)}</b> from ${esc(fmtTime(bk.created_at))}? This cannot be undone.${bk.meta?.set ? ` It is part of a backup of the stack <b>${esc(bk.meta.stack)}</b>, which can then no longer be restored completely.` : ""}`, confirmLabel: "Delete", danger: true, extra: synced ? `<label class="check mt"><input type="checkbox" name="delete_remote"> Also delete the copies on remotes</label>` : "" });
        if (!ok) return;
        try { await api.del("/api/backups", { path: bk.path, delete_remote: !!ok.delete_remote }); toast("Backup deleted", "success"); this.render(el); } catch (e) { toast(e.message, "error"); }
      },
      task: (b) => taskLogModal(b.dataset.task),
    });
    function findBackup(p) { return state.backups.find((b) => b.path === p); }
  },
  onAction: { backup: () => backupDialog(), upload: () => uploadDialog() },
};

function volCard(v, backups) {
  const open = state.expanded.has(v.name);
  const last = v.last_backup;
  const ctr = v.containers.map((c) => `<span class="ctr" title="${esc(c.image || "")}${c.project ? " · project " + esc(c.project) : ""}"><span class="dot ${c.status === "running" ? "ok" : "off"}"></span>${esc(c.name)}</span>`).join(" ");
  const s = v.schedule;
  const real = backups.filter((b) => b.source !== "safety"), copies = backups.length - real.length;
  return `<div class="vol ${v.missing ? "missing" : ""}">
    <div class="vol-h" data-action="toggle" data-vol="${esc(v.name)}" role="button" tabindex="0" aria-expanded="${open}">
      <div class="name">${icon(open ? "chevron-down" : "chevron-right", "sm")}<span class="ellipsis" title="${esc(v.name)}">${esc(v.name)}</span>${v.engine ? `<span class="badge">${esc(ENGINES[v.engine] || v.engine)}</span>` : ""}${v.missing ? `<span class="badge warn">volume gone</span>` : ""}${v.active_task ? `<span class="badge info">${icon("loader", "spin")} ${esc(v.active_task.kind)}</span>` : ""}</div>
      <div><div class="cell-label">Containers</div>${ctr || `<span class="muted small">no container</span>`}</div>
      <div><div class="cell-label">Schedule</div>${s ? `<span class="badge ${s.enabled ? "ok" : "outline"}">${icon(s.enabled ? "calendar" : "pause", "sm")} ${esc(s.interval_str)}</span>` : v.stack ? `<span class="badge ${v.stack.enabled ? "ok" : "outline"}" title="${esc(v.stack.interval_str)}">${icon("layers", "sm")} stack ${esc(v.stack.name)}</span>` : `<span class="muted small">no schedule</span>`}</div>
      <div><div class="cell-label">Last backup</div>${last ? `<div>${timeEl(last.created_at)} ${last.encrypted ? icon("lock", "sm") : ""}</div><div class="sub">${plural(v.backup_count, "backup")}, ${esc(fmtBytes(v.backup_bytes))}</div>` : `<span class="muted small">no backup yet</span>`}</div>
      <div class="act flex gap-2">${v.missing ? "" : `<button class="btn btn-sm" data-action="backupVol" data-vol="${esc(v.name)}" title="Back up now">${icon("play")} Back up</button>`}${v.stack ? `<a class="btn btn-sm btn-ghost btn-icon" href="#stacks" title="Open the stack" aria-label="Open the stack">${icon("layers")}</a>` : v.missing && !s ? "" : `<button class="btn btn-sm btn-ghost btn-icon" data-action="schedule" data-vol="${esc(v.name)}" title="${s ? "Edit schedule" : "Add schedule"}" aria-label="${s ? "Edit schedule" : "Add schedule"}">${icon("calendar")}</button>`}</div>
    </div>
    ${open ? `<div class="vol-b">
      <div class="vol-toolbar"><span class="muted small grow">${plural(real.length, "backup")}, ${esc(fmtBytes(real.reduce((a, b) => a + b.stored, 0)))}${copies ? `, plus ${plural(copies, "safety copy", "safety copies")}` : ""} <span data-usage="${esc(v.name)}" class="muted">· <a href="#" data-action="measure" data-vol="${esc(v.name)}">measure volume size</a></span></span>
        <button class="btn btn-sm" data-action="uploadVol" data-vol="${esc(v.name)}">${icon("upload")} Upload file</button>
        ${real.length > 1 ? `<button class="btn btn-sm" data-action="prune" data-vol="${esc(v.name)}">${icon("scissors")} Prune</button>` : ""}</div>
      ${backups.length ? `<div class="table-wrap"><table class="cards-sm"><thead><tr><th>Created</th><th>Size</th><th>Content</th><th>Remotes</th><th></th></tr></thead><tbody>
        ${backups.map(backupRow).join("")}</tbody></table></div>` : emptyState("No backups of this volume yet.", "hard-drive")}
    </div>` : ""}
  </div>`;
}

const SOURCES = { manual: "started by hand", schedule: "by schedule", upload: "uploaded file", recovery: "downloaded from a remote", found: "found on disk" };
function uploadBadge(r, u) {
  const [cls, ic, text] = { synced: ["ok", "check", "Uploaded"], failed: ["danger", "x", "Upload failed"], retrying: ["warn", "refresh", "Upload failed, trying again"], pruned: ["outline", "scissors", "Removed there by retention"] }[u?.status] || ["outline", "clock", "Not uploaded"];
  return `<span class="badge ${cls}" title="${esc(`${text}${u ? `, ${fmtTime(u.updated_at)}` : ""}${u?.error ? `: ${u.error}` : ""}`)}">${icon(ic, "sm")} ${esc(r.name)}</span>`;
}
function backupRow(b) {
  const path = esc(b.path), safety = b.source === "safety", v = b.meta?.verify;
  const btn = (action, ic, label, cls = "btn-ghost") => `<button class="btn btn-sm ${cls} btn-icon" data-action="${action}" data-path="${path}" title="${label}" aria-label="${label}">${icon(ic)}</button>`;
  return `<tr class="${safety ? "is-safety" : ""}">
    <td><div>${esc(fmtTime(b.created_at))}</div><div class="muted small">${safety ? "saved before a restore" : esc(SOURCES[b.source] || b.source || "")}${state.overview && b.meta?.hostname && b.meta.hostname !== state.overview.app.hostname ? ` on ${esc(b.meta.hostname)}` : ""}</div></td>
    <td data-label="Size"><span title="${esc(b.filename)}">${esc(fmtBytes(b.stored))}</span>${b.meta?.raw_bytes ? `<div class="muted small">of ${esc(fmtBytes(b.meta.raw_bytes))}</div>` : ""}</td>
    <td data-label="Content"><div class="pills">${b.meta?.kind === "dump" ? `<span class="badge">${icon("database")} dump</span>` : b.meta?.method === "sqlite" ? `<span class="badge">${icon("database")} SQLite copy</span>` : ""}${b.format === "incremental" ? `<span class="badge" title="Shares unchanged data with other backups of this volume">incremental</span>` : ""}${b.meta?.set ? `<span class="badge" title="Part of a stack backup">${icon("layers")} ${esc(b.meta.stack)}</span>` : ""}${b.encrypted ? `<span class="badge ok">${icon("lock")} encrypted</span>` : `<span class="badge warn">${icon("unlock")} plain</span>`}${v ? `<span class="badge ${v.ok ? "ok" : "danger"}" title="Checked ${esc(fmtTime(b.meta.verified_at))}">${icon(v.ok ? "shield-check" : "shield-alert")} ${v.ok ? "verified" : "damaged"}</span>` : ""}</div></td>
    <td data-label="Remotes"><div class="pills">${safety ? `<span class="muted small">this server only</span>` : state.remotes.filter((r) => r.enabled).map((r) => uploadBadge(r, b.uploads?.[r.id])).join("") || `<span class="muted small">this server only</span>`}</div></td>
    <td><div class="actions"><button class="btn btn-sm" data-action="restore" data-path="${path}">${icon("restore")} ${safety ? "Undo restore" : "Restore"}</button>${btn("verify", "shield-check", "Check integrity")}${safety ? "" : btn("push", "cloud-upload", "Upload to a remote")}${btn("download", "download", "Download")}${btn("events", "file-text", "History")}${btn("del", "trash", "Delete", "btn-danger-ghost")}</div></td></tr>`;
}

// --------------------------------------------------------------- schedules
export async function scheduleDialog(volume = null) {
  const [vols, list, stacks, settings] = await Promise.all([api.get("/api/volumes"), api.get("/api/schedules"), api.get("/api/stacks"), api.get("/api/settings"), loadRemotes()]);
  const existing = volume ? list.find((s) => s.volume === volume) : null;
  const inStack = (v) => stacks.schedules.find((s) => s.resolved.includes(v))?.name;
  if (volume && !existing && inStack(volume)) { location.hash = "#stacks"; toast(`${volume} is backed up with the stack ${inStack(volume)}`, "info"); return false; }
  const choices = sortVolumes(vols.filter((v) => !v.missing));
  const taken = (v) => (list.some((x) => x.volume === v) ? "already scheduled" : inStack(v) ? `part of stack ${inStack(v)}` : "");
  const s = existing || { mode: "daily", time: "03:00", weekdays: [0, 1, 2, 3, 4, 5, 6], interval_seconds: 86400, retention: "tiered", keep_last: 3, keep_daily: 7, keep_weekly: 4, keep_monthly: 6, keep_yearly: 0, keep_seconds: 0, keep_max: 0, remote_retention: null, method: "files", incremental: false, remotes: state.remotes.filter((r) => r.enabled).map((r) => r.id), encrypt: null, stop_containers: settings.general.stop_containers_default, notify: true, prune_remote: true, enabled: true };
  const engineOf = (v) => vols.find((x) => x.name === v)?.engine;
  const first = volume || choices.find((v) => !taken(v.name))?.name || "";
  if (!existing && !first) { toast("Every volume already has a schedule", "info"); return false; }
  const body = `
    ${existing ? `<input type="hidden" name="volume" value="${esc(volume)}">` : section("Volume", `<select name="volume" aria-label="Volume">${choices.map((v) => `<option value="${esc(v.name)}" ${v.name === first ? "selected" : ""} ${taken(v.name) ? "disabled" : ""}>${esc(v.name)}${taken(v.name) ? ` (${esc(taken(v.name))})` : ""}</option>`).join("")}</select>`)}
    ${section("When", whenFields(s, settings.env.timezone))}
    ${section("How", `<div data-methods>${methodChoices(s.method, engineOf(first))}</div>
      <div class="mt" data-when="method=files">${switchHtml("stop_containers", s.stop_containers, "Stop the app while copying")}</div>
      <div class="mt">${incrementalSwitch(s.incremental)}</div>`)}
    ${section("Keep", `${retentionFields("local_", policyOf(s))}<div class="mt-l">${remoteRetentionFields(s)}</div>`, "Applied after each run. The newest backup always stays.")}
    ${section("Upload to", `${remoteCheckList(s.remotes || [])}<label class="field mt">Encryption</label>${encryptSelect(s.encrypt, settings.encryption.configured, settings.general.encrypt_default)}`)}
    ${section("More", `<div class="stack">${switchHtml("notify", s.notify, "Send notifications")}${switchHtml("enabled", s.enabled, "Schedule is active")}</div>`)}`;
  return new Promise((resolve) => {
    const m = modal({ title: existing ? `Schedule for ${volume}` : "Add schedule", body, size: "wide", footer: `${existing ? `<button class="btn btn-danger-ghost left" data-action="delete">${icon("trash")} Remove</button>` : ""}<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-action="save">${icon("check")} Save</button>`, onClose: () => resolve(false) });
    const preview = retentionPreview(m.el, "local_", (f) => f.volume);
    const sync = liveForm(m.el, preview);
    $("select[name=volume]", m.el)?.addEventListener("change", (e) => {
      const cur = $("input[name=method]:checked", m.el)?.value, engine = engineOf(e.target.value);
      $("[data-methods]", m.el).innerHTML = methodChoices(cur === "dump" && !engine ? "files" : cur, engine);
      sync();
    });
    bind(m.el, {
      save: async (btn) => {
        const f = formValues(m.el);
        const payload = { volume: f.volume, ...readWhen(f), ...readKeep(f), method: f.method, incremental: f.incremental, remotes: f.remotes || [], encrypt: readEncrypt(f.encrypt), stop_containers: f.stop_containers, notify: f.notify, enabled: f.enabled };
        await busy(btn, async () => { existing ? await api.put(`/api/schedules/${encodeURIComponent(volume)}`, payload) : await api.post("/api/schedules", payload); toast("Schedule saved", "success"); resolve(true); m.close(); }).catch((e) => toast(e.message, "error"));
      },
      delete: async () => { if (!(await confirmDialog({ title: "Remove schedule", text: `Remove the schedule for <b>${esc(volume)}</b>? Existing backups are kept.`, confirmLabel: "Remove", danger: true }))) return; try { await api.del(`/api/schedules/${encodeURIComponent(volume)}`); toast("Schedule removed", "success"); resolve(true); m.close(); } catch (e) { toast(e.message, "error"); } },
    });
  });
}

// Cells shared by the schedule table and the stack cards.
export function scheduleBadges(s, settings) {
  const encOn = settings.encryption.configured, wants = s.encrypt === true || (s.encrypt == null && settings.general.encrypt_default);
  const enc = wants && encOn ? `<span class="badge ok" title="Encrypted">${icon("lock", "sm")} encrypted</span>`
    : wants ? `<span class="badge danger" title="DOCKBARE_ENCRYPTION_KEY is not set, so backups are written in plain text">${icon("unlock", "sm")} no key</span>`
    : `<span class="badge warn" title="Not encrypted">${icon("unlock", "sm")} plain</span>`;
  return `${s.method && s.method !== "files" ? `<span class="badge">${esc(METHODS[s.method])}</span>` : ""}${s.incremental ? `<span class="badge">incremental</span>` : ""}${enc}`;
}
export function retentionCell(s) {
  return `${esc(s.retention_str)}${s.remotes.length ? `<div class="muted">remotes: ${!s.prune_remote ? "never deleted" : s.remote_retention ? esc(s.remote_retention_str) : "same"}</div>` : ""}`;
}

export const schedules = {
  title: "Schedules",
  actions: () => `<button class="btn btn-primary" data-action="add">${icon("plus")} Add schedule</button>`,
  async render(el) {
    const seq = (this._seq = (this._seq || 0) + 1);
    const [list, settings, stacks, cov] = await Promise.all([api.get("/api/schedules"), api.get("/api/settings"), api.get("/api/stacks"), api.get("/api/coverage").catch(() => null), loadRemotes()]);
    state.schedules = list;
    if (seq !== this._seq) return;
    const noKey = !settings.encryption.configured && [...list, ...stacks.schedules].some((x) => x.encrypt === true || (x.encrypt == null && settings.general.encrypt_default));
    const open = cov?.unprotected || [], ignored = cov?.ignored || [];
    el.innerHTML = `${noKey ? `<div class="banner danger">${icon("unlock")}<div><b>No encryption key configured.</b> Schedules set to encrypt write plain backups until <code>DOCKBARE_ENCRYPTION_KEY</code> is set and the container restarted.</div></div>` : ""}
      ${open.length ? `<div class="card mb"><div class="card-h"><h2>In use, but without a schedule</h2><span class="badge warn">${open.length}</span></div><div class="todo">
        ${open.map((v) => `<div class="todo-row warn">${icon(v.engine ? "database" : "box")}<div class="grow"><b>${esc(v.volume)}</b><div class="muted small">${esc(v.containers.join(", "))}${v.engine ? ` · ${esc(ENGINES[v.engine] || v.engine)}` : ""}</div></div><div class="todo-act"><button class="btn btn-sm" data-action="protect" data-vol="${esc(v.volume)}">Protect</button><button class="btn btn-sm btn-ghost" data-action="ignore" data-vol="${esc(v.volume)}">Ignore</button></div></div>`).join("")}</div></div>` : ""}
      <div class="card"><div class="card-c tight">${list.length || stacks.schedules.length ? `<div class="table-wrap"><table class="cards-sm"><thead><tr><th>What</th><th>When</th><th>Keep</th><th>Remotes</th><th>Options</th><th>Next run</th><th></th></tr></thead><tbody>
      ${stacks.schedules.map((s) => `<tr><td><div class="flex">${icon("layers", "sm")} <b>${esc(s.name)}</b></div><div class="muted small">stack, ${plural(s.resolved.length, "volume")}</div></td>${this.cells(s, settings)}
        <td><div class="actions"><a class="btn btn-sm btn-ghost" href="#stacks">Open ${icon("arrow-right", "sm")}</a></div></td></tr>`).join("")}
      ${list.map((s) => `<tr><td><div class="flex">${icon("box", "sm")} <b>${esc(s.volume)}</b></div></td>${this.cells(s, settings)}
        <td><div class="actions">
          <button class="btn btn-sm btn-ghost btn-icon" data-action="run" data-vol="${esc(s.volume)}" title="Run now" aria-label="Run ${esc(s.volume)} now">${icon("play")}</button>
          <button class="btn btn-sm btn-ghost btn-icon" data-action="toggle" data-vol="${esc(s.volume)}" data-en="${s.enabled ? 0 : 1}" title="${s.enabled ? "Pause" : "Resume"}" aria-label="${s.enabled ? "Pause" : "Resume"} ${esc(s.volume)}">${icon(s.enabled ? "pause" : "refresh")}</button>
          <button class="btn btn-sm btn-ghost btn-icon" data-action="edit" data-vol="${esc(s.volume)}" title="Edit" aria-label="Edit ${esc(s.volume)}">${icon("pencil")}</button>
        </div></td></tr>`).join("")}</tbody></table></div>` : emptyState("No schedules yet. Add one to back up a volume automatically.", "calendar")}</div></div>
      ${ignored.length ? `<details class="card mt-l fold"><summary>${plural(ignored.length, "volume")} you marked as not needing a backup</summary><div class="card-c"><div class="list">${ignored.map((v) => `<div>${icon("box", "sm")}<span class="grow ellipsis">${esc(v.volume)}</span><button class="btn btn-sm" data-action="unignore" data-vol="${esc(v.volume)}">Remind me again</button></div>`).join("")}</div></div></details>` : ""}`;
    bind(el, {
      ...coverageActions(() => this.render(el)),
      edit: (b) => scheduleDialog(b.dataset.vol).then((ch) => ch && this.render(el)),
      toggle: async (b) => { try { await api.post(`/api/schedules/${encodeURIComponent(b.dataset.vol)}/toggle`, { enabled: b.dataset.en === "1" }); this.render(el); } catch (e) { toast(e.message, "error"); } },
      run: async (b) => { try { await api.post(`/api/schedules/${encodeURIComponent(b.dataset.vol)}/run`, {}); toast(`Backup of ${b.dataset.vol} started`, "success"); } catch (e) { toast(e.message, "error"); } },
    });
  },
  cells(s, settings) {
    return `<td data-label="When">${s.enabled ? esc(s.interval_str) : `<span class="badge outline">${icon("pause", "sm")} paused</span> <span class="muted">${esc(s.interval_str)}</span>`}</td>
      <td data-label="Keep" class="small">${retentionCell(s)}</td>
      <td data-label="Remotes"><div class="pills">${s.remotes.length ? s.remotes.map((id) => `<span class="badge">${esc(remoteName(id))}</span>`).join("") : `<span class="muted small">this server only</span>`}</div></td>
      <td data-label="Options"><div class="pills">${scheduleBadges(s, settings)}</div></td>
      <td data-label="Next run">${s.enabled && s.next_run ? `<div class="nowrap">${esc(ago(s.next_run))}</div><div class="muted small">${esc(fmtTime(s.next_run))}</div>` : `<span class="muted">none</span>`}</td>`;
  },
  onAction: { add: (btn, ctx) => scheduleDialog().then((ch) => ch && ctx.refresh()) },
};
