# Pane for Home Assistant

Dashboards for wall tablets and browsers, driven by Home Assistant.

Pane screens get their layout from Home Assistant, show live states, and are controlled from it. Each screen becomes a
device in Home Assistant.

## What the integration does

- **Serves layouts.** Layouts are PaneML documents (JSON) in `/config/pane/layouts/<name>.json`. A screen shows the
  layout you choose for it. Until you choose one, it shows the layout with its own name, else `default`. Choose with
  each screen's **Layout** select, under **Settings → Devices & services → Pane → Configure**, or with the
  `pane.set_layout` action. A changed layout reaches its screens at once.
- **Serves the web renderer** at `/pane/`. It logs in with Home Assistant's own login, so any browser can be a screen:
  `http://<ha>:8123/pane/?name=kitchen`.
- **Makes each screen a device**, with these entities:
  - page, layout, brightness, screen on/off
  - connected, a **Problem** sensor (offline, or gone quiet)
  - battery and charging
  - for tablets running the Pane app: the room's light, motion and sound, wake settings, the speaker as a media
    player, Wi-Fi signal, storage, memory, uptime, restart buttons, a settings-screen PIN and **Update Pane**
- **Signs tablets in from a phone.** A Pane tablet that can't sign in shows a QR code (also under its settings
  screen, **Sign in with a phone**). Scan it, sign in to Home Assistant as an admin, pick who the tablet should be
  (or make a new person) and tap **Sign in**. The tablet gets its own long-lived token, listed on that person's
  profile as "Pane: <tablet>"; delete it there to sign the tablet out. Codes last 10 minutes.
- **Raises a notification** when a screen has been unreachable for 10 minutes. It clears itself when the screen is
  back.
- **Runs server modules** (`/config/pane/modules/<name>.py`): feeds and actions for work too heavy or too shared to do
  on a screen.
- **Offers app updates.** Put `pane.apk` and `version.json` (`{"version": "...", "sha256": "..."}`) in
  `/config/pane/app/`. Each tablet's **Update Pane** entity then installs it; the tablet checks the sha256 first.

## Actions

- `pane.show_page`
- `pane.popup`
- `pane.run`
- `pane.reload`
- `pane.set_layout`
- `pane.restore_app`

## Install

With [HACS](https://hacs.xyz):

1. Go to **HACS → ⋮ → Custom repositories**.
2. Add `https://github.com/danielcbaldwin/pane-ha` as an **Integration**.
3. Install **Pane** and restart Home Assistant.
4. Add the integration: **Settings → Devices & services → Add integration → Pane**.

Requires Home Assistant 2026.3 or newer.
