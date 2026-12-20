# BlueWhite Sales Agent: style sheet

Files: `tokens.css` (tokens + base pieces), `app.css` (app shell). Preview: `python3 -m http.server 8765 --directory design`; closed widget state: `widget.html#closed`.

Source: computed styles and Elementor global colours on bluewhiteagency.com `/ru/`, `/ru/b2b-lead-generation/`, `/en/` (read in the browser, 20 Dec 2026). Tokens live in `tokens.css`. "Assumed" means not on their site.

| What | Value | Where seen |
|---|---|---|
| Font | **Montserrat** only. Headings 500, tracking −0.04…−0.06em; body 16px / 1.8 | all pages |
| Navy (text, dark hero) | `#082845` text, `#0B2843` hero and dark header | B2B page |
| Blue (headings) | `#09608E` | home H2, body text (global colour) |
| Brand blue (logo) | `#3498CD` (logo PNG samples `#3199CE`) | logo, outline button, hero gradient |
| Light blues | `#63ACD3`, `#9FD4F0`, `#BEE9FF` (accent word on dark), `#EDF7FD` | globals |
| Lines, muted | `#CFE2EF` card border, `#467191` muted text | price table, breadcrumbs |
| Home hero | `linear-gradient(to right, #3498CD, #5FA6CC, #108ACC)`, uppercase H1 55px | home |
| Radius | buttons 50px (pill), price cards 19px, stat cards 14px, CTA panel 22px | B2B page |
| Primary button | white pill, navy 14px/600 text, 40px navy circle with ↗ on the right | "Обсудить проект" |
| Outline button | 1px `#3498CD`, pill, 15px/500 | header "Связаться с нами" |
| Logo | stacked "BL / UE" + "WHITE" in a blue block, brand blue on transparent; sits top-left on a white header | header |

**Rules for our screens**
- Site pages (widget mock): copy their look exactly, dark navy hero + white pill button.
- App screens (panel, trace, autonomy): white and `#F5F9FC` background, navy text, `#09608E` for headings and links, brand blue only for large text, icons and borders (`#3498CD` on white is 3.1:1, fails small text).
- Status colours (green `#17683F` / amber / red) and Telegram blue are **assumed**; the site has none. All text passes 4.5:1 except the logo (exempt).
- Logo: the agency's own file `assets/bw-logo.png` (from their site), 45px high on white, 34px in the dark app bar. Never recolour or stretch it.
- Prices only from their pages: LinkedIn or Cold Email Outreach from 1 200 €/mo, LinkedIn + Email from 1 900 €/mo, AI SDR from 2 500 € one-off, ABM on request, AI search (GEO) from 900 €/mo, SEO audit from 350 €. Service subscriptions are paid separately.
- Language: UI chrome English; lead dialogs Russian (plus one English lead).

**Demo note** (every screen, never hidden): `<span class="demo-note">Demo by Maria Ivanova, not an official Blue White product</span>`, amber pill with dashed border and a "DEMO" tag.
