// Stacks page: back up and restore all volumes of an application together.
import { $, esc, icon, api, toast, modal, confirmDialog, taskLogModal, fmtBytes, fmtTime, ago, bind, formValues, busy, switchHtml, emptyState } from "./ui.js";
import { state, loadRemotes, sortVolumes, isAnon, ENGINES, METHODS, plural, remoteName, segHtml, liveForm, section, remoteCheckList, encryptSelect, readEncrypt, incrementalSwitch, whenFields, readWhen, retentionFields, remoteRetentionFields, readKeep, policyOf, restoreSteps } from "./forms.js";
import { scheduleBadges, retentionCell } from "./pages.js";

export async function stackDialog({ name = null, project = null } = {}) {
  const [data, vols, own, settings] = await Promise.all([api.get("/api/stacks"), api.get("/api/volumes"), api.get("/api/schedules"), api.get("/api/settings"), loadRemotes()]);
  const existing = name ? data.schedules.find((s) => s.name === name) : null;
  const used = (v) => data.schedules.find((s) => s.name !== name && s.resolved.includes(v))?.name;
  const free = data.projects.filter((p) => p.volumes.length && !p.volumes.some(used));
  const s = existing || { project: project || free[0]?.name || "", volumes: free.length || project ? null : [], methods: {}, mode: "daily", time: "03:00", weekdays: [0, 1, 2, 3, 4, 5, 6], interval_seconds: 86400, retention: "tiered", keep_last: 3, keep_daily: 7, keep_weekly: 4, keep_monthly: 6, keep_yearly: 0, remote_retention: null, incremental: false, remotes: state.remotes.filter((r) => r.enabled).map((r) => r.id), encrypt: null, stop_containers: true, notify: true, prune_remote: true, enabled: true };
  const all = sortVolumes(vols.filter((v) => !v.missing && !isAnon(v.name)));
  const engine = (v) => all.find((x) => x.name === v)?.engine;
  const projects = existing?.project && !free.some((p) => p.name === existing.project) ? [data.projects.find((p) => p.name === existing.project) || { name: existing.project, volumes: existing.resolved, containers: [] }, ...free] : free;
  const mode = s.volumes === null ? "project" : "list";
  const methodSelect = (v) => { const cur = s.methods[v] || "files"; return `<select name="m:${esc(v)}" aria-label="Method for ${esc(v)}">${Object.entries(METHODS).filter(([k]) => k !== "dump" || engine(v) || cur === "dump").map(([k, l]) => `<option value="${k}" ${k === cur ? "selected" : ""}>${l}</option>`).join("")}</select>`; };
  const volumeRow = (v, box) => `<div class="pick-row"><${box ? "label class=\"check grow\"" : "div class=\"grow flex\""}>${box ? `<input type="checkbox" name="volumes" data-multi="1" value="${esc(v)}" ${(s.volumes || []).includes(v) ? "checked" : ""} ${used(v) ? "disabled" : ""}>` : icon(engine(v) ? "database" : "box", "sm")} <span class="ellipsis">${esc(v)}</span>${engine(v) ? ` <span class="badge">${esc(ENGINES[engine(v)])}</span>` : ""}${used(v) ? ` <span class="muted small">in stack ${esc(used(v))}</span>` : ""}</${box ? "label" : "div"}>${used(v) ? "" : methodSelect(v)}</div>`;
  const body = `
    ${section("What", `${existing ? "" : `<label class="field">Name</label><input type="text" name="name" value="${esc(s.project)}" placeholder="shop" class="mb">`}
      ${segHtml("scope", mode, [["project", "Compose project"], ["list", "Chosen volumes"]], "mb")}
      <div data-when="scope=project">${projects.length ? `<select name="project" aria-label="Compose project">${projects.map((p) => `<option value="${esc(p.name)}" ${p.name === s.project ? "selected" : ""}>${esc(p.name)} (${plural(p.volumes.length, "volume")})</option>`).join("")}</select><div class="help">Volumes added to the project later are included automatically.</div>` : `<div class="help">No compose project with unscheduled volumes found.</div>`}</div>
      <div class="pick mt" data-vols></div>
      <div class="help">Database dump: the database keeps running while the rest of the stack is stopped.</div>
      <div data-conflict></div>`)}
    ${section("When", whenFields(s, settings.env.timezone))}
    ${section("How", `${switchHtml("stop_containers", s.stop_containers, "Stop the whole stack while copying")}<div class="help">All containers stop once, every volume is copied, then they start again in the right order. Without this, the volumes may not match each other.</div><div class="mt">${incrementalSwitch(s.incremental)}</div>`)}
    ${section("Keep", `${retentionFields("local_", policyOf(s))}<div class="mt-l">${remoteRetentionFields(s)}</div>`, "Counts complete stack backups. The newest complete one always stays.")}
    ${section("Upload to", `${remoteCheckList(s.remotes)}<label class="field mt">Encryption</label>${encryptSelect(s.encrypt, settings.encryption.configured, settings.general.encrypt_default)}`)}
    ${section("More", `<div class="stack">${switchHtml("notify", s.notify, "Send notifications")}${switchHtml("enabled", s.enabled, "Schedule is active")}</div>`)}`;
  return new Promise((resolve) => {
    const m = modal({ title: existing ? `Stack ${name}` : "Back up a stack", body, size: "wide", footer: `${existing ? `<button class="btn btn-danger-ghost left" data-action="delete">${icon("trash")} Remove</button>` : ""}<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-action="save">${icon("check")} Save</button>`, onClose: () => resolve(false) });
    const box = $("[data-vols]", m.el), nameInput = $("input[name=name]", m.el);
    let shown = "", autoName = s.project;
    const chosen = (f) => (f.scope === "project" ? projects.find((p) => p.name === f.project)?.volumes || [] : f.volumes || []);
    const update = (f) => {
      const key = f.scope === "project" ? `p:${f.project}` : "list";
      if (key !== shown) {
        shown = key;
        box.innerHTML = f.scope === "project" ? chosen(f).map((v) => volumeRow(v, false)).join("") : all.map((v) => volumeRow(v.name, true)).join("");
        if (nameInput && f.scope === "project" && nameInput.value === autoName) nameInput.value = autoName = f.project || "";
        f = formValues(m.el);
      }
      const clash = chosen(f).filter((v) => own.some((x) => x.volume === v));
      const c = $("[data-conflict]", m.el), text = clash.join(", ");
      if (c.dataset.for === text) return;
      c.dataset.for = text;
      c.innerHTML = clash.length ? `<div class="banner warn mt">${icon("alert")}<div>${plural(clash.length, "volume has its own schedule", "volumes have their own schedules")}: ${esc(text)}. One schedule per volume is enough.<label class="check mt-xs"><input type="checkbox" name="replace" checked> Replace it with this stack schedule</label></div></div>` : "";
    };
    liveForm(m.el, update);
    bind(m.el, {
      save: async (btn) => {
        const f = formValues(m.el), volumes = chosen(f);
        if (!volumes.length) return toast("Choose at least one volume", "warning");
        const payload = { ...readWhen(f), ...readKeep(f), project: f.scope === "project" ? f.project : null, volumes: f.scope === "project" ? null : volumes, methods: Object.fromEntries(volumes.map((v) => [v, f[`m:${v}`] || "files"])),
          incremental: f.incremental, remotes: f.remotes || [], encrypt: readEncrypt(f.encrypt), stop_containers: f.stop_containers, notify: f.notify, enabled: f.enabled, replace_schedules: !!f.replace };
        await busy(btn, async () => { existing ? await api.put(`/api/stacks/${encodeURIComponent(name)}`, payload) : await api.post("/api/stacks", { ...payload, name: f.name.trim() }); toast("Stack schedule saved", "success"); resolve(true); m.close(); }).catch((e) => toast(e.message, "error"));
      },
      delete: async () => { if (!(await confirmDialog({ title: "Remove stack schedule", text: `Remove the schedule for the stack <b>${esc(name)}</b>? Existing backups are kept.`, confirmLabel: "Remove", danger: true }))) return; try { await api.del(`/api/stacks/${encodeURIComponent(name)}`); toast("Stack schedule removed", "success"); resolve(true); m.close(); } catch (e) { toast(e.message, "error"); } },
    });
  });
}

async function restoreStackDialog(set) {
  const [vols, settings] = await Promise.all([api.get("/api/volumes"), api.get("/api/settings")]);
  const exists = (v) => vols.some((x) => x.name === v && !x.missing);
  const absent = set.members.filter((b) => !exists(b.volume)).length;
  const body = `
    <dl class="kv mb"><dt>Stack</dt><dd><b>${esc(set.stack)}</b></dd><dt>Created</dt><dd>${esc(fmtTime(set.created_at))} <span class="muted">(${esc(ago(set.created_at))})</span></dd></dl>
    ${set.missing.length ? `<div class="banner warn">${icon("alert")}<div>This backup is incomplete. Missing: ${esc(set.missing.join(", "))}.</div></div>` : ""}
    <div class="form-group"><label class="field">Volumes</label><div class="check-list">${set.members.map((b) => `<label class="check"><input type="checkbox" name="volumes" data-multi="1" value="${esc(b.volume)}" checked> <span class="ellipsis">${esc(b.volume)}</span>${b.meta?.kind === "dump" ? `<span class="badge">dump</span>` : ""}${exists(b.volume) ? "" : `<span class="badge warn">will be created</span>`}<span class="muted small vsize">${esc(fmtBytes(b.meta?.raw_bytes || b.size))}</span></label>`).join("")}</div></div>
    ${restoreSteps(settings.general.safety_keep_days)}`;
  const m = modal({ title: "Restore stack", body, footer: `<button class="btn" data-close>Cancel</button><button class="btn btn-primary" data-action="go">${icon("restore")} Restore</button>` });
  liveForm(m.el);
  bind(m.el, {
    go: async (btn) => {
      const f = formValues(m.el);
      if (!f.volumes?.length) return toast("Choose at least one volume", "warning");
      if (!f.safety && !f.sure) return toast("Confirm that the current data may be deleted for good", "warning");
      await busy(btn, async () => {
        const r = await api.post("/api/stacks/restore", { set: set.id, volumes: f.volumes, safety: f.safety, create: absent > 0 });
        m.close(); taskLogModal(r.task.id);
      }).catch((e) => toast(e.message, "error"));
    },
  });
}

function stackCard(s, sets, settings) {
  const mine = sets.filter((x) => x.stack === s.name), last = mine[0], name = esc(s.name);
  return `<div class="card"><div class="card-h"><h2 class="ellipsis">${icon("layers", "sm")} ${name}</h2>${s.enabled ? "" : `<span class="badge outline">${icon("pause")} paused</span>`}<div class="actions"><button class="btn btn-sm" data-action="run" data-name="${name}">${icon("play")} Back up</button></div></div>
    <div class="card-c"><div class="pills mb">${s.resolved.map((v) => `<span class="badge outline">${icon(s.methods[v] === "dump" ? "database" : "box")} ${esc(v)}${s.methods[v] ? ` (${esc(METHODS[s.methods[v]].toLowerCase())})` : ""}</span>`).join("") || `<span class="muted small">No volumes at the moment</span>`}</div>
      <dl class="kv"><dt>When</dt><dd>${esc(s.interval_str)}${s.enabled && s.next_run ? ` <span class="muted">next ${esc(ago(s.next_run))}</span>` : ""}</dd><dt>Keep</dt><dd>${retentionCell(s)}</dd><dt>Remotes</dt><dd>${s.remotes.length ? esc(s.remotes.map(remoteName).join(", ")) : `<span class="muted">this server only</span>`}</dd><dt>Last backup</dt><dd>${last ? `<span title="${esc(fmtTime(last.created_at))}">${esc(ago(last.created_at))}</span>, ${plural(mine.length, "backup")} stored` : `<span class="muted">none yet</span>`}</dd></dl>
      <div class="flex flex-wrap mt"><div class="pills grow">${scheduleBadges(s, settings)}</div><button class="btn btn-sm btn-ghost" data-action="toggle" data-name="${name}" data-en="${s.enabled ? 0 : 1}">${icon(s.enabled ? "pause" : "refresh")} ${s.enabled ? "Pause" : "Resume"}</button><button class="btn btn-sm btn-ghost" data-action="edit" data-name="${name}">${icon("pencil")} Edit</button></div></div></div>`;
}

export const stacks = {
  title: "Stacks",
  actions: () => `<button class="btn btn-primary" data-action="add">${icon("plus")} Back up a stack</button>`,
  async render(el) {
    const seq = (this._seq = (this._seq || 0) + 1);
    const [d, settings] = await Promise.all([api.get("/api/stacks"), api.get("/api/settings"), loadRemotes()]);
    if (seq !== this._seq) return;
    const covered = new Set(d.schedules.flatMap((s) => s.resolved));
    const open = d.projects.filter((p) => p.volumes.length && !p.volumes.some((v) => covered.has(v)));
    el.innerHTML = `
      <p class="lead">A stack backup copies all volumes of an application at the same moment, so database and files fit together when you restore them.</p>
      ${d.schedules.length ? `<div class="grid cols-2 mb-l">${d.schedules.map((s) => stackCard(s, d.sets, settings)).join("")}</div>` : ""}
      ${open.length ? `<div class="card mb-l"><div class="card-h"><h2>Compose projects on this server</h2></div><div class="todo">${open.map((p) => `<div class="todo-row">${icon("layers")}<div class="grow"><b>${esc(p.name)}</b><div class="muted small">${plural(p.volumes.length, "volume")}, ${plural(p.containers.length, "container")}${Object.values(p.engines).length ? `, ${esc([...new Set(Object.values(p.engines))].map((e) => ENGINES[e] || e).join(", "))}` : ""}</div></div><div class="todo-act"><button class="btn btn-sm" data-action="project" data-name="${esc(p.name)}">Back up together</button></div></div>`).join("")}</div></div>` : ""}
      ${!open.length && !d.schedules.length ? `<div class="card mb-l">${emptyState("No compose project with named volumes found. You can still group volumes yourself.", "layers")}</div>` : ""}
      ${d.sets.length ? `<div class="card"><div class="card-h"><h2>Stack backups</h2></div><div class="table-wrap"><table class="cards-sm"><thead><tr><th>Created</th><th>Stack</th><th>Volumes</th><th>Size</th><th></th></tr></thead><tbody>
        ${d.sets.map((s) => `<tr><td><div>${esc(fmtTime(s.created_at))}</div><div class="muted small">${s.source === "schedule" ? "by schedule" : s.source === "recovery" ? "downloaded from a remote" : "started by hand"}</div></td><td data-label="Stack"><b>${esc(s.stack)}</b></td>
          <td data-label="Volumes"><span title="${esc(s.members.map((b) => b.volume).join(", "))}">${plural(s.members.length, "volume")}</span>${s.missing.length ? ` <span class="badge warn" title="Missing: ${esc(s.missing.join(", "))}">${icon("alert")} incomplete</span>` : ""}</td>
          <td data-label="Size">${esc(fmtBytes(s.size))}${s.encrypted ? ` ${icon("lock", "sm")}` : ""}</td>
          <td><div class="actions"><button class="btn btn-sm" data-action="restore" data-id="${esc(s.id)}">${icon("restore")} Restore</button><button class="btn btn-sm btn-danger-ghost btn-icon" data-action="del" data-id="${esc(s.id)}" title="Delete" aria-label="Delete">${icon("trash")}</button></div></td></tr>`).join("")}</tbody></table></div></div>` : ""}`;
    const again = (ch) => ch && this.render(el);
    bind(el, {
      project: (b) => stackDialog({ project: b.dataset.name }).then(again),
      edit: (b) => stackDialog({ name: b.dataset.name }).then(again),
      run: async (b) => { try { const r = await api.post(`/api/stacks/${encodeURIComponent(b.dataset.name)}/run`, {}); taskLogModal(r.task.id); } catch (e) { toast(e.message, "error"); } },
      toggle: async (b) => { try { await api.post(`/api/stacks/${encodeURIComponent(b.dataset.name)}/toggle`, { enabled: b.dataset.en === "1" }); this.render(el); } catch (e) { toast(e.message, "error"); } },
      restore: (b) => restoreStackDialog(d.sets.find((s) => s.id === b.dataset.id)),
      del: async (b) => {
        const s = d.sets.find((x) => x.id === b.dataset.id);
        const remote = s.members.some((x) => Object.values(x.uploads || {}).some((u) => u.status === "synced"));
        const ok = await confirmDialog({ title: "Delete stack backup", text: `Delete the backup of <b>${esc(s.stack)}</b> from ${esc(fmtTime(s.created_at))} with ${plural(s.members.length, "volume")}? This cannot be undone.`, confirmLabel: "Delete", danger: true, extra: remote ? `<label class="check mt"><input type="checkbox" name="delete_remote"> Also delete the copies on remotes</label>` : "" });
        if (!ok) return;
        try { await api.del("/api/stacks/sets", { set: s.id, delete_remote: !!ok.delete_remote }); toast("Stack backup deleted", "success"); this.render(el); } catch (e) { toast(e.message, "error"); }
      },
    });
  },
  onAction: { add: (btn, ctx) => stackDialog().then((ch) => ch && ctx.refresh()) },
};
