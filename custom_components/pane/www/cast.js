// Pane on a Google Nest Hub (or any Cast display), through Home Assistant Cast.
//
// HA's cast receiver shows a dashboard view; this card, alone in a panel view, runs the Pane web renderer in it:
//   type: custom:pane-cast-card
//   name: basement-hub          # the Pane screen's name (its layout: the pane integration's layout for that name)
// The receiver is signed in as HA's own cast user; Pane doesn't use that login. It asks the pane integration
// (pane/cast/token) for a login as the "Pane cast" person (not an admin), like a tablet's.
// Loaded as a dashboard resource: /pane/cast.js (module).

const FONTS = [100, 300, 400, 500, 700, 900];
const FILES = { 100: "Thin", 300: "Light", 400: "Regular", 500: "Medium", 700: "Bold", 900: "Black" };

class PaneCastCard extends HTMLElement {
  setConfig(config) {
    if (!config || !config.name) throw new Error("pane-cast-card needs a name (the Pane screen's name)");
    this.config = config;
  }

  set hass(hass) {
    this._hass = hass;                 // the newest one: its connection logs in again by itself
    if (this.started) return;
    this.started = true;
    this.start();
  }

  haUrl() {
    const a = this._hass && this._hass.auth && this._hass.auth.data;
    return ((a && a.hassUrl) || window.location.origin).replace(/\/$/, "");
  }

  start() {
    const ha = this.haUrl();
    const style = document.createElement("style");
    style.textContent = FONTS.map((w) => `@font-face { font-family: Roboto; font-weight: ${w}; ` +
      `src: url(${ha}/static/fonts/roboto/Roboto-${FILES[w]}.woff2) format("woff2"); }`).join("\n");
    document.head.appendChild(style);
    // preload the weights the canvas uses (canvas text doesn't load fonts by itself)
    const pre = document.createElement("div");
    pre.style.cssText = "position:absolute;visibility:hidden;font-family:Roboto";
    pre.innerHTML = FONTS.map((w) => `<span style="font-weight:${w}">a</span>`).join("");
    document.body.appendChild(pre);

    this.style.cssText = "display:block;position:fixed;inset:0;background:#000;overflow:hidden;z-index:10";
    const el = document.createElement("div");
    el.style.cssText = "position:absolute;inset:0";
    this.appendChild(el);

    const name = this.config.name;
    window.paneEmbed = {
      el, ha, base: `${ha}/pane/`, name, screen: "cast-" + name.toLowerCase().replace(/[^a-z0-9]+/g, "-"),
      device: this.config.device || "",
      token: () => this._hass.callWS({ type: "pane/cast/token", name }),
    };
    const s = document.createElement("script");
    s.src = `${ha}/pane/pane.js`;
    document.head.appendChild(s);
  }

  getCardSize() { return 12; }
}

if (!customElements.get("pane-cast-card")) customElements.define("pane-cast-card", PaneCastCard);
