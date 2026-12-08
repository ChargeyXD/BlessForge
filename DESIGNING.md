# Designing Kitsuden Hosting from this code

This is the guide for designing for Kitsuden Hosting (the panel was called
BlessForge; settings, the image and a few stored names still are, on purpose).
It says where every screen, component, token and stylesheet lives, and what a
design must leave alone so that the screens keep working. The look in the code
today is the Kitsuden design kit from Claude Design, applied to all six
addresses. The design handover you were given with it lists every
page, popup and state, address by address; this file is the map of the code
behind them.

Read this before the other documents in the repository. In particular:

- **`design/` is history.** It holds briefs and a canvas export for earlier
  looks (a dark "ember" panel, then a pink shrine fox). Nothing in it is the
  brief for the current design. Read it only to learn what was tried.
- **`README.md`, `HANDOVER*.md`, `NEXT-SESSION.md`** are for running and
  building the hosting system, not for design. `README.md` is still the best
  description of what each feature does.

## The six addresses

One app answers six addresses. Each address is its own front door with its
own sign-in. Every page is one HTML file plus ES modules; routes are the part
after `#` in the address bar, so every screen has a link.

| Address | Who uses it | Page | Script | Screens |
|---|---|---|---|---|
| home (`example.com`) | Anybody: the storefront | `app/static/home.html` | `js/home.js` | Plans, About, legal pages, report abuse |
| `console.` | Customers | `app/static/door.html` | `js/door.js` → `js/views/console.js` | Their servers, ordering, billing, support, account |
| `panel.` | The owner and friends (the house panel) | `app/static/index.html` | `js/app.js` | Servers, racks, create, catalogue, Mod Roulette, settings, admin |
| `config.` | The owner | `app/static/door.html` | `js/door.js` → `js/views/config.js` | Machines' memory, customers, plans, prices, coupons, payments, staff, site |
| `dash.` | The owner and staff | `app/static/door.html` | `js/door.js` → `js/views/dash.js` | Sold servers, machines, revenue, failed orders, alerts |
| `support.` | Support staff | `app/static/door.html` | `js/door.js` → `js/views/support.js` | Tickets, a customer's server (with their leave), abuse reports |

`app/static/status.html` with `js/status.js` is the public status page.

Each view file starts with a comment that lists its routes and what is on
them. Larger views are split into folders: `js/views/console/` (order,
billing, moneyback, planchange, support, server), `js/views/config/`,
`js/views/support/`.

The house panel's server page (`#/i/<id>/<tab>`, `js/views/instance.js`) has
one file per tab: `js/views/tab-*.js` (overview, console, files, configs,
mods, players, world backups, schedules, rules, tune, diagnose, history...).
**The customer's server page at `console.` reuses the same tab files** with
customer rules switched on (`js/views/console/server.js` holds the tab strip
and the three console-only tabs: Settings, Activity, Manage). Restyling a tab
restyles it for both; a design for one must work for the other.

## How a screen is built

There is no build step, no framework and no template language.

- **`h()`** in `js/core.js` makes every element:
  `h('section.card.wide#main', { onclick }, child, child)`. The part after the
  tag name is the class list (and an id). There is no HTML string anywhere,
  so no user's text is ever read as markup.
- **Shared components** are functions in `js/core.js`. Use and restyle these
  instead of inventing one-off markup:

  | Function | What it makes |
  |---|---|
  | `modal`, `confirmDialog`, `promptDialog`, `close` | Popups: a general one, "are you sure", and "type a value" |
  | `toast`, `toastError` | The small messages in a corner |
  | `field`, `toggle`, `segmented` | A labelled form field, a switch, a segmented choice |
  | `pill`, `bar` | A badge, a progress bar |
  | `seal`, `stateInfo` | The state stamp: a glyph and a word, always both (`STATES` in `core.js` is the list) |
  | `lanternMeter`, `setMeter` | The ten-slat meter. A reading nobody knows lights nothing and says so |
  | `brandMark`, `brand`, `rope`, `toriiArt`, `petalsArt` | The mark, the wordmark beside it, and the drawn shrine parts |
  | `empty`, `loadingFox`, `spinner`, `pageSkeleton`, `skeletonGrid` | Empty states, loading states, the grey shape a page has while it loads |
  | `icon(name)` | Line icons, 24 by 24, drawn with `currentColor`; the set is the `PATHS` table in `core.js` |
  | `mascot`, `artImage` | The mascot's slot and pictures (see "Pictures" below) |
  | `endlessFeed` | A list that loads more as you scroll |

  `js/jobs.js` draws the jobs tray and drawer (long work such as an install
  or a backup), `js/auth.js` the sign-in and two-factor screens,
  `js/charts.js` the small charts, `js/codehl.js` the code editor's colours.
- **Views set class names, not styles.** A screen says what a thing is
  (`.con-tool`, `.con-facts`, `.wb-slots`), and the stylesheets say how it
  looks.

## Where the look lives

Four stylesheets, loaded in this order on every page:

1. **`app/static/css/theme.css`: the tokens and the plain components.** Every
   colour, the type families, radii, shadows and motion timings are CSS
   variables on `:root`, named `--k-*`. The dark set is the default and the
   light set sits under `:root[data-theme="light"]`; both must work, because
   the person picks light, dark or "as my device" (`applyTheme` in
   `core.js`). The older variable names (`--bg`, `--text`, `--accent`...) are
   kept as aliases of the `--k-*` ones, so older rules follow the tokens
   without being rewritten. The same file gives the older class names
   (`.btn`, `.panel`, `.pill`, `.field`, `.note`, `.seg`) the kit's look.
2. **`app/static/css/kitsuden.css`: the design kit.** The components Claude
   Design drew, as they stand in the app. Every class starts `k-`: type,
   surfaces, buttons, fields, the state stamp, the lantern meter, the shells
   (`.k-side`, `.k-top`, `.k-shelf`), dialogs, the home page, the sign-in
   gate, things that hang (beam, peg, plaque). New markup uses these classes
   directly.
3. **`app/static/css/app.css`: the house panel**: the rail, top bar, fleet
   cards, the server page and its tabs, the file manager, the editor, the
   jobs tray.
4. **`app/static/css/shrine.css`: what the addresses share and the business
   screens**, by prefix: `.cf-` the frame, navigation, forms and tables the
   five door pages share, `.sp-` the door pages' cards and rows, `.con-`
   console, `.cfg-` config, `.site-` home, `.gate-` admin, `.sch-`
   schedules. The shared motion (`bob`, `foil`, `monTurn`, `sway`, `stamp`)
   is here too.

The design's language, which every screen follows:

- **Sakura** is what you press: the main button, a link, the focus ring.
- **A mauve band** names a place: a section's heading, a table's head.
- **Gold** marks what is chosen: the current tab, the current folder, the
  plan picked.
- **Vermilion** is danger and nothing else.
- A state is a **stamp** with a glyph and a word, never a colour alone.

Add tokens rather than writing a colour, size or shadow straight into a rule.
Fonts are self-hosted in `app/static/vendor/` and nothing is loaded from
another site; a new font is added there too.

## What a design must leave alone

The code depends on these. Change how they look, never what they are called.

- **Ids the scripts find**: `#door`, `#main`, `#shell`, `#banner`, `#crumbs`,
  `#railnav`, `#railfleet`, `#railwho`, `#topactions`, `#tray`, `#themebtn`,
  `#activitybtn`, `#healthpill`, `#companion`, `#petals`, `.skiplink`.
- **State classes the scripts switch on and off**: `busy`, `on`,
  `rail-open`, `collapsed`, `over`, `drop`, `drop-on`, `dragging`, `routing`,
  `opening`, `leaving`, `revealed`, `js-motion`, `theme-switching`,
  `has-tray`, `has-fault`, `running`, `installed`, `is-installed`, `lit`,
  `now`. Style them; do not rename them.
- **Routes** (everything after `#`), **form field names**, and anything sent
  to or read from `/api/`: those are the contract with the server.
- **Names kept in the browser**: everything in localStorage starts `bf.`
  (`bf.theme` and others), and the sign-in cookies and the CSRF header keep
  their names. Renaming them signs everybody out or loses their settings.
- **The page rules the server sends** (`app/surfaces.py`): scripts come from
  this address only and never inline; styles from this address and Google
  Fonts; pictures from anywhere over https. A design cannot load a script or a
  stylesheet from another site.
- **Movement** is switched off for people who ask for reduced motion and on
  touch screens (`magnetic`, `tilt`, `reveal` in `core.js`). Keep that.
- **What customers are not given**: no control for Java memory (heap), ports,
  making a new server outside an order, racks or Mod Roulette at `console.`.
  The handover's "Do not break" lists are the full rules per address.
- **`dev/tools/check_frontend.py`** checks the front end without a browser:
  every module parses, every import and picture exists, every API path is
  served, every icon name is in the set, every animation a rule names is
  defined, and no mascot file ships while the slot is empty. Run it after any change to
  `app/static/` (`python dev/tools/check_frontend.py`).

## Pictures

- **Retired and removed:** the old mascot (the pixel character and the three
  foxes), the old tab icon, the fox glyph in the rail, beside the admin Gate's
  heading and in the "kitsune" rack motif, and the pink highlight that
  followed the pointer. None of it is to be used or traced again.
- **The mascot's slot is kept.** Wherever a mascot stood, `mascot(name,
  size)` in `core.js` still holds a fixed square with the same pose name and
  size, and draws nothing while `MASCOT_ART` is `false`. When the new mascot
  exists: put its files in `app/static/img/mascot/` named after the poses in
  `MASCOTS`, set `MASCOT_ART` to `true`, and every slot shows it.
- **The mark** is `app/static/icon.svg` (and `icon.png` for devices that want
  a picture), drawn in the page by `brandMark()`.
- The home page's two pictures are `img/home/hero.webp` and
  `img/home/vista.webp`, Minecraft screenshots. No AI-made pictures.
- Sakura petals (`img/sakura-*.svg`, `js/petals.js`), lanterns, ropes and
  plaques are part of the kit.
- Loader and catalogue logos (`img/loader-*`, `img/src-*`) are the projects'
  own marks: keep them as they are.

## Old styles still set from code

The newer screens set no inline styles. The house panel's older views still
set about 400 (`style:` in an `h()` call), mostly in `tab-diagnose.js`,
`roulette.js`, `tab-overview.js`, `tab-mods.js`, `settings.js`, `tab-tune.js`,
`discover.js`, `tab-files.js`, `tab-players.js` and `create.js`. They read
their colours from the tokens, so they follow the theme, but their spacing
and sizes are fixed where they are written. Move them into classes when a
screen is next worked on. Some (a bar's width, a chart's height) are
measurements and stay, read through a CSS variable.

## Seeing it running

`deploy/kitsuden/docker-compose.yml` is the install for a home machine (and
brings an old BlessForge install's servers across: `README.md`, "Moving from
BlessForge to Kitsuden"). The root `docker-compose.yml` runs everything on one machine with
`ENGINE=mock` (servers in memory, nothing real started), which is enough to
see the interface: `README.md`, "Trying it on one box". `BLESSFORGE_HOSTS`
(README, "Configuration") makes one machine answer the six addresses.
`dev/ui-tests/screenshot.mjs` shoots every house panel screen at several
widths and reports pages that overflow sideways.
