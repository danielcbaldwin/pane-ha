// HA panel /pane-pair?code=…: approve a tablet's sign-in from a phone (admins only; HA does the login).
// The tablet shows a QR code that opens this page. Pick who the tablet signs in as (or make a new person), approve.
class PanePair extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.code = (new URLSearchParams(location.search).get("code") || "").toUpperCase();
    this.info = null; this.pick = null; this.error = ""; this.done = null; this.busy = false; this.loaded = false;
  }
  set hass(h) { const first = !this._hass; this._hass = h; if (first) this.load(); }
  set narrow(_) {} set route(_) {} set panel(_) {}

  async load() {
    if (!this.code) { this.render(); return; }
    try {
      this.info = await this._hass.callWS({ type: "pane/pair/info", code: this.code });
      this.pick = this.info.suggested || (this.info.users.find(u => !u.admin) || {}).id || "new";
      this.error = "";
    } catch (e) { this.info = null; this.error = e.message || String(e); }
    this.loaded = true; this.render();
  }

  async approve() {
    if (this.busy) return;
    const msg = { type: "pane/pair/approve", code: this.code };
    if (this.pick === "new") {
      const n = this.shadowRoot.getElementById("newname").value.trim();
      if (!n) { this.error = "Give the new person a name."; this.render(); return; }
      msg.new_user = n;
    } else msg.user_id = this.pick;
    this.busy = true; this.render();
    try { this.done = (await this._hass.callWS(msg)).user; this.error = ""; }
    catch (e) { this.error = e.message || String(e); }
    this.busy = false; this.render();
  }

  async deny() {
    try { await this._hass.callWS({ type: "pane/pair/deny", code: this.code }); } catch (_) {}
    this.done = false; this.render();
  }

  esc(s) { return String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

  render() {
    const i = this.info, e = this.esc.bind(this);
    let body;
    if (this.done) body = `<h1>All set</h1><p><b>${e(i.name)}</b> is now signed in as <b>${e(this.done)}</b>. You can close this page.</p>
      <p class="dim">To sign it out later, remove “Pane: ${e(i.name)}” from that person's long-lived tokens.</p>`;
    else if (this.done === false) body = `<h1>Not signed in</h1><p>The tablet wasn't signed in. You can close this page.</p>`;
    else if (!this.code || (!i && this.loaded)) body = `<h1>Sign in a tablet</h1>
      ${this.error ? `<p class="err">${e(this.error)}</p>` : `<p>Type the code shown on the tablet.</p>`}
      <input id="code" placeholder="Code" autocapitalize="characters" autocomplete="off" value="${e(this.code)}">
      <button id="go" class="primary">Continue</button>`;
    else if (!i) body = `<p class="dim">Loading…</p>`;
    else {
      const sel = this.pick, admin = (i.users.find(u => u.id === sel) || {}).admin;
      body = `<h1>Sign in ${e(i.name)}?</h1>
        <p class="dim">A ${e(i.device || "tablet")} is asking to sign in to Home Assistant. Pick who it should be.</p>
        <div class="list">
          ${i.users.map(u => `<label class="row ${u.id === sel ? "on" : ""}"><input type="radio" name="who" value="${e(u.id)}" ${u.id === sel ? "checked" : ""}>
            <span>${e(u.name)}${u.admin ? ` <span class="tag">admin</span>` : ""}${u.id === i.suggested ? ` <span class="tag good">suggested</span>` : ""}</span></label>`).join("")}
          <label class="row ${sel === "new" ? "on" : ""}"><input type="radio" name="who" value="new" ${sel === "new" ? "checked" : ""}><span>A new person</span></label>
          ${sel === "new" ? `<input id="newname" placeholder="Name, e.g. Kitchen Display" value="${e(i.name.replace(/\s*tablet$/i, "") + " Display")}">` : ""}
        </div>
        ${admin ? `<p class="warn">This person is an admin: the tablet could change anything in Home Assistant. A non-admin person is safer for a wall tablet.</p>` : ""}
        ${this.error ? `<p class="err">${e(this.error)}</p>` : ""}
        <button id="ok" class="primary" ${this.busy ? "disabled" : ""}>${this.busy ? "Signing in…" : "Sign in"}</button>
        <button id="no" class="plain">Don't sign it in</button>`;
    }
    this.shadowRoot.innerHTML = `<style>
      :host { display: block; min-height: 100vh; background: var(--primary-background-color); color: var(--primary-text-color);
        font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif); }
      .card { max-width: 480px; margin: 0 auto; padding: 32px 20px; }
      h1 { font-size: 26px; font-weight: 500; margin: 0 0 12px; }
      p { font-size: 16px; line-height: 1.5; margin: 0 0 16px; }
      .dim { color: var(--secondary-text-color); }
      .err { color: var(--error-color, #db4437); } .warn { color: var(--warning-color, #ffa600); }
      .list { display: flex; flex-direction: column; gap: 8px; margin: 8px 0 16px; }
      .row { display: flex; align-items: center; gap: 12px; padding: 14px 16px; border-radius: 12px; font-size: 17px;
        background: var(--card-background-color); border: 2px solid transparent; cursor: pointer; }
      .row.on { border-color: var(--primary-color); }
      .row input { accent-color: var(--primary-color); width: 20px; height: 20px; margin: 0; }
      .tag { font-size: 12px; padding: 2px 8px; border-radius: 10px; margin-left: 6px; background: var(--divider-color); color: var(--secondary-text-color); }
      .tag.good { background: var(--primary-color); color: var(--text-primary-color, #fff); }
      input:not([type]) { width: 100%; box-sizing: border-box; font-size: 18px; padding: 14px; border-radius: 12px; margin-bottom: 16px;
        border: 1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); }
      button { width: 100%; font-size: 18px; padding: 15px; border-radius: 12px; border: 0; margin-bottom: 10px; cursor: pointer; }
      .primary { background: var(--primary-color); color: var(--text-primary-color, #fff); }
      .primary[disabled] { opacity: .6; }
      .plain { background: transparent; color: var(--secondary-text-color); }
    </style><div class="card">${body}</div>`;
    const $ = id => this.shadowRoot.getElementById(id);
    this.shadowRoot.querySelectorAll('input[name="who"]').forEach(r => r.addEventListener("change", () => { this.pick = r.value; this.error = ""; this.render(); }));
    $("ok")?.addEventListener("click", () => this.approve());
    $("no")?.addEventListener("click", () => this.deny());
    $("go")?.addEventListener("click", () => {
      this.code = $("code").value.trim().toUpperCase().replace(/[\s-]/g, "");
      if (this.code) { history.replaceState(null, "", `?code=${this.code}`); this.info = null; this.loaded = false; this.render(); this.load(); }
    });
  }
}
customElements.define("pane-pair", PanePair);
