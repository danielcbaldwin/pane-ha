// HA panel /pane-recipes ("Recipes" in the sidebar): the saved recipes, to change or delete. Anyone signed in.
// Ingredients are one a line; steps are one a paragraph (a blank line between). Saving updates the screens at once.

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

class PaneRecipes extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.list = []; this.q = ""; this.cur = null; this.msg = ""; this.busy = false; this.confirmDelete = false;
    this.pics = new Map();     // image path -> blob URL (the pictures need HA's login)
  }
  set hass(h) { const first = !this._hass; this._hass = h; if (first) this.load(); }
  set narrow(n) { this._narrow = n; } set route(_) {} set panel(_) {}

  words(e) {
    const m = (e && (e.message || (e.error && e.error.message))) || "";
    return /^[A-Z].*[.!]$/.test(m) && !/[_{}]/.test(m) ? m : "That didn't work. Try again.";
  }

  async pic(path) {
    if (!path) return "";
    if (this.pics.has(path)) return this.pics.get(path);
    try {
      const r = await fetch(path, { headers: { Authorization: `Bearer ${this._hass.auth.data.access_token}` } });
      if (!r.ok) return "";
      const u = URL.createObjectURL(await r.blob());
      this.pics.set(path, u);
      return u;
    } catch (_) { return ""; }
  }

  async load() {
    try { this.list = await this._hass.callWS({ type: "pane/recipes/list" }); this.msg = ""; }
    catch (e) { this.msg = this.words(e); }
    this.render();
    for (const r of this.list) if (r.image) { await this.pic(r.image); this.paintPics(); }
  }

  async open(id) {
    try {
      this.cur = await this._hass.callWS({ type: "pane/recipes/get", recipe: id });
      this.msg = ""; this.confirmDelete = false;
    } catch (e) { this.msg = this.words(e); }
    this.render();
    if (this.cur && this.cur.image) { await this.pic(this.cur.image); this.paintPics(); }
  }

  paintPics() {
    this.shadowRoot.querySelectorAll("[data-pic]").forEach((el) => {
      const u = this.pics.get(el.dataset.pic);
      if (u) el.style.backgroundImage = `url(${u})`;
    });
  }

  async save() {
    const $ = (s) => this.shadowRoot.querySelector(s);
    const steps = $("#steps").value.split(/\n\s*\n/).map((s) => s.replace(/\s+/g, " ").trim()).filter(Boolean);
    const ings = $("#ings").value.split("\n").map((s) => s.trim()).filter(Boolean);
    this.busy = true; this.render();
    try {
      await this._hass.callWS({ type: "pane/recipes/update", recipe: this.cur.id, title: $("#title").value,
        servings: parseInt($("#servings").value, 10) || 4, ingredients: ings, steps });
      this.busy = false; this.cur = null; this.msg = "Saved.";
      await this.load();
    } catch (e) { this.busy = false; this.msg = this.words(e); this.render(); }
  }

  async remove() {
    if (!this.confirmDelete) { this.confirmDelete = true; this.render(); return; }
    try {
      await this._hass.callWS({ type: "pane/recipes/delete", recipe: this.cur.id });
      this.cur = null; this.msg = "Deleted."; await this.load();
    } catch (e) { this.msg = this.words(e); this.render(); }
  }

  async cook() {
    try {
      await this._hass.callService("pane", "recipe_open", { recipe: this.cur.id });
      this.msg = "It's open on the kitchen screen."; this.render();
    } catch (e) { this.msg = this.words(e); this.render(); }
  }

  render() {
    const css = `
      :host { display: block; min-height: 100vh; background: var(--primary-background-color); color: var(--primary-text-color);
              font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif); }
      header { display: flex; align-items: center; gap: 12px; padding: 0 16px; height: 56px; background: var(--app-header-background-color, var(--primary-color));
               color: var(--app-header-text-color, #fff); font-size: 20px; }
      header button { background: none; border: 0; color: inherit; font-size: 15px; cursor: pointer; padding: 8px; }
      main { max-width: 860px; margin: 0 auto; padding: 16px; box-sizing: border-box; }
      input, textarea { width: 100%; box-sizing: border-box; font: inherit; font-size: 16px; padding: 10px 12px; border-radius: 8px;
               border: 1px solid var(--divider-color); background: var(--card-background-color); color: inherit; }
      textarea { line-height: 1.45; resize: vertical; }
      label { display: block; font-weight: 500; margin: 18px 0 6px; }
      .hint { color: var(--secondary-text-color); font-size: 13px; font-weight: 400; }
      .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 14px; margin-top: 14px; }
      .card { background: var(--card-background-color); border-radius: 12px; overflow: hidden; cursor: pointer;
              box-shadow: var(--ha-card-box-shadow, 0 1px 3px rgba(0,0,0,.15)); }
      .pic { height: 140px; background: var(--secondary-background-color) center/cover no-repeat; }
      .big { height: 220px; border-radius: 12px; }
      .card .t { padding: 10px 12px 2px; font-weight: 500; font-size: 16px; }
      .card .s { padding: 0 12px 12px; color: var(--secondary-text-color); font-size: 13px; }
      .row { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 22px; }
      .btn { border: 0; border-radius: 8px; padding: 11px 18px; font: inherit; font-size: 15px; cursor: pointer;
             background: var(--primary-color); color: var(--text-primary-color, #fff); }
      .btn.plain { background: var(--secondary-background-color); color: var(--primary-text-color); }
      .btn.danger { background: var(--error-color, #db4437); color: #fff; }
      .msg { margin: 10px 0; color: var(--secondary-text-color); }
      .src { color: var(--secondary-text-color); font-size: 13px; margin-top: 6px; word-break: break-all; }
      .two { display: grid; grid-template-columns: 1fr 110px; gap: 12px; }
    `;
    let body;
    if (this.cur) {
      const r = this.cur;
      body = `
        ${r.image ? `<div class="pic big" data-pic="${esc(r.image)}"></div>` : ""}
        <div class="two">
          <div><label>Name</label><input id="title" value="${esc(r.title)}"></div>
          <div><label>Serves</label><input id="servings" type="number" min="1" max="99" value="${esc(r.servings)}"></div>
        </div>
        ${r.source || r.url ? `<div class="src">From ${esc(r.source)}${r.url ? ` · <a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.url)}</a>` : ""}</div>` : ""}
        <label>Ingredients <span class="hint">one a line</span></label>
        <textarea id="ings" rows="${Math.min(18, r.ingredients.length + 2)}">${esc(r.ingredients.join("\n"))}</textarea>
        <label>Steps <span class="hint">a blank line between steps</span></label>
        <textarea id="steps" rows="${Math.min(24, r.steps.length * 3 + 2)}">${esc(r.steps.join("\n\n"))}</textarea>
        <div class="row">
          <button class="btn" id="save" ${this.busy ? "disabled" : ""}>${this.busy ? "Saving…" : "Save"}</button>
          <button class="btn plain" id="cook">Cook it in the kitchen</button>
          <button class="btn danger" id="del">${this.confirmDelete ? "Yes, delete it" : "Delete"}</button>
          ${this.confirmDelete ? `<button class="btn plain" id="nodel">Keep it</button>` : ""}
        </div>
        <div class="msg">${esc(this.msg)}</div>`;
    } else {
      const q = this.q.toLowerCase();
      const shown = this.list.filter((r) => !q || r.title.toLowerCase().includes(q) || (r.source || "").toLowerCase().includes(q));
      body = `
        <input id="q" placeholder="Search your recipes" value="${esc(this.q)}">
        ${this.msg ? `<div class="msg">${esc(this.msg)}</div>` : ""}
        ${this.list.length === 0 && !this.msg ? `<div class="msg">No recipes saved yet. Scan one on the kitchen screen, send a link from your phone, or ask the kitchen to find one.</div>` : ""}
        <div class="grid">${shown.map((r) => `
          <div class="card" data-id="${esc(r.id)}">
            <div class="pic" ${r.image ? `data-pic="${esc(r.image)}"` : ""}></div>
            <div class="t">${esc(r.title)}</div>
            <div class="s">${r.ingredients} ingredients · ${r.steps} steps${r.source ? ` · ${esc(r.source)}` : ""}</div>
          </div>`).join("")}</div>`;
    }
    this.shadowRoot.innerHTML = `<style>${css}</style>
      <header>${this.cur ? `<button id="back">‹ Recipes</button>` : `<button id="menu">☰</button><span>Recipes</span>`}</header>
      <main>${body}</main>`;
    const on = (id, f) => { const el = this.shadowRoot.getElementById(id); if (el) el.onclick = f; };
    on("back", () => { this.cur = null; this.msg = ""; this.render(); this.paintPics(); });
    on("menu", () => this.dispatchEvent(new Event("hass-toggle-menu", { bubbles: true, composed: true })));
    on("save", () => this.save());
    on("del", () => this.remove());
    on("nodel", () => { this.confirmDelete = false; this.render(); this.paintPics(); });
    on("cook", () => this.cook());
    const qi = this.shadowRoot.getElementById("q");
    if (qi) qi.oninput = () => { this.q = qi.value; const pos = qi.selectionStart; this.render(); this.paintPics();
      const n = this.shadowRoot.getElementById("q"); n.focus(); n.setSelectionRange(pos, pos); };
    this.shadowRoot.querySelectorAll(".card").forEach((c) => { c.onclick = () => this.open(c.dataset.id); });
    this.paintPics();
  }
}

if (!customElements.get("pane-recipes")) customElements.define("pane-recipes", PaneRecipes);
