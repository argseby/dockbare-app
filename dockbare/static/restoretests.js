// Restore tests page: regular proof that backups can be read and unpacked.
import { esc, icon, api, toast, taskLogModal, fmtBytes, fmtTime, ago, bind, formValues, busy, switchHtml, emptyState } from "./ui.js";
import { plural, choice, liveForm } from "./forms.js";

const LONG = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

export const tests = {
  title: "Restore tests",
  actions: () => `<button class="btn btn-primary" data-action="run">${icon("play")} Test now</button>`,
  async render(el) {
    const seq = (this._seq = (this._seq || 0) + 1);
    const { summary: s, results } = await api.get("/api/restore-tests");
    if (seq !== this._seq) return;
    const failing = new Map(s.failing.map((f) => [f.volume, f]));
    const names = [...new Set([...failing.keys(), ...s.never, ...Object.keys(s.proven)])].sort((a, b) => (failing.has(b) - failing.has(a)) || ((s.proven[a] || 0) - (s.proven[b] || 0)) || a.localeCompare(b));
    const proven = Object.keys(s.proven).length;
    el.innerHTML = `
      <p class="lead">A backup is only worth something if it can be restored. Dockbare fetches backups from your remotes and checks them, without touching your apps.</p>
      <div class="grid cols-2 mb-l">
        <div class="card"><div class="card-h"><h2>Volumes</h2><div class="actions"><span class="muted small">${proven} of ${s.volumes} passed</span></div></div><div class="card-c">
          ${names.length ? `<div class="list">${names.map((v) => { const f = failing.get(v), ok = s.proven[v]; return `<div>${icon(f ? "circle-x" : ok ? "circle-check" : "clock", `sm ${f ? "c-danger" : ok ? "c-ok" : "c-muted"}`)}<span class="grow min0"><span class="ellipsis block">${esc(v)}</span><span class="muted small">${f ? esc(f.error || "failed") : ok ? `passed ${esc(ago(ok))}` : "not tested yet"}</span></span><button class="btn btn-sm btn-ghost" data-action="test" data-vol="${esc(v)}" ${s.running ? "disabled" : ""}>Test</button></div>`; }).join("")}</div>` : emptyState("No backups to test yet.", "shield-check")}</div></div>
        <div class="card"><div class="card-h"><h2>Automatic tests</h2><div class="actions">${switchHtml("enabled", s.enabled, s.enabled ? "On" : "Off", `data-action="enable"`)}</div></div><div class="card-c" data-settings>
          <div class="choices">${choice("depth", "verify", s.depth === "verify", "Read and check", "Reads the whole backup and compares every checksum.")}${choice("depth", "restore", s.depth === "restore", "Unpack as well", "Also restores into a temporary volume and compares the files. Needs free space for the largest volume.")}</div>
          <div class="form-row cols-3 mt"><div><label class="field">How often</label><select name="frequency">${["daily", "weekly", "monthly"].map((f) => `<option value="${f}" ${s.frequency === f ? "selected" : ""}>${f[0].toUpperCase()}${f.slice(1)}</option>`).join("")}</select></div>
            <div data-when="frequency=weekly"><label class="field">Day</label><select name="weekday">${LONG.map((d, i) => `<option value="${i}" ${s.weekday === i ? "selected" : ""}>${d}</option>`).join("")}</select></div>
            <div><label class="field">Time</label><input type="time" name="time" value="${esc(s.time)}"></div></div>
          <div class="form-group mt"><label class="field">Volumes per run</label><input type="number" name="per_run" min="1" max="50" value="${s.per_run}"><div class="help">Those not tested for the longest time come first.</div></div>
          <div class="flex flex-wrap"><button class="btn btn-primary" data-action="save">${icon("check")} Save</button><span class="muted small">${s.enabled && s.next_run ? `Next run ${esc(ago(s.next_run))}` : "Automatic tests are off"}</span></div></div></div>
      </div>
      <div class="card"><div class="card-h"><h2>Results</h2></div>${results.length ? `<div class="table-wrap"><table class="cards-sm"><thead><tr><th>Tested</th><th>Volume</th><th>Result</th><th>Copy</th><th>Checked</th></tr></thead><tbody>
        ${results.map((r) => `<tr><td class="nowrap">${esc(fmtTime(r.ts))}</td><td data-label="Volume"><b>${esc(r.volume)}</b>${r.backup_created_at ? `<div class="muted small">backup from ${esc(fmtTime(r.backup_created_at))}</div>` : ""}</td>
          <td data-label="Result">${r.ok ? `<span class="badge ok">${icon("check")} passed</span>` : `<span class="badge danger">${icon("x")} failed</span><div class="small c-danger">${esc(r.error || "")}</div>`}</td>
          <td data-label="Copy">${r.remote ? esc(r.remote) : `<span class="muted">this server</span>`}</td>
          <td data-label="Checked" class="small">${r.files != null ? plural(r.files, "file") : ""}${r.bytes ? `, ${esc(fmtBytes(r.bytes))}` : ""}<div class="muted">${r.depth === "restore" ? "unpacked" : "read"}${r.duration ? ` in ${r.duration.toFixed(1)} s` : ""}</div></td></tr>`).join("")}</tbody></table></div>` : emptyState("No tests yet. Choose Test now to check your backups.", "shield-check")}</div>`;
    liveForm(el.querySelector("[data-settings]"));
    const save = (data, text) => async () => { await api.put("/api/restore-tests", data); toast(text, "success"); this.render(el); };
    bind(el, {
      enable: (i) => save({ enabled: i.checked }, i.checked ? "Automatic tests are on" : "Automatic tests are off")().catch((e) => toast(e.message, "error")),
      save: (b) => { const f = formValues(el); return busy(b, save({ depth: f.depth, frequency: f.frequency, weekday: Number(f.weekday), time: f.time, per_run: f.per_run }, "Saved")).catch((e) => toast(e.message, "error")); },
      test: (b) => runTest([b.dataset.vol]),
    });
  },
  onAction: { run: () => runTest(null) },
};
async function runTest(volumes) {
  try { const r = await api.post("/api/restore-tests/run", volumes ? { volumes } : {}); taskLogModal(r.task.id); } catch (e) { toast(e.message, "error"); }
}
