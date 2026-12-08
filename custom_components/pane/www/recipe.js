// HA panel /pane-recipe?code=\u2026: send a recipe from a phone to a screen (the kitchen). Anyone signed in to HA.
// The screen's "Send from phone" shows a QR code that opens this page. Paste a link, or take / choose photos of the
// recipe (shrunk here to \u22641600 px JPEGs, sent in parts like the tablet's own scan), then "Send to kitchen".
const MAX_SIDE = 1600, CHUNK = 192 * 1024, MAX_PHOTOS = 8;

class PaneRecipe extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.code = (new URLSearchParams(location.search).get("code") || "").trim().toLowerCase();
    this.screen = ""; this.photos = []; this.link = "";
    this.state = "loading"; // loading | ready | sending | reading | done | failed | nocode
    this.message = ""; this.done = null; this.progress = "";
  }
  set hass(h) { const first = !this._hass; this._hass = h; if (first) this.load(); }
  set narrow(_) {} set route(_) {} set panel(_) {}

  words(e) {
    const m = (e && (e.message || (e.error && e.error.message))) || "";
    // our own messages are plain sentences; anything else (a lost connection) gets the general one
    return /^[A-Z].*[.!]$/.test(m) && !/[_{}]/.test(m) ? m : "That didn't work. Check you're on the home Wi-Fi, then try again.";
  }

  async load() {
    if (!this.code) { this.state = "nocode"; this.render(); return; }
    try {
      this.screen = (await this._hass.callWS({ type: "pane/recipe/phone/info", code: this.code })).screen;
      this.state = "ready";
    } catch (e) { this.state = "nocode"; this.message = this.words(e); }
    this.render();
  }

  // a photo, upright, at most MAX_SIDE on its longer side, as base64 JPEG (and a small preview)
  async shrink(file) {
    const url = URL.createObjectURL(file);
    try {
      const img = await new Promise((ok, no) => { const i = new Image(); i.onload = () => ok(i); i.onerror = no; i.src = url; });
      const s = Math.min(1, MAX_SIDE / Math.max(img.naturalWidth, img.naturalHeight));
      const c = document.createElement("canvas");
      c.width = Math.round(img.naturalWidth * s); c.height = Math.round(img.naturalHeight * s);
      c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
      const data = c.toDataURL("image/jpeg", 0.85);
      const t = document.createElement("canvas"), ts = 160 / Math.max(c.width, c.height);
      t.width = Math.round(c.width * ts); t.height = Math.round(c.height * ts);
      t.getContext("2d").drawImage(c, 0, 0, t.width, t.height);
      return { b64: data.slice(data.indexOf(",") + 1), thumb: t.toDataURL("image/jpeg", 0.7) };
    } finally { URL.revokeObjectURL(url); }
  }

  async add(files) {
    const list = Array.from(files || []).filter(f => !f.type || f.type.startsWith("image/"));
    if (!list.length) return;
    this.message = ""; this.progress = "Getting the photos ready\u2026"; this.render();
    let bad = 0;
    for (const f of list) {
      if (this.photos.length >= MAX_PHOTOS) { this.message = `That's the most photos one recipe can have (${MAX_PHOTOS}).`; break; }
      try { this.photos.push(await this.shrink(f)); } catch (_) { bad++; }
    }
    if (bad) this.message = bad === 1 ? "One photo couldn't be opened. Try a different one." : "Some photos couldn't be opened. Try different ones.";
    this.progress = ""; if (this.state === "failed") this.state = "ready";
    this.render();
  }

  async send() {
    const box = this.shadowRoot.getElementById("link");
    if (box) this.link = box.value.trim();
    if (!this.link && !this.photos.length) { this.message = "Paste a link or add a photo of the recipe first."; this.render(); return; }
    this.message = ""; this.state = "sending"; this.render();
    try {
      let res;
      if (this.link) {
        this.state = "reading"; this.progress = "Getting the recipe from the link\u2026"; this.render();
        res = await this._hass.callWS({ type: "pane/recipe/phone/link", code: this.code, url: this.link });
      } else {
        for (let p = 0; p < this.photos.length; p++) {
          this.progress = this.photos.length > 1 ? `Sending photo ${p + 1} of ${this.photos.length}\u2026` : "Sending the photo\u2026"; this.render();
          const b = this.photos[p].b64;
          for (let at = 0; at < b.length; at += CHUNK)
            await this._hass.callWS({ type: "pane/recipe/phone/page", code: this.code, page: p, chunk: b.slice(at, at + CHUNK), done: at + CHUNK >= b.length });
        }
        this.state = "reading"; this.progress = "Reading the recipe\u2026 this can take a minute."; this.render();
        res = await this._hass.callWS({ type: "pane/recipe/phone/read", code: this.code, pages: this.photos.length });
      }
      this.done = res; this.state = "done"; this.photos = []; this.link = "";
    } catch (e) { this.state = "failed"; this.message = this.words(e); }
    this.progress = ""; this.render();
  }

  esc(s) { return String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

  render() {
    const e = this.esc.bind(this), where = this.screen || "the kitchen screen";
    const short = where.replace(/^the /, "").replace(/ screen$/, "");
    const busy = this.state === "sending" || this.state === "reading";
    let body;
    if (this.state === "loading") body = `<p class="dim">Loading\u2026</p>`;
    else if (this.state === "nocode") body = `<h1>Send a recipe</h1>
      <p>${e(this.message || "Tap \u201cSend from phone\u201d on the kitchen screen, then scan the code it shows with your phone's camera.")}</p>`;
    else if (this.state === "done") body = `<div class="big-ok">\u2713</div><h1>${e(this.done.title)}</h1>
      <p>It's on ${e(this.done.screen || where)} now. Happy cooking!</p>
      <button id="again" class="soft">Send another recipe</button>`;
    else if (busy) body = `<div class="spin"></div><h1>${e(this.progress)}</h1><p class="dim">Keep this page open.</p>`;
    else body = `<h1>Send a recipe to the ${e(short)}</h1>
      <div class="section">
        <label class="lbl" for="link">Paste a link</label>
        <input id="link" type="url" inputmode="url" placeholder="Recipe web address" autocomplete="off" autocapitalize="off" value="${e(this.link)}">
        <button id="paste" class="soft small" hidden>Paste</button>
      </div>
      <div class="or">or</div>
      <div class="section">
        <label class="btn soft"><span class="ic">\ud83d\udcf7</span> Take photos<input id="cam" type="file" accept="image/*" capture="environment" multiple></label>
        <label class="btn soft"><span class="ic">\ud83d\uddbc\ufe0f</span> Choose screenshots or photos<input id="pick" type="file" accept="image/*" multiple></label>
        ${this.photos.length ? `<div class="thumbs">${this.photos.map((p, i) => `<div class="th"><img src="${p.thumb}" alt=""><button class="x" data-i="${i}" aria-label="Remove">\u2715</button></div>`).join("")}</div>
          <p class="dim">${this.photos.length === 1 ? "1 photo" : `${this.photos.length} photos`}. A recipe on several pages? Add each page, in order.</p>` : ""}
        ${this.progress ? `<p class="dim">${e(this.progress)}</p>` : ""}
      </div>
      ${this.message ? `<p class="err">${e(this.message)}</p>` : ""}
      <button id="send" class="primary">Send to the ${e(short)}</button>`;
    this.shadowRoot.innerHTML = `<style>
      :host { display: block; min-height: 100vh; background: var(--primary-background-color); color: var(--primary-text-color);
        font-family: var(--paper-font-body1_-_font-family, Roboto, -apple-system, sans-serif); -webkit-text-size-adjust: 100%; }
      .card { max-width: 480px; margin: 0 auto; padding: 28px 20px 48px; text-align: left; }
      h1 { font-size: 26px; font-weight: 500; margin: 0 0 18px; line-height: 1.25; }
      p { font-size: 17px; line-height: 1.5; margin: 0 0 16px; }
      .dim { color: var(--secondary-text-color); } .err { color: var(--error-color, #db4437); font-size: 18px; }
      .section { display: flex; flex-direction: column; gap: 12px; }
      .lbl { font-size: 18px; font-weight: 500; }
      .or { text-align: center; color: var(--secondary-text-color); margin: 22px 0; font-size: 16px; }
      input[type=url] { width: 100%; box-sizing: border-box; font-size: 18px; padding: 16px; border-radius: 14px;
        border: 1px solid var(--divider-color); background: var(--card-background-color); color: var(--primary-text-color); }
      input[type=file] { display: none; }
      button, .btn { display: flex; align-items: center; justify-content: center; gap: 10px; width: 100%; box-sizing: border-box;
        font-size: 19px; padding: 18px; border-radius: 14px; border: 0; cursor: pointer; font-family: inherit; }
      .primary { background: var(--primary-color); color: var(--text-primary-color, #fff); margin-top: 26px; font-weight: 500; }
      .soft { background: var(--card-background-color); color: var(--primary-text-color); border: 1px solid var(--divider-color); }
      .small { font-size: 16px; padding: 12px; }
      .ic { font-size: 22px; } [hidden] { display: none !important; }
      .thumbs { display: flex; flex-wrap: wrap; gap: 10px; }
      .th { position: relative; width: 88px; height: 88px; border-radius: 10px; overflow: hidden; background: var(--divider-color); }
      .th img { width: 100%; height: 100%; object-fit: cover; display: block; }
      .x { position: absolute; top: 4px; right: 4px; width: 30px; height: 30px; padding: 0; border-radius: 15px; font-size: 15px;
        background: rgba(0,0,0,.6); color: #fff; }
      .big-ok { width: 72px; height: 72px; border-radius: 36px; background: #2e7d32; color: #fff; font-size: 40px;
        display: flex; align-items: center; justify-content: center; margin: 24px 0 20px; }
      .spin { width: 56px; height: 56px; border-radius: 50%; border: 5px solid var(--divider-color); border-top-color: var(--primary-color);
        animation: s 1s linear infinite; margin: 24px 0 24px; }
      @keyframes s { to { transform: rotate(360deg); } }
    </style><div class="card">${body}</div>`;
    const $ = id => this.shadowRoot.getElementById(id);
    $("cam")?.addEventListener("change", ev => { this.keepLink(); this.add(ev.target.files); });
    $("pick")?.addEventListener("change", ev => { this.keepLink(); this.add(ev.target.files); });
    $("send")?.addEventListener("click", () => this.send());
    $("again")?.addEventListener("click", () => { this.state = "ready"; this.done = null; this.render(); });
    $("link")?.addEventListener("input", ev => { this.link = ev.target.value; });
    this.shadowRoot.querySelectorAll(".x").forEach(b => b.addEventListener("click", () => {
      this.keepLink(); this.photos.splice(+b.dataset.i, 1); this.render();
    }));
    const paste = $("paste");
    if (paste && navigator.clipboard && navigator.clipboard.readText) {
      paste.hidden = false;
      paste.addEventListener("click", async () => {
        try { this.link = (await navigator.clipboard.readText()).trim(); $("link").value = this.link; } catch (_) {}
      });
    }
  }
  keepLink() { const b = this.shadowRoot.getElementById("link"); if (b) this.link = b.value.trim(); }
}
customElements.define("pane-recipe", PaneRecipe);
