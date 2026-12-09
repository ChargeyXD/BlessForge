# Kitsuden Hosting

> **BlessForge is now Kitsuden Hosting.** The product, every screen and every
> message carry the new name. What machines match on keeps the old one on
> purpose: the image (`ghcr.io/chargeyxd/blessforge`), the `BLESSFORGE_*`
> settings, the database's own name and the labels on game containers. An
> existing BlessForge install moves over with
> [one compose file](#moving-from-blessforge-to-kitsuden), by copying.

A Minecraft server panel with a CurseForge-style front end. Search modpacks,
install one as a real server, then manage the mods, configs, performance and
startup problems of every server from one place.

> **2.2 runs its own servers.** There is no Crafty Controller any more. The
> panel (this app, with Postgres and a Redis job queue) drives a **BlessForge
> node agent** on every machine that hosts game servers, and the agent runs
> each server in its own locked-down container. The last Crafty-backed release
> is tagged `v2.1-crafty`; `dev/tools/import_from_crafty.py` moves its servers
> across. [How it fits together](#how-it-fits-together) has the picture.

![port 8710](https://img.shields.io/badge/port-8710-orange)

---

## What it does

### Install modpacks the way CurseForge does, but for servers

- Browse and search CurseForge modpacks, filtered by Minecraft version and loader.
- Install any version, not just the latest.
- Uses the official **server pack** when the version has one.
- When it doesn't — which is common — reads the pack's `manifest.json` and
  downloads every server-side mod individually to assemble a working server.
- Installs the matching loader from a **template** (`templates/`, one per
  loader), fetched from the loader's own project. Forge and NeoForge run their
  installer once on the node, and the launch command is read back from what
  it left rather than guessed.
- Picks the Java version the loader actually supports, and re-checks it on
  every start.

### Install a pack you built yourself

Most self-hosters run a pack they assembled, not one they downloaded — and a
private pack is in no catalogue, so no search will ever find it. Export it
instead:

1. In the CurseForge app: **My Modpacks** → the **…** menu on your profile →
   **Create Profile Export**. Tick Mods, Config, and any script folders
   (KubeJS, Open Loader).
2. In BlessForge: **Import Export** — on the Instances view, on Browse, or via
   the card on the Browse page — then drop the `.zip` in.

From there it is the same path as a catalogue pack: the archive is analysed
offline (loader, Minecraft version, mod count, the RAM the pack asks for), the
mods it lists are fetched from CurseForge, jars you added by hand in
`overrides/mods/` come straight out of the archive, and you get the same
client-only review before anything is written.

Notes:

- Client-only folders — `shaderpacks`, `resourcepacks`, `saves`, `options.txt`
  and friends — are dropped automatically, so it does no harm to leave them
  ticked when exporting.
- Hand-added jars are reviewed too. They have no CurseForge project behind
  them, so the jar's own metadata is the only evidence available — and it is
  the strongest signal BlessForge uses anyway.
- Archives are kept on the server (`/data/uploads`, most recent 12) so
  re-installing does not mean uploading a 900 MB zip a second time.
- To update an imported pack, export it again and use **Re-import an Updated
  Export** on the instance's Modpack tab. The world, name and port are kept;
  mods and pack configs are replaced.
- A client export names its mods by CurseForge id, so a CurseForge API key is
  required for this — the same one the rest of the app uses.

### Start a server from nothing

Most servers do not begin life as a downloaded pack: somebody picks a loader,
picks a version, and puts their own mods in. **New server** does exactly that
— a loader, a Minecraft version, a port, and an empty folder waiting for you.

Seven choices, each with the version list its own project publishes: Fabric,
Forge, NeoForge, **Paper**, **Purpur**, **Folia** and Vanilla. The folder the
wizard promises changes with the loader, because that difference is the most
consequential one on the whole screen: Fabric, Forge and NeoForge read
`mods/`, and the Paper family reads `plugins/`. A plugin dropped into `mods/`
does nothing at all and reports nothing anywhere, so the distinction is made
loudly rather than left to be discovered.

The version list comes straight from each loader's own project, so a version
is offered the moment its project publishes a build for it. Each runs on the
Java its Minecraft version asks for — Mojang's own version file says which,
from Java 8 for 1.16 and older up to Java 25 for the 26.x releases.

### Plugins, for the Paper family

CurseForge has no plugin catalogue at all: its Minecraft section is mods,
modpacks and resource packs. So a Paper server shops on **Modrinth**, which
does carry plugins and needs no key.

Every result is checked against what the server can actually load, and the
answer is more nuanced than a yes or no:

| Verdict | Meaning |
|---|---|
| **exact** | The plugin declares this server by name. |
| **good** | Built for Spigot or Bukkit; Paper and Purpur run those unchanged. |
| **risky** | Declares something else. It may work; nothing here can promise it. |
| **blocked** | On Folia, a plugin that does not declare Folia support. Folia's regionised threading breaks plugins written for a single main thread — it is not untested there, it will fail at load. |

Dependencies are resolved on top and previewed before anything is installed,
and the build chosen is the one for *your* server: spark publishes Fabric,
Forge, NeoForge and Bukkit jars against the same Minecraft version, and
picking the first that merely fits the version puts a mod in `plugins/`.

New Paper servers are offered the short list every one ends up with —
LuckPerms, EssentialsX, CoreProtect, spark, WorldEdit, Chunky, ViaVersion —
with a sentence on why each one is there, and anything without a build for
the chosen version marked plainly rather than offered and then failing.

**Audit `plugins/`** opens every jar in the folder and reports the two
mistakes that are otherwise invisible: a mod jar sitting where Paper will
silently ignore it, and a jar with no `plugin.yml` that Paper will refuse to
load.

### A file manager

The whole server directory, browsable and editable: upload, download,
rename, create, delete, extract a zip, and a real editor with a line gutter
for anything that is text.

Two guards run the whole screen, because this is the one place that can
destroy a world:

- `world/`, `backups/`, `libraries/` and friends are **listed** — knowing a
  world is 4 GB is exactly what a file manager is for — but writing or
  deleting inside one needs a second, explicit confirmation.
- `server.properties`, `eula.txt`, the launcher jar and the instance
  manifest are **marked**, because deleting one breaks the server in a way
  that only shows up at the next start.

Uploads and downloads are streamed between the browser, the panel and the
node, and never held whole in memory — a region folder is bigger than the
panel's memory cap. On the node every path is resolved inside the server's
own folder, one component at a time, and a link is refused rather than
followed.

A sidebar measures the folders worth measuring — `mods`, `world`, `logs`,
`backups` — so "where did the disk go" is one glance rather than an
investigation.

### Organise the fleet

Servers hang on **racks** — named groups, each wearing a shrine mark. The
screen is a row of torii gates with a rope strung under each and every server
hanging from it as an ema plaque, crooked at its own angle. Drag a plaque to
another rack, or point at it and press `G` if you would rather not drag.

With no racks yet it offers three cut from your own fleet — by loader, by
version, modded or plain — so the first one costs a tap rather than a form.
Servers you have not filed hang in **the open yard**, which is a real rack
with a ghost gate rather than a hidden bucket.

The sidebar shows at most five: everything running first, then whatever ran
most recently, then whatever was installed most recently, and a "+N more" row
to the rest. "Ran 20 minutes ago" is recorded by BlessForge itself, and an uptime is only claimed when the down→up transition
was actually witnessed, so a server found already running says "up now"
rather than inventing a start time.

### Manage players

Ops, whitelist, bans, IP bans, and who is connected right now — merged from
the five JSON files Minecraft keeps them in, so the tab is a list of people
rather than four lists of files.

The thing this gets right is the one that is normally wrong. A running server
keeps its own copy of all of this in memory: editing `ops.json` while it is
up does nothing until it restarts, and running `/op` while it is down is
impossible. So every button picks its route from the server's actual state —
the console command when it is running, the file when it is not — and then
**says which route it took**. "Effective now" and "takes effect at the next
start" are different facts, and hiding the difference is exactly how "I
opped them and it didn't work" happens.

Names are resolved to UUIDs through Mojang. When that is unreachable, or the
server runs in offline mode, the offline UUID is derived locally with the
same algorithm the server itself uses — so an entry written here matches the
one the server would have written.

Whitelist enforcement is written to `server.properties` *and* applied to the
running server together, because writing only one is the classic way to have
a whitelist that quietly stops applying after a restart.

### When a loader download fails

Loader projects have bad days, and a node's own network can be the broken
part. There is a ladder instead of a hang:

```
the node downloads it from the loader's own project
  → BlessForge downloads it, checks the checksum the project
    publishes, and hands it to the node
  → say plainly what is broken, and which project
```

Only the last rung is a failure, and it names the project rather than
blaming the user. The server is left in place either way, so **Finish setup**
retries the loader without throwing away the port, the name, or anything
already uploaded.

The same ladder serves modpack installs and blank servers, so a fix to
either helps both.

### Review the client-only mods, before it happens

Client-only mods have to be inert on a server, but removing them silently is
how a working pack turns into a missing-dependency crash — and how a mod you
wanted vanishes with nothing to say where it went. So BlessForge shows you the
list first, with the evidence behind each call, and then **disables rather
than deletes**: the jar is installed as `<name>.jar.disabled`, tagged
*client-side* on the Mods tab with the reason it was flagged, and is one click
from being turned back on.

**The detector was rebuilt around scoring rather than switching.** The old one
asked three yes/no questions — does Modrinth say `server_side: unsupported`,
does `fabric.mod.json` say `environment: client`, is the name on a list. That
works for Fabric and is close to useless for Forge and NeoForge, which declare
no side at all: roughly half of every real pack was being judged on its
filename. Four sources that *do* work on every loader were added, and
everything is now weighed on one axis:

| Evidence | Why it works |
|---|---|
| **Package layout** | What fraction of a jar's classes live under a `client` package. A jar that is 100% `.../client/...` has nothing to run on a server, whatever its manifest says — and this is true for Forge, NeoForge and Fabric alike. Costs nothing: only the zip's central directory is read. |
| **Mixin targets** | Both ecosystems declare mixins per environment. A jar whose every mixin config is registered client-only is client-only. |
| **Client-only libraries** | A hard dependency on YACL, ModMenu, Sodium, Iris. A mod cannot be server-side and require a library that only exists on a client. |
| **Content shape** | `assets/` with no datapack content. Weak alone; useful next to the others. |

Three rules override the score outright, because each is a fact rather than an
inference: an operator decision always wins, a mod another *staying* mod
hard-requires is never removed, and the author stating `server_side: required`
outranks every heuristic here.

One exception to the second rule: **Sodium, Embeddium and Oculus** only ever run
on a client, so they are never protected, never re-enabled by boot repair and
never installed as a missing library. A mod that hard-requires one of them is a
client mod too, and goes with it (all the way up the chain). Only your own
allow list outranks this.

| Verdict | Meaning |
|---|---|
| **client-only** | Score at or above 70 — a declared environment, an all-client package tree, or several signals agreeing. Ticked by default; installed disabled. |
| **worth a look** | 30 to 69. Left for you to judge. |
| **protected** | Looks client-only *but another mod that is staying requires it*. Never disabled automatically (Sodium, Embeddium and Oculus excepted). |
| **fine** | Real server-side code. |

Every verdict shows **the points each piece of evidence contributed and the
sentence behind it**, so it can be argued with rather than only obeyed.

Every jar is checked against Modrinth **by SHA-1 of the file**, before anything
is flagged — not just the ones with suspicious names, and not by guessing a
project from a display name. That matters: the mods that take a server down are
the ones nobody thought to put on a name list. On a real 301-mod export, the
name list found two client mods and the hash check found six, four of which no
heuristic had suspected.

The same detector now also runs **against an instance that already exists**
(Diagnose → Client-only scan), which is where it matters most: that set
includes jars added by hand, jars from an import, and anything installed before
these checks existed. It reads every jar on disk, scores it, and offers to
disable what it finds — never deleting, and never touching anything another
mod requires.

Unticking the review means exactly that — the pack installs as published, with
nothing disabled.

### Decisions you only make once

The review is cautious, and cautious is sometimes wrong in both directions. A
mod whose author writes `server_side: unsupported` usually means "this adds
nothing on a server", not "this breaks one" — and a mod that declares nothing
at all can be pure client code that takes the server down on first boot.

So a decision made once is remembered, in **both** directions:

- **allow** — this is safe on a server, stop flagging it
- **block** — this is client-only whatever it claims, always disable it

Matched three ways, strongest first: the catalogue project id, the mod id out
of the jar, then the filename with its version stripped. Matching on the
project id is what makes a decision survive a rename; matching on the stem is
what makes it survive a version bump. Decisions are **global by default** —
the reason a mod is fine is a property of the mod, not of the server it
happens to be on — and can be scoped to one instance when they genuinely are
situational.

The list lives on the Settings screen, and exports and imports as JSON, so a
list built over months survives moving to another machine.

### Manage mods

- Icons, toggle switches, and the installed version shown next to a **Change…**
  picker listing every other build with its Minecraft/loader compatibility.
- **Dependencies are resolved and installed automatically**, recursively, with
  a preview you can untick. Mods already present — even under a different
  filename, even installed by a modpack — are detected so you never get two
  copies and a duplicate-mod crash.
- Add from **CurseForge or Modrinth**, filtered to the instance's loader.
- **Identify unknown jars** by hashing them: CurseForge murmur2 fingerprints,
  then Modrinth SHA-1, then the jar's own metadata. Works on servers that
  existed long before this app.
- **Every row says which side it runs on** — `client only`, `server only`
  or `both` — from the same scored evidence the install review uses, not from
  the name. A jar nobody has scanned yet says so rather than guessing, and one
  scan fills in the whole list.
- **Click a mod's name and its project page opens as a comic panel** —
  summary, the long description, categories, downloads, licence, links out,
  and which build fits this server. Clicking the toggle or the install button
  does not open it. Descriptions come from third parties, so they are never
  inserted as HTML and links inside them are dropped.
- Bulk enable/disable/delete, update checks, and whole-modpack version switching.

### Edit configs

Browse `config/`, `defaultconfigs/`, `kubejs/`, `scripts/` and the usual root
files, grouped by owning mod. World data and binaries are excluded from the
editor.

The editor is **beside the list, not on top of it**: click a file and it opens
in the other half of the tab with a line gutter and its type, size and line
count in the status line. Unsaved text survives switching to another file and
back — the row stays marked until you save it — and leaving the page with
unsaved work warns first.

### Troubleshoot

- **Checks** — EULA state and format, Java/Minecraft mismatch, client-only mods,
  low memory, mods that failed to install, and mods built for another game
  version. That last one is *verified* against what the publisher says the file
  supports, not guessed from the filename: `alexsmobs-1.22.9.jar` is not a
  1.22.9 mod, and a check that says otherwise on forty jars teaches you to
  ignore it.
- **Log analysis** — parses `latest.log` and the newest crash report for missing
  dependencies, duplicate mods, port conflicts, out-of-memory, wrong Java,
  mixin failures and client-only crashes. Where the trace names a jar, the
  finding names it too.
- **Deep scan** — downloads every jar, reads its declared dependencies and
  builds the graph, so missing and duplicate mods surface *before* a launch.
- **Crash attribution** — when a crash report exists, the whole of it is read
  and the jars it implicates are named, ranked by how directly the log points
  at each: a `-- MOD x --` failure block outranks a mixin failure, which
  outranks appearing in the stack trace. Each culprit carries the line that
  implicates it. Where the real cause is not a mod at all — a Java version the
  pack refuses to run on, say — it says so rather than blaming the first mod
  that noticed.
- **One-click fixes** — accept EULA, set Java, disable the offending mods,
  search for a missing dependency, or swap mods to a compatible version.
- **It tells you what it checked**, not just what it found. Every run reports
  the passes it ran and how many findings each produced, and says plainly when
  one could not complete — so a clean report means the checks ran and found
  nothing, rather than possibly meaning they never ran. Findings that several
  passes each notice are reported once.

### Mod Roulette

Set constraints — Minecraft version, loader, how many mods, how reckless to be,
which of nine categories to prefer or ban — then **pull the shrine rope**. It
resists as you drag it, snaps back when you let go, and scatters petals. (It is
also just a button, for keyboards and anyone in a hurry.) BlessForge
deals a **hand**: a specific set of mods drawn from the live CurseForge and
Modrinth catalogues, which it can then install as a real server and hand back
as a **CurseForge modpack zip** you can share or open in the CurseForge app.

Three things make it more than a shuffle:

- **A pull is reproducible.** Every roll carries a short seed (`QRT-8KM-4Z`).
  Re-enter that seed with the same constraints and you get the same hand,
  exactly — so a roll is something you can send to someone.
- **Every mod in the hand is verified, not assumed.** The catalogue's own
  version filter is looser than it looks: a file tagged 1.21 comes back for a
  1.21.1 query, installs without complaint, and takes the server down on
  first boot with a registry error naming nothing useful. So each pinned
  build is checked against what its publisher actually declares — the exact
  Minecraft version and a loader this server can run — and anything that
  fails is dropped **with a reason you can read**.
- **A short hand is topped up rather than shipped short.** Dealing generously
  once and truncating works only while few mods drop out; on a version the
  catalogues have half-updated to, a third of a 120-mod roll can fail
  verification and you would get 80 mods having asked for 120, with nothing
  saying why. Instead it deals in rounds — verify, count what survived, deal
  replacements for exactly the shortfall — and if the pool genuinely runs out
  it says so and says what to loosen. Still deterministic: the round number
  goes into the seed.

The odds panel is computed from the same facts the installer acts on: real
file sizes, download counts, how long since anyone touched the mod, and
whether it has a server-side code path at all. Mods whose authors state
`server_side: unsupported` are dropped before they reach the hand, matched by
file hash rather than guessed from a name. Alongside it, a compatibility
report says how many of the hand declare your Minecraft version explicitly,
how many are untagged libraries, and how many are alpha or beta builds
because no stable release exists yet.

Dependencies are resolved on top of the hand and do not count against your mod
count. Rows can be **held** through the next pull, or rerolled one slot at a
time.

### Terminal

A live console per instance, coloured by severity, filterable, with a command
box that types straight into the server. Following pauses when you scroll up
and resumes when you scroll back, so reading scrollback while the server is
chatty is actually possible.

The browser talks to the server's node directly, over a websocket opened with
a five-minute token the panel signs — lines arrive as they are written, with
no poll and no hop through the panel. A token opens one server's console on
one node, and only lets you type if your account may send commands.

### AI assistant (optional, off by default)

Points at an [Ollama](https://ollama.com/) endpoint **you** run. There is no
default: with `OLLAMA_URL` blank the assistant is off, its buttons say so, and
everything else in BlessForge works without it. (An earlier version defaulted
to somebody else's endpoint, which meant crash reports and mod lists went to a
third party nobody had chosen. That default is gone.)

To turn it on, run Ollama somewhere you control — ideally not on the box that
hosts the Minecraft servers, which needs its CPU for them — and point
BlessForge at it:

```bash
# on the Ollama host
ollama serve                       # listens on :11434
ollama pull qwen3:4b-instruct      # 2.5 GB
```

```dotenv
# BlessForge's .env
OLLAMA_URL=http://ollama-host.lan:11434
# OLLAMA_API_KEY=...   only if you put it behind an authenticating proxy
```

An Ollama on the same machine as BlessForge is the `OLLAMA_LOCAL_URL` option
in Settings → AI (in a container that has to be `http://host.docker.internal:11434`,
not localhost). Do not expose a bare Ollama to the internet: it has no
authentication of its own, so put it on the LAN or behind a proxy that checks
a token.

Three things it does:

- **Ask** — reads the deterministic findings plus the log and explains what is
  most likely wrong.
- **Review Crash Log** — reads the whole crash report, not a tail of it, and
  names the jars it implicates with the line that implicates each. The regex
  pass runs first and is passed to the model as evidence, so this still gives
  a useful answer when the endpoint is unreachable.
- **Review & Fix** — applies the fixes it is confident about, confined to the
  reversible half of the vocabulary: the EULA file, the Java version, the heap,
  and disabling mods the crash blames. Nothing is ever deleted automatically.

Deliberately constrained, because a small model is a good pattern-matcher and a
poor decision-maker:

- Its output is validated against a fixed action vocabulary; anything it
  invents is discarded, including filenames not present in your instance.
  Near-misses are reconciled against the real file list rather than thrown
  away — a small model reproduces a long jar name imperfectly.
- Actions are classified `safe` or `major`. Deleting mods, replacing versions
  and editing properties are **major** and need explicit confirmation; they are
  never in the automatic half.
- The deterministic checks run first and are fed in as evidence — the model
  explains and prioritises, it is not the detector.

The default model is `qwen3:4b-instruct` (2.5 GB, no thinking preamble,
reliable JSON, 256k context). If the endpoint is reachable but does not have
it, the **AI** pill in the header offers to pull it.

```bash
curl -X POST https://your-ollama-host/api/pull -d '{"model":"qwen3:4b-instruct"}'
```

**Prompt size is a real constraint.** The endpoint evaluates about 90
tokens/second and typically sits behind a proxy that allows 120 seconds to
first byte; streaming does not help, because nothing is emitted until the whole
prompt has been read. So the evidence is *selected*, not truncated — a 369-mod
inventory and a 67k crash report become a 7k prompt naming the six jars the log
actually mentions.

### Optimize for the machine

If an AI endpoint is configured you can let it **tune quietly in the
background** (`Settings → AI`). It does not open a chat: it folds a better
heap, GC and flag choice for the actual modpack into the numbers the
deterministic optimizer already produced. Everything it suggests is validated
and clamped — a heap it proposes can never exceed what the host can safely
give — and every failure path, including it being slow or unreachable, falls
back to the deterministic answer.

Silent does not mean unaccountable. The Tune screen shows an *ofuda* naming
the model and listing every value it moved, with the old number struck
through beside the new one, and it says so plainly when nothing was changed.


Reads the host's RAM and CPU and the pack's recommended RAM, then proposes:

- A **heap size** capped at what the host can actually give. A pack asking for
  8 GB on a box with 5 GB free will die at startup with no log, so the ceiling
  comes from the host — and it tells you when it had to overrule the pack.
- **JVM flags** (Aikar's set, adjusted for heap size and core count), each one
  individually toggleable with a plain explanation of what it does and why it
  was suggested.
- **server.properties** performance values — view distance, simulation
  distance, watchdog and chunk-write settings.

Nothing is applied until you pick it. Flags you untick stay untouched.

The same tab also carries:

- **The server port.** Written to `server.properties` *and* the server's own
  record together — setting only one leaves the server running but permanently
  displayed as offline. It refuses a port another server already claims
  (unless you override), and warns when the port falls outside
  `GAME_PORT_RANGE`, the range a node's edge forwards, where the server would
  run but be unreachable.
- **Add-on ports, without asking.** Each start, the node reads the server's
  folder for add-ons that open a port of their own — Geyser (Bedrock
  players), Simple Voice Chat, Plasmo Voice, Dynmap, BlueMap, squaremap, a
  separate query port — and publishes those next to the game port, saying so
  in the console. One that has not run yet gets its default port. If
  something else on the machine already holds one, the server starts without
  it and the console says which file to change. RCON is never published.
- **The whole of `server.properties`**, every key editable, grouped and typed:
  toggles for booleans, dropdowns for enums, number fields for integers, with
  a short note on what each one does. Keys your mods add are shown too rather
  than hidden. `server-port` is deliberately read-only here and points at the
  port control above, so the two can never drift apart.

---

## How it fits together

```
  browser ──https──▶ control plane: the panel API + a worker
                       │   Postgres (accounts, servers, audit)
                       │   Redis (the job queue)
                       │
                       └──node token, over WireGuard──▶ node agent ──▶ Docker
  browser ──console websocket, file transfers (panel-signed token)──▶ node agent
```

- **The panel** (`app/`) is the UI and the API. It owns the desired state of
  every server in Postgres, and signs short-lived tokens that let a browser
  reach one server's console or one file on its node.
- **The worker** (`app/worker.py`) runs installs and other long jobs off a
  Redis queue, so a panel restart does not kill an install half-way.
- **The node agent** (`agent/`) runs on each machine with game servers. It
  runs every server in its own container — memory, CPU and process limits,
  every capability dropped, a read-only root filesystem, only the server's
  own folder mounted — and refuses to start one that breaks those rules
  (`agent/containers.py: assert_safe`). It restarts crashed servers itself
  and reports crash loops. `dev/agent/README.md` has the details.
- **Templates** (`templates/`) say how each loader installs, starts and boots.

## Setup

### 1. Get a CurseForge key

<https://console.curseforge.com/> → API Keys. No key ships with BlessForge:
every operator needs their own, and a commercial host needs one issued in the
business's name for that use.

### 2. The control plane

```bash
cd deploy/control-plane
cp .env.example .env
$EDITOR .env        # POSTGRES_PASSWORD, BLESSFORGE_SECRET, PUBLIC_API_URL, the key
docker compose up -d
```

That is the panel, a worker, Postgres and Redis, with the panel published on
`127.0.0.1:8710` only — put a TLS-terminating reverse proxy in front of it.
`BLESSFORGE_SECRET` encrypts the node tokens and the browser-signing key; keep
it, because losing it means registering every node again.

### 3. A node

1. `POST /api/admin/nodes`, as an admin, registers it (there is no screen
   for nodes yet — the admin views are WP-08). The answer holds the node's
   agent config, **once** — it contains the node's token.
2. On the node (Linux, Docker, WireGuard to the control plane): save that as
   `/etc/blessforge-agent/agent.toml` (root, mode 600) and install the agent
   with the steps in `agent/systemd/blessforge-agent.service`. It pulls the
   runtime images its servers need itself (CI publishes Java 8, 17, 21 and
   25), and builds one from `agent/images/` when it cannot pull it;
   `agent/images/build.sh` builds all four for a registry of your own.
3. `systemctl enable --now blessforge-agent`. The node reports in and shows
   as online; servers can now be created on it.
4. `apt install restic` (0.14 or newer: Debian 12 and Ubuntu 24.04 have it),
   for the backups kept off the machine. config's Backups tab says which
   machines have it.

A node registered over `https` (the default) is reached with **mutual TLS**
(`app/nodetls.py`). The panel keeps a small certificate authority of its own,
used for nothing else, and the config it hands out carries the agent's
certificate (for the node's address only, for serving only), its key and that
authority. The agent then refuses any caller without the panel's own
certificate before reading a byte of HTTP, and the panel accepts only that
authority's certificate for that address; the node token is still required
on top. Certificates last 825 days. The panel renews its own by itself; for
an agent's, **Nodes → New certificate** shows three `tls_` lines to put in its
`agent.toml` (the old one keeps working until it ends), and the staff alerts
say when one has 30 days left. The bundled agent of the one-box install is
reached over plain HTTP inside the Docker network, as before.

A few `agent.toml` settings change how a node behaves; the rest have
defaults that are right for a Linux node running Docker (`agent/config.py`).

| Setting | Default | Meaning |
|---|---|---|
| `max_concurrent_boots` | `2` | Servers booting at once; the rest wait their turn ("Waiting to start") |
| `boot_timeout` | `900` | Seconds a boot holds its slot at most |
| `max_concurrent_installs` | `2` | Installs at once, apart from boots |
| `memory_mode` | `"hard"` | `"soft"`: a reservation and no hard memory limit, Crafty-like. Self-hosted only, never on a node that hosts others: such a node cannot have a commercial pool, and no sold server starts on it |
| `refuse_overcommit` | `false` | Refuse a start that commits more memory than the node has, instead of asking |
| `sold_dns` | `["1.1.1.1", "9.9.9.9"]` | The name servers a sold server is given. Public IPv4 addresses only: the agent refuses to load with a private one, since a sold server cannot reach it |
| `sold_subnets` | `"10.213.0.0/16"` | Where each sold server's own network takes its addresses, a /29 each. A private IPv4 range of /24 or larger that nothing else on the machine or its network uses; a block Docker says overlaps something is skipped |
| `ping_host` | *(blank)* | Where player pings go. Blank: the game address, or this machine (`host.docker.internal` for an agent in a container) |
| `disk_quota` | `"auto"` | How each server's disk limit is kept. `"auto"`: by the kernel where the servers' filesystem has project quotas on (XFS mounted with `prjquota`, or ext4 with its `project` and `quota` features, mounted with `prjquota`; Linux 5.14+, the agent as root), else by the watchdog alone. `"kernel"`: the same, but its absence is an error in the log. `"watchdog"`, `"none"` |
| `game_seccomp` | `true` | Game containers run under BlessForge's seccomp profile: Docker's own, less the calls that move a file out of its disk quota. Off only for a Docker that refuses it |

**Disk limits the kernel keeps** (`agent/quotas.py`). Each server folder is a
quota project of its own, with a hard limit a little above its plan's disk
(a tenth more, at least 512 MB): past it the kernel refuses to write, so one
server can never fill the machine. The plan's own limit is still kept the
gentle way: the watchdog warns in the server's console and stops it, now
reading the kernel's count every minute instead of walking the folder. A
server's own code cannot step out of its project: the two `ioctl` requests
that would do it are refused by the containers' seccomp profile
(`agent/seccomp/game.json`, made by `dev/tools/make_seccomp.py`). The
dashboard's Machines tab says which way each machine keeps them, and why not
by the kernel. To have them on a node, put `/srv/blessforge` on an XFS
filesystem mounted with `prjquota` (or ext4 as above) before registering it.

### Trying it on one box

The root `docker-compose.yml` runs the whole control plane on one machine
with `ENGINE=mock` — servers in memory, nothing real started — which is
enough to try the interface. It is also what CasaOS imports:

```
ghcr.io/chargeyxd/blessforge:latest          the panel, the worker and the bundled agent (amd64 + arm64)
ghcr.io/chargeyxd/blessforge-agent:latest    the node agent alone, for a node of its own (amd64 + arm64)
ghcr.io/chargeyxd/blessforge-runtime:javaN   game servers, Java 8/17/21/25, pulled by the agent
```

**On CasaOS** — App Store → **Custom Install** → **Import** → paste the
contents of `docker-compose.yml` → set your CurseForge key (base64-encoded,
see below) as `CURSEFORGE_API_KEY_B64` → install.

**From a checkout** (runs your working tree instead of the published image):

```bash
git clone https://github.com/ChargeyXD/BlessForge blessforge
cd blessforge
cp .env.example .env
$EDITOR .env
docker compose up -d --build
```

`docker-compose.override.yml` is what makes that work: Compose picks it up
automatically from a checkout, swaps in `build: .` (and `build: ./agent` for
the agent) against the same image tags, and reads `.env` in `raw` format so a
CurseForge key containing `$` survives. CasaOS never sees the override file — it imports `docker-compose.yml` alone.

> **Where the key comes from.** Only from your own environment: `.env` (read
> in `raw` format from a checkout), a Docker secret named by
> `CURSEFORGE_API_KEY_FILE`, or `CURSEFORGE_API_KEY_B64` in the CasaOS dialog.
> It is never in a tracked file.
>
> **In the CasaOS dialog, pass the key as base64.**
> CurseForge keys are bcrypt-style and contain `$`. Compose expands `$name`
> inside an `environment:` block, and CasaOS un-doubles `$$` when it stores an
> imported compose before handing it back to Compose, which expands it *again*
> — no amount of doubling survives both, and the key arrives truncated with
> every call 403ing and no error that says so. `CURSEFORGE_API_KEY_B64` has no
> `$` in it and passes through untouched. To use a different key:
> `echo -n '<your key>' | base64 -w0`. A plain `CURSEFORGE_API_KEY` still works
> if you would rather fight the escaping.

> **Why the cache is a named volume, not `/DATA/AppData`.** CasaOS creates
> bind-mount directories as root, but the container runs unprivileged as uid
> 1000 and could not write there — every download would fail to cache with a
> permission error. Docker seeds a fresh named volume with the image's own
> ownership, so `blessforge-cache` just works.

Anything still missing is listed in a banner at the top of the app.

### Several addresses (a public install)

A box on a home network is one panel on one address, and nothing below is
needed for it. An install that strangers can reach is split across six
addresses, each a front door onto one part of the system:

| Address | Door | Who |
|---|---|---|
| `example.com` | `home` | Anyone. The public site; nobody signs in |
| `console.example.com` | `console` | Customers |
| `panel.example.com` | `panel` | The owner, admins and friends: the house's own servers |
| `config.example.com` | `config` | The owner only |
| `dash.example.com` | `dash` | The owner and staff |
| `support.example.com` | `support` | The owner and staff |

`deploy/doors/` has a Caddyfile and a compose overlay that run it:

```bash
cp deploy/doors/.env.example deploy/doors/.env && $EDITOR deploy/doors/.env
docker compose --env-file deploy/doors/.env \
    -f docker-compose.yml -f deploy/doors/docker-compose.yml up -d
```

Then ask it whether the walls are standing. `deploy/doors/check.py` is one
file with no dependencies; it walks the running install from the outside and
says what held:

```bash
python3 deploy/doors/check.py --domain example.com             # from your LAN or VPN
python3 deploy/doors/check.py --domain example.com --outside   # from anywhere else
```

Run the second one from a phone hotspot or a rented server before you trust
"LAN and VPN only": rootless Docker and Docker Desktop hand Caddy every
connection from one internal address, and the private names are then open to
everyone. If `--outside` reaches them, run Caddy on the host network or on
the machine itself. On a new install it can also walk the first run, from the
setup code to an owner with two-factor on (`--new-install-code`; the top of
the file says how). The same walk runs against a real Caddy and both
processes on every push (`.github/workflows/tests.yml`).

Two things about where a visitor seems to come from. The front doors are
published on **IPv4 only**: the network Caddy sits on has no IPv6, so Docker's
own proxy would carry every IPv6 visitor in from one local address, and "LAN
and VPN only" would then mean the whole IPv6 internet. Do not publish them on
IPv6 until that network has an IPv6 range of its own. And whatever that proxy
does hand over is never let in to the private names, whatever
`BF_PANEL_NETWORKS` and `BF_STAFF_NETWORKS` say, so on the install's own
machine `https://panel.…` through `127.0.0.1` answers nothing: use the
machine's LAN address (which is what the names point at anyway), also for
`check.py --ip`.

What that changes, and why (`app/surfaces.py` has the long version):

- **One codebase, two processes.** `BLESSFORGE_SERVE=public` answers `home`
  and `console`; `private` answers the other four. The public process does
  not load the private doors' routes at all, so there is no admin API there
  to find a hole in.
- **A session belongs to one address.** Each door has its own host-only
  cookie (`__Host-bf_<door>` over HTTPS). Signing in at the panel does not
  sign you in at config, and a script on one address cannot use another's
  session.
- **Two kinds of account that never cross.** House accounts (the roles you
  already have, plus `billing` and `support` staff) and customer accounts. A
  customer cannot sign in at the panel, nor the owner at the console; the
  right password at the wrong address is answered exactly like a wrong one.
- **An owner.** One admin (more if you choose) is the owner: the only
  account `config` opens for, and the only one that can change another
  owner. The Gate → Keepers has the control; it asks for your password again.
- **No shipped password.** With addresses set there is no `admin` /
  `password`. The first start prints a one-time setup code in the log
  (`docker logs blessforge`), and whoever enters it at the panel address
  chooses the owner's name and password.
- **The public addresses stay shut** ("not open yet") until an owner has
  turned two-factor sign-in on.
- **Requests are checked for where they came from.** Every change needs the
  `X-BF-CSRF` token the page reads from `/api/auth/session`, and is refused
  outright if another address's page started it. API tokens (`Authorization:
  Bearer`) are not affected, and work at the panel address only.
- **Forwarded headers are believed only from the proxy** named in
  `TRUSTED_PROXIES`.

The panel address behaves as it always has. The config address has its first
screen (memory, below); the other four serve a small sign-in page each until
their own interface is built.

### Whose memory is whose

A machine that runs both your own servers and servers you sell has its memory
shared out once, by the owner, at the config address:

```
installed, as the machine's agent reports it
- kept for the system        Linux, Docker, the agent (and the panel, on one box)
- safety headroom            handed to nobody
= shared out
    the house pool           your own servers, and your friends'
    the commercial pool      whatever is left: what may be sold
```

Which pool a server draws on is decided by what it is (a customer's server is
commercial, everything else is the house's), never by anything a request
says. The rules (`app/pools.py` has the long version):

- **Sold memory is never promised twice.** Every sold server's whole
  container (not just its Java heap) is counted when it is created or
  enlarged, running or not, so all of them can run at the same time. Two
  orders for the last gigabyte cannot both fit: the check runs with the
  machine's row locked.
- **Your own servers share the house pool.** You may have more of them than
  fit at once; what is checked is each one against the pool, and at every
  start the ones running. Past the pool a start is refused. It becomes a
  "start anyway" question only on a machine whose kernel holds the two pools
  apart, where the squeeze can only land on your own servers.
- **The machine has the last word.** The agent checks its pool at every
  start, including its own auto-starts and restarts after a crash, so a start
  the panel never saw is held to the same sums. A "start anyway" covers that
  one start and nothing after it.
- **Repair stays inside the pool.** After an out-of-memory kill it grows one
  of your containers only as far as the house pool goes, and never grows a
  sold one: that server's size is what was bought, so its heap is fitted
  inside it instead.
- **A pool cannot be set smaller than what its servers hold**, and the answer
  names the servers in the way. Nor can the house pool be made smaller than
  what is running in it at that moment: stop a server first. A machine whose
  containers have no hard memory limit (`memory_mode = "soft"`) cannot have a
  commercial pool.
- **Changing the split takes the owner, at the config address, with a new
  two-factor code**, and is written to the audit log with the old figures and
  the new. The machine's size is never typed in: its agent is asked.

A machine nobody has shared out behaves exactly as it did before: all of it is
for your own servers, with the old "start anyway" question against its RAM,
and nothing on it can be sold. At the panel, the memory meter of a shared-out
machine shows the house pool only.

#### Having Linux hold the two apart

The sums above are enough to never oversell. One more step lets the kernel
itself keep each side inside its share, and that is what makes "start anyway"
safe to offer: run this once on each machine that runs servers, as root.

```
sh deploy/pools/install.sh --show      # prints everything it would install; changes nothing
sudo sh deploy/pools/install.sh        # --state DIR if the agent's state is not in the standard place
```

It needs systemd, cgroup v2 and Docker on its systemd cgroup driver (what a
current Debian or Ubuntu with Docker gives you). It installs two systemd
slices, one per pool, and a small root-owned unit that sets each slice's
memory ceiling (and no swap, and the CPU weights) from the split whenever it
changes. `--remove` takes it all out.

Who does what is deliberately narrow:

- **The agent never writes a cgroup and never makes a privileged container.**
  It writes the split as seven `name=number` lines in its state folder, asks
  Docker to put each server's container under its pool's slice (one of exactly
  two names; any other is refused by the same check that refuses a privileged
  container), and **reads the ceilings back from the kernel** before it says
  they hold. An agent in a container gets the machine's cgroups mounted
  read-only for that (`docker-compose.yml` does it).
- **The root unit trusts nothing in that file.** It is never run or sourced;
  anything but those seven lines, exactly, changes nothing and is never
  printed; the only thing done with the numbers is `systemctl set-property` on
  the two slices named in the script. The most the file can say is how large
  the two ceilings are.
- **The config screen says which it is** for each machine: "kernel holds the
  two apart", or "counted at every start" with the reason in a sentence (the
  installer was not run, servers started before it need a restart, the agent
  cannot see the cgroups, cgroup v1).

With the kernel holding the pools, a house start past the house pool is a
"start anyway" question. Confirmed, your own servers may together be allowed
more than the house pool holds; if they all use it, Linux squeezes or stops
one of *them*. A sold server is never started past its pool, and nothing the
house does reaches its memory. Without the installer nothing is worse than
before: the start is simply refused.

### Customers, and the servers they are given

A customer is somebody with an account at the **console** address. They are a
different kind of account from yours and your friends': a customer cannot sign
in at the panel, and none of you can sign in at the console.

**How an account is made.** The owner invites an address from the config
address (Customers, with the page unlocked: see below), or, with new accounts
switched on, anybody may ask for one at the console. Either way the address is emailed a link that works once, for
two days, and the password is chosen on the page it opens. No account and no
password exist for an address until somebody who can read its mail has been
there, and nobody else ever sets or sees the password. A forgotten password
is the same: a link, good for one hour, and setting the new one signs every
device out. The pages never say whether an address has an account. Wrong
passwords make the next try wait (a minute at most) rather than lock a
customer out, and each account can see and sign out the browsers it is
signed in on.

This needs mail. Any SMTP service will do: set `MAIL_FROM` and `SMTP_HOST`
(and `SMTP_USER` / `SMTP_PASSWORD` if it wants them). Without it the console
still signs existing customers in, and the config address says what is
missing.

**How a customer comes to have a server.** Until billing exists, by hand: at
the config address the owner gives an account *room for one server*, of one
size, on one machine, with a new two-factor code. That memory is taken out of
what the machine has left to sell from that moment, whether or not the
customer has made the server yet, so nothing is ever promised that could not
all run at once. The customer then makes the server at the console: they
choose its name, its kind (Paper, Fabric, ...) and its Minecraft version, and
nothing else. Its size, its machine, its port and whose it is come from the
room they were given. They can start, stop and restart it, read its console
and type commands, and start it over from nothing in the same room. The owner
can take unused room back, or end a server (both with a new code). What else a
customer can do with it is under "What a customer can change" below.

**Who sees what.** A sold server answers its own customer, at the console
address, and nobody else anywhere: not another customer, and not the panel,
whose lists, searches, logs, jobs, status page and live feed do not contain
it even for the owner. The owner sees that it exists (whose, how large, on
which machine) at the config address, and can end it there. A customer is
never shown the machine's name, a folder on it, another server, or how much
memory is left. Asking for somebody else's server gets the same "not found"
as asking for one that does not exist.

**What a customer can change.** A sold server's page at the console has the
house panel's own tools, opened one route at a time and kept inside the server:

- **Files**: browse, edit, make, rename, move, delete, pack into a zip, unpack,
  download, and upload. An upload goes to the machine as it arrives (the
  console keeps nothing on its own disk), at most two at once, and never into
  a world folder; the server's disk limit refuses what would not fit.
- **Settings and config files**: `server.properties` key by key (its port is
  set by the plan and cannot be changed), and the config files of the server,
  its mods and its plugins.
- **Players**: who is on, kick, ops, whitelist, bans and banned addresses.
- **Mods or plugins**: search CurseForge, Modrinth and Hangar, add with what
  comes with it, update, switch on and off, remove. The add-on lookups
  (updates, dependencies, identifying jars) count toward the catalogue's
  allowance of searches per ten minutes.
- **World and backups**: start parts of the world over (with a new seed or the
  same), back it up, restore, download a backup, and choose how many to keep,
  up to the number the plan allows (three unless the plan says otherwise; a
  plan can allow none).
- **Schedules**: restarts, stops, starts, commands, messages, backups, chained
  steps.
- **Activity**: what was done to the server, by the customer, a schedule or
  the server itself.
- **Manage**: rename it, change its kind or Minecraft version (stopped first;
  an older version asks twice), start over.

Not given to customers on purpose: the heap and Java flags (the agent fits the
heap to the plan's memory), ports and add-on ports, new servers outside an
order, racks, and Mod Roulette. A server not being paid for is read only; one
stopped after an abuse report keeps its tools closed. Version changes, world
resets and backups by hand are limited per hour.

**A sold server's memory.** A sold server has the memory that was bought,
not a megabyte more or less: that figure *is* its container's limit, with no
swap beside it. Java's heap is a share of it and not an extra on top, because
a JVM needs memory outside its heap (threads, metaspace, the JIT, native
buffers, more with every mod), and a container whose heap is its whole limit
is killed under load with no Java error at all. The machine's agent decides
the share (`agent/memory.py`):

- **The heap is fitted at every start**, to the largest that leaves Java its
  room for the mods in the folder at that moment. It is set where the JVM
  reads it: in the startup command, or in `user_jvm_args.txt` for Forge and
  NeoForge. A larger heap is brought down, a smaller one somebody chose is
  left alone, and a server moved to a bigger size gets the bigger heap at its
  next start with nobody editing a flag. The first lines of the console say
  how the memory is split.
- **What Java takes outside the heap is bounded too**: its direct buffers to
  the room that is left (`-XX:MaxDirectMemorySize`), and glibc to two malloc
  arenas (every game container, yours as well).
- **Before the limit, a warning; at the edge, a proper restart.** The agent
  watches what each server holds that the kernel cannot take back, which is
  not the figure with the file cache in it. With about 3% of the server left
  the console says so. With about 1.5% left the players are told, the server
  is stopped the way a person stops it, with its world saved, and started
  again with a heap one step smaller.
- **If the kernel kills it anyway** (memory taken in one gulp is gone before
  anything can look), the server is started again by itself, its heap gives
  one step back (down to half the server, and no further), and its console
  and its customer's page say what happened in words they can act on. Three
  kills in ten minutes and it stays down, as any crash loop does. Pressing
  stop while it is down means it stays down.

Your own servers keep the heap you typed and the container that follows it.
Of the above they get the warning only, unless one asks for the saved restart
as well (Rules, "When it is almost out of memory").

Optional: [Cloudflare Turnstile](https://www.cloudflare.com/application-services/products/turnstile/).
With `TURNSTILE_SITE_KEY` and `TURNSTILE_SECRET` set, asking for an account or
a new password needs its "are you a person" check, and after too many wrong
passwords passing it stands in for the wait. Only then, and only at the
console address, are the pages allowed to load Cloudflare's script; once
somebody has signed in the page is loaded afresh without it.

### What a sold server can reach

A customer runs their own code on your machine: a plugin, a mod, a jar they
uploaded. The container already keeps that code away from the machine's files
and from other servers' folders. This is the other half: what it can reach
over the network.

A sold server may **be reached by its players and reach the internet** (to
download what it installs, to check a player's account). It may reach nothing
else: not the machine it is on, on any of its addresses; not another server,
yours or another customer's; not your home or office network, a VPN, or a
cloud provider's metadata service (every private, link-local and reserved
range); not IPv6; and not port 25 anywhere, so a rented server cannot be made
to send mail. Your own servers are not changed by any of this.

Two things make it so, and only one of them needs root:

- **The agent** puts every sold server (and its installer) on a Docker
  network of its own, `blessforge-sold-<its id>`: one container on it, a
  small block of addresses out of `sold_subnets`, container-to-container
  traffic off, and name servers that are public (`sold_dns`). Its bridge is
  named `bfs-` and a hash of the id, which is what the firewall table
  matches. Which network a container gets is decided by what the server is,
  never by a request, and the same check that refuses a privileged container
  refuses a sold server on any other network, another customer's included.
  The agent makes each network itself, refuses a look-alike with other
  settings, removes a server's network when the server is deleted, and at
  its own start removes any that a delete cut short.
- **The owner** loads the firewall table that closes the rest, once on each
  machine that will run sold servers:

  ```
  sh deploy/net/install.sh --show      # prints everything it would install; changes nothing
  sudo sh deploy/net/install.sh
  ```

  It needs systemd and nftables (the `nft` command). It installs one script
  and a systemd unit with a timer; `--remove` takes it all out. The script
  takes no input at all: no file is read and nothing comes from the agent or
  the panel, so the worst a compromised agent can do to it is nothing. The
  rules are a table of their own (`inet blessforge_sold`) about the sold
  networks' bridges (`bfs-*`) and nothing else. Docker's rules and a firewall you
  already run are not touched, and it holds whether Docker writes its rules
  with iptables or nftables. The table is loaded before Docker at boot and
  put back every minute, in case something flushes it.

**How much it may send.** What a sold server starts itself is limited, per
server: 25 new connections a second (100 at once), and 5 MB a second sent on
the connections it opened (25 MB at once). Past either, packets are dropped:
a burst of connections is slowed to the limit (each waits for its retry a
second later) rather than failed. Its players are not
counted: answering them is as fast as the machine allows. A server doing its
job comes nowhere near either; one used to flood somebody does.

**The agent does not take anybody's word for it.** Before a sold server is
installed or started it runs two throwaway containers on a network of the
same kind (`blessforge-sold`, bridge `bfs-probe`), as
locked down as a server's, and has one try four connections: to an address
the table refuses at once, to one it drops, to the machine itself, and to the
other container. Only "refused, nothing, nothing, nothing" counts as closed
(for the other container, "not even found" is nothing too).
Anything else, including no table, half a table, a different firewall or a
network that somebody changed, means **no sold server is installed or started
on that machine**, by a customer, by the panel, or by the agent's own
auto-start. A good answer is believed for five minutes and a bad one for
twenty seconds.

What each side is told:

- **The customer**: that the server cannot be started just now and that it is
  on your side, not theirs. Never why, and nothing about the machine.
- **The owner**, at the config address (Memory): for each machine that sells,
  "walled in, checked from inside *n* minutes ago", or the reason in a
  sentence, with **Check again**. Room for a server cannot be granted on a
  machine whose wall is not up, a machine's memory cannot be shared out by
  an agent too old to check, and each refusal is in the audit log.

What it does not do, so that nobody assumes it:

- A sold server that is **already running** is not stopped when the table
  goes missing. The timer puts the table back within a minute; until then
  the config address says so, and nothing new starts.
- A sold server cannot reach **its own public address** when that address is
  a private one (a machine behind a home router). Players are not affected;
  a plugin that calls its own server by its outside address is.
- Customers still get **one port**, the game's. Voice chat, Bedrock and web
  maps need ports of their own and are not open to them yet.
- The limits on what a server sends are per server, not per customer: a
  customer with several servers has each one's.
- An agent on the development-only process runtime isolates nothing, and the
  config address says that instead.

### Running the business: the config address

Everything that decides what is sold, to whom and for how much is set at the
**config** address, by the owner and nobody else. None of it needs a restart
or a deploy. (A visitor sees the plans on the home page and orders from
there; a customer pays on Stripe's page, gets it the moment Stripe
says the payment arrived, keeps it for as long as the renewals are paid, can
cancel it, can change its plan, can take a first order back or withdraw from
it; the owner can refund and answer chargebacks; tax is Stripe Tax's, checked
here before anything is sold. Live mode takes orders once the business's
name, address, email and tax country are set and, with tax collected, Stripe
Tax is ready there.)

**Two locks.** The config, dashboard and support addresses do nothing for an
account without two-factor sign-in except offer to set it up, the owner's
included; the panel offers it under Settings. Signed in, the owner *reads*
everything, and *changes* nothing until the page is unlocked with a new code
from the authenticator app, which lasts ten minutes and can be locked again by
hand. A few changes ask for a code of their own every time, unlocked or not:
a key, the switch between Stripe's test and live modes, anything about staff,
a machine's memory split, giving a customer room and ending their server.
Five wrong codes in a row end the session.

**Plans, prices and coupons.** A plan is a size (memory, CPU, disk, backups,
databases). It has a price per currency and billing term, and a price is never
edited: saying what a plan costs from now on retires the old price and makes a
new one, so whoever pays the old one is not moved and the past stays readable.
A plan or coupon that was ever used is taken off offer, never deleted. A
coupon takes a percentage or an amount off, and no discount can bring a price
under the **floor**, one setting, which is held when a coupon is made and again
when one is used. A coupon says how many payments it comes off: the first
only (the default), the first few, or every one. Room can be given to a
customer by plan, and they keep the size the plan had on that day.

**Settings.** Whether checkout is open, Stripe's mode and publishable keys,
tax, which countries are sold to (none until you choose; one button fills in
the EU), how many unpaid orders an account may have at once, how long a
server is kept after a payment fails, and whether anybody may ask for a
customer account. Live mode is refused until the live keys are in place.

**Mail.** A mail server set here stands in for the `SMTP_*` variables, and the
two are never mixed: a server typed at config never gets the environment's
password. Each mail a customer receives has a built-in text, and the owner can
write their own (a text that loses its link is refused) or go back to the
built-in one. A test mail says whether the server took it.

**Announcements and maintenance.** One line of plain text at the top of the
console and the home page, from when to when, shown exactly as typed.
Maintenance mode is a banner and a closed checkout; servers keep running.

**Legal documents.** Terms, privacy, acceptable use and refunds are published
as numbered versions. A version is never edited or removed, so what somebody
agreed to on a given day can always be shown.

**Keys.** The secrets (Stripe's, the mail password, Turnstile, CurseForge, and
slots for DNS and backup storage) are sealed with a key derived from
`BLESSFORGE_SECRET` when they are saved, and no page or route gives one back:
the screen shows that a key is in place, since when, and its last four
characters. One set here stands in for its environment variable.

**Payments.** Stripe has a test mode and a live mode, and each is connected
on its own: save that mode's secret key under Keys, then press **Connect**,
which asks for a new code. Connecting asks Stripe whose key it is and registers
one address there for payment notices, the console's
(`/api/hooks/stripe/test` or `/live`), for exactly the kinds of notice
BlessForge acts on. The signing secret Stripe answers with goes straight into
the sealed store; nobody copies it by hand and no page shows it. Connecting
again when all is in order changes nothing, and repairs what is not (the
address moved, the secret is gone, an earlier attempt was cut short) without
ever leaving two addresses behind. A key that belongs to a different Stripe
account is refused once anything has been made with the first. A restricted
key works if it may manage webhook endpoints and read events.

**Payment notices.** A browser is never believed about money: what opens,
renews or takes back a server is a notice from Stripe. The address they come
to is the one route here that is called by a machine that is not ours, so it
takes nothing on trust. The body is capped in size, its signature is checked
on the exact bytes with that mode's secret and must be less than five minutes
old, and a notice that disagrees with its address about test or live is
refused. A caller that is refused is told nothing about why. A notice is
stored under Stripe's own id for it, so one delivered twice is one notice,
and Stripe is answered at once. It is applied afterwards by a worker in
every process: at most one notice per customer at a time, each tried again
with growing pauses for about two days if it cannot be applied, then left as
failed in the log on the Payments page, where the owner can run it again.
Every hour Stripe is asked what it could not deliver, and after a new address
is registered what the last three days held, so an outage on either side
loses nothing. What a notice said holds names and addresses: it is in no page
and no log line, and is blanked ninety days after the notice was dealt with.
Calls the address refuses are counted (the Payments page shows how many, and
when the last came); twenty within ten minutes tell the owner, at most once an
hour, and so does a notice that is given up on after all its tries.
Stripe publishes the addresses its notices come from; limiting the notice
address to them at the proxy is a sound extra, and not what BlessForge relies
on.

**Orders.** A customer picks a plan at the console, sees what it comes to
(a discount code is typed there, not at Stripe), ticks the documents in force
and presses **Pay**. Room on a machine is kept for them at that moment, out of
the same sum every allowance is counted in, so two people can never be sold
the last gap. Only then is Stripe asked for a payment page, on Stripe's own
site: no card is ever typed into a BlessForge page, and no Stripe script runs
on one. The page is open for half an hour. The order becomes **paid** when
Stripe's signed notice says so, or when BlessForge asks Stripe itself (the
waiting page does, at most twice a minute, so a lost notice costs seconds),
and never because a browser came back saying so. Before a payment is believed
the page has to be the one made for that order: its number, the mark BlessForge
put on it, its customer and its currency. An unpaid order gives its room back
by itself, but only after Stripe has confirmed the page is closed, so a payment
made in the last second is not lost; one that arrives after the room went to
somebody else is refunded in full, and the customer is told. What was agreed
(the plan as it was, the price, the discount, each document's version, the
time and the address it came from) is kept with the order. **Pay** can be
pressed a dozen times an hour by one account, and thirty times by one network
(an IPv4 address, or an IPv6 /64) across all the accounts it signs in to:
room kept for orders nobody pays is room nobody can buy. The **Orders**
section lists every order and what became of it, marks the few that need a
look, and says per mode what, if anything, stands between the shop and an
order being taken.

**Renewals and missed payments.** Stripe charges each subscription again
every term. BlessForge keeps its own record in step: on every notice Stripe
sends about one, and once a day for each whether anything was heard or not, it
reads the subscription from Stripe with its own key and makes the record, the
room and the server match what Stripe says now. A renewal that is paid moves
"paid until" and mails nobody (the receipt is Stripe's). A payment that is
missed gives the subscription three dates, worked out once from the owner's
timings (Settings, under Selling): when the server is suspended, when the last
warning goes out, and when it is deleted. The customer is mailed the dates and
where to pay, and the console shows them with **Pay now**, which goes to
Stripe's page for that invoice. A date that was told never comes sooner,
whatever the settings become: only the owner moves one, only later, with a
fresh code (**More time** on the **Subscriptions** page), and the customer is
mailed the new one. Paying at any time before the deletion puts everything
back at once.

A suspended server cannot be started by anybody or anything. The panel refuses,
and so does its machine (which restarts crashed servers and starts servers at
boot by itself, so it is told); nothing can be made in its room; and one found
running is asked to stop, then killed if it has not two minutes later. Its room
keeps its place in the pool, so paying finds it there, and its files are kept
until the deletion. Nothing is suspended or deleted unless Stripe was asked
that minute and said it is still unpaid: while Stripe cannot be reached, both
wait. Deleting goes in an order that cannot take money for nothing: the waiting
invoice is voided first (if it turns out to have been paid, nothing is taken
down), then the subscription is ended at Stripe, then the server and its files
are deleted, and last the room goes back to the pool. A step that fails is
tried again every minute, and the owner is told if one still stands an hour
after its time. The **Subscriptions** page lists every subscription, where its
clock stands, and **Compare**, which reads one from Stripe now.

*In Stripe, once:* under **Billing > Revenue recovery > Retries**, set what
happens when all retries for a payment fail to **leave the subscription
past-due**. BlessForge's dates, not Stripe's retries, decide what becomes of a
server. A subscription Stripe cancels can never be paid for again: its server
still goes on the dates already told, and the owner's log says what to change.
"Mark as unpaid" works like past-due. "Pause" stops the clock (BlessForge has
no rule for a paused subscription, so it takes nothing away and tells the owner
once), which is why it is not the setting to choose.

**Billing at the console.** A customer's **Billing** page lists each of their
subscriptions: the plan, what each term costs, until when it is paid, what it
is paid with, and their invoices. **Cancel** asks Stripe to end the
subscription when its paid time is up; the server runs until then, the
customer is mailed the date, and **Resume** takes it back until that date.
When it ends, its memory goes back to the pool at once and its server is
**kept**: stopped, unable to start, with all its files, until a date worked
out from the same timings as a missed payment's (the time a suspended server
is kept, and the last warning before it is deleted). Ordering again before
that date (**Order again** on the server's card) brings back that very server,
files and port, on its own machine, sized by the plan just paid for; a kept
server is not deleted while such an order waits to be paid. A subscription
that Stripe ends while a payment is owed (an open invoice, a dispute) is not
a cancellation: its server keeps its room and runs on the missed-payment
clock. **Change** beside the card opens Stripe's own page for a new payment
method, set up by BlessForge for that one thing; the card chosen there pays
for every server of theirs, and what the page shows is read back from Stripe.
Invoices are Stripe's: BlessForge keeps a copy of each (number, amounts, tax,
state) to list them, and a **PDF** press asks Stripe for its address each
time.

*In Stripe, nothing more to set for these:* BlessForge makes the customer
portal's setup itself (only "update payment method" is on), the first time a
customer presses **Change**; its name in Stripe's dashboard is "BlessForge:
payment method". Leave it as it is: cancelling and changing plans are
BlessForge's own, because they need the capacity check and the withdrawal
rule. If it is deleted at Stripe, the next press makes it again.

**Changing plan.** **Change plan** on a subscription lists the other plans
sold at its currency and term. A **bigger** one is had at once, once it is
paid for: the page shows what is charged now (Stripe works it out for the time
left in the term, on the price after any discount that still runs) and what
each renewal costs after, and the charge is made for that same moment, so what
was shown is what is taken. Before Stripe is asked, the extra memory is held
on the server's own machine; a plan the machine has no room for cannot be
chosen. The change is made only if the charge goes through (Stripe's "pending
updates"): a card that is turned down, or a bank that wants the customer to
confirm, leaves an invoice that can be paid on Stripe's page for half an hour,
after which it is voided and nothing changes. The server takes its new size at
its next start. A **smaller** one is had from the next renewal: nothing is
charged now, the server's files must fit the smaller disk when it is asked for
and again three days before the renewal (if they no longer do, it is called
off and the customer is mailed), and at the renewal a running server is
restarted once to move to its new size. **Keep my plan** takes it back until
then. One change at a time, only on a subscription that is paid up and not set
to end. A coupon that runs on is worked out again on the new price, for the
renewals it had left. At config, **New price** on the Subscriptions page moves
one subscription to another price of its own plan from its next renewal (a
plan's old price stays with whoever bought it until the owner does this), and
**Call off** undoes any change that is waiting; both take a fresh code, and the
customer is mailed at once. A plan's disk size is now enforced on its machine:
a server over it is stopped by the machine's disk watchdog.

*In Stripe, nothing to set:* upgrades use pending updates, which need no
setting, and a downgrade is a price change with nothing prorated.

**Money going back.** Every refund is a credit note on the invoice at Stripe,
with the refund on it, so the invoice, the customer's copy and BlessForge's
record all say the same; never more goes back than is left of a payment,
counting refunds somebody made in Stripe's dashboard.

- **A first order taken back.** For a few days after a customer's very first
  order is paid (**Refunds** under Selling sets how many hours; 0 turns it
  off), the console offers **Refund my order**: all of it goes back, the
  subscription ends at once, and the server is stopped and kept with its files
  for the time a suspended server is kept, so ordering again brings it back.
  Once per customer.
- **Withdrawal.** A consumer may withdraw from a contract made online within 14
  days without giving a reason. **Withdraw from contract here** is on each
  subscription for those 14 days: it asks for their name and where the
  confirmation goes, shows what comes back, and only **Confirm withdrawal**
  sends it. The statement is kept with the date and time it was received and
  mailed at once to the address given and to the account's, even while Stripe
  cannot be reached (the money then follows by itself). What comes back is the
  owner's rule (**Refunds** under Selling): everything, or what was paid less
  the share of the paid time already used, rounded in the customer's favour,
  per invoice. The days used are only deducted when the customer ticked that
  the server should start at once, and never inside the first-order window. A
  customer who bought with a VAT number is a business and is not offered it.
- **The owner's refunds.** **Refund** on the Subscriptions page at config
  shows every payment with what is left of it, and every refund, withdrawal and
  dispute so far; any part of one payment can go back, with or without ending
  the subscription now. It takes a fresh code. The customer is mailed the
  amount.
- **A refund made in Stripe's dashboard** is recorded once, as made outside
  BlessForge, and changes nothing else: ending a subscription is done here.
- **A refund that fails later** (an expired card) is marked failed and the
  owner is told; Stripe returns the money to the balance.

**Chargebacks and fraud warnings.** When a customer's bank takes a payment back
the server is suspended at once (its memory kept), Stripe stops charging it
(collection is paused, so a renewal is voided rather than charged), and the
account may not order. Won, all of it is back as it was. Lost, the subscription
ends at Stripe and the server is deleted on the missed-payment clock, with its
last warning. An inquiry (the bank asking first) and a card network's fraud
warning stop nothing and tell the owner. The **Disputes** page at config lists
them with what banks usually ask for: the order as agreed (every box ticked,
when, and from where), the account's sign-ins and what was done with the
server. A chargeback is answered in Stripe's dashboard, by its date. After a
fraud warning, **Refund and end** gives the payment back before it turns into a
chargeback (which costs a fee), ends the subscription and stops the account
ordering; it takes a fresh code.

*In Stripe, nothing to set:* the notices these need (refunds, credit notes,
disputes, early fraud warnings) are part of the list BlessForge registers when
it connects. An address connected before this version gets them after
**Connect** is pressed again under Payments.

**Tax and countries.** Stripe Tax works the tax out, on Stripe's payment
page, from the billing address typed there; a business types its tax number
there too and Stripe checks it. No rate or registration is decided in
BlessForge. What it does:

- **Before anything is sold with tax on** (Settings, Tax, "Collect tax at
  checkout"), each mode checks with Stripe that Stripe Tax is set up there (a
  head office), that the head office is in the country the business is set
  as registered in, and that at least one registration is active. Until then
  that mode takes no order, and the **Orders** and **Payments** pages say
  what is missing. A country sold to that no registration covers is said
  beside it, and stands in nobody's way. Stripe Tax's setup is read at
  Connect, when Stripe says it changed, and once a day; the Payments page
  shows it per mode.
- **Live selling waits for the business's tax country** (Settings, Tax),
  whether or not tax is collected; with collection off, live mode says that
  no tax is charged.
- **The billing country decides.** Stripe's page cannot be told which
  countries to accept, so the billing country a payment came with is checked
  here: one that is neither the country the customer said at the order nor
  a country sold to is refunded in full before any server is made, its room
  goes back, and the customer is told why by mail and on the order.
- **A business's tax number** is copied from Stripe with what Stripe's check
  said (being checked, valid, not valid, could not be checked) and shown on
  the **Customers** page. One found not valid is told to the owner once:
  Stripe Tax still treats a correctly written number as a business's. An
  account with a tax number buys as a business and is not offered the
  consumer's withdrawal. The street address stays at Stripe.
- **Invoices say why.** Our copy of each invoice keeps Stripe's reason when
  it is not the plain rate (a reverse charge, no tax collected there), and
  the customer's invoice list shows it.
- **Prices with tax in them** ("Prices shown already include tax"): what is
  shown is what a customer pays. A business that pays no tax here (the EU's
  reverse charge) then pays that same price, with no tax on it; with the
  setting off, tax is added on the payment page and such a business pays the
  price shown.

*In Stripe:* switch Stripe Tax on, set the head office, add the registrations
your accountant confirms, in each mode you sell in. The settings notice is
part of the list BlessForge registers; an address connected before this
version gets it after **Connect** is pressed again (the Orders page says so).

**The home page.** The home address shows what is for sale, read live: the
plans on offer with every price, "sold out" when a plan no longer fits the
memory set aside for selling, the countries sold to, where the machines are,
whether prices include tax, the owner's announcements, the current version of
each legal document, and **About us** with the business's details (Selling,
The business). A plan or a price changed at config is there within a few
seconds. **Order** leads to the console with the plan chosen; the customer
signs in or makes an account there, and the order page starts on that plan.
Nobody signs in at home and nothing is paid there. While ordering is closed
(checkout off, maintenance, or something still missing) the plans are shown
and say so, and the home page never says what is missing; while the shop is on
Stripe's test mode it says that only test accounts can order. The page is
kept out of search engines (`noindex`) until the site is launched with its
own look.

- **Live selling waits for who sells:** the business's name, postal address
  and email for customers (Selling, The business). They are what About us
  shows, with the company and tax numbers when set.

**The billing rules, checked.** Billing keeps five rules wherever it acts:
no sold server without a paid order or the owner's grant; no paid order without
its room or a refund; no payment at Stripe that BlessForge does not know of;
one notice changes things once; test never touches live. Once a day one process
checks that they HELD: it reads the books, and Stripe's paid invoices and
charges since the last check (in each connected mode, up to an hour ago, so a
payment whose notice is still on its way is not taken for a stranger), and
lists at **Payments** what does not add up. It changes nothing, here or at
Stripe. Each thing found is said once in the log, the day it is first found;
a payment found at Stripe stays on the list for a week. **Check now** runs it
again at once (with the session unlocked), after putting something right.
When Stripe cannot be read its part waits for the next day, and the page says
so.

**Test and live.** An account marked **tester** (Customers, Billing) always
orders through Stripe's test mode: no money moves and the server is real,
which is how the whole path is rehearsed on a running shop. While the shop's
own switch is on test only testers can order, and everybody else finds it
closed: Stripe's test cards are public, so "test" must never hand a stranger a
server. Everything paid for is marked test or live, and Stripe's names for
plans, prices and customers are kept apart per mode. An account can also be
marked **may not order**, which stops new orders and touches nothing it has.

**Staff.** Billing and support staff are made at config and nowhere else. A
new one gets a password the program makes up, shown to the owner once: it has
to be replaced at the first sign-in, stops working after 72 hours if it was
not, and two-factor comes before anything else. They can open the dashboard
and support addresses, not the panel and not config, and the panel neither
lists them nor can change them. An account has one role.

**The log.** Everything done at config, the dashboard, support, the console
and the storefront: who changed a price, who was given room, who signed in,
with the before and after of each change. The panel's own log stays at the
panel.

### The dashboard address

`dash.` shows how the business is doing and changes nothing: every route
there is a read, at that address only. Who sees what follows the role:

| Account | Servers | Machines | Revenue | Failed orders |
| --- | --- | --- | --- | --- |
| Owner | yes | yes | yes | yes, with amounts |
| Admin | yes | yes | no | yes, without amounts |
| Billing | no | no | yes | yes, with amounts |
| Support | yes | no | no | no |

Each also sees the alerts about what it sees.

- **Servers**: every sold server, its customer, plan and machine, its state
  (running, stopped, suspended, kept, in a crash loop, on a machine that is not
  answering), players, CPU, memory and disk from its machine's last reading,
  and what went wrong lately (crashes today, a crash loop, a full or nearly
  full disk, a restart before memory ran out). What needs a look comes first.
  A reading older than ten minutes is not shown as now.
- **Machines**: each machine's memory as shared out (to sell, given, held for
  orders being paid, free, running), the house's own part, and its disk.
- **Revenue**, one mode at a time, from billing's own copies of Stripe's
  invoices. *Now*: monthly recurring revenue (each paying subscription's last
  whole bill before tax, per month of the period it covers; a discount counts
  while it lasts, an upgrade from its first full bill), who is late and what
  they owe, what is set to end, what is disputed. *For a month*: bills paid,
  before tax and tax, money sent back, new and cancelled subscriptions, ones
  ended unpaid, failed payments, new disputes; and six months of money paid.
  **Compare with Stripe** puts the month's bills paid and refunds beside
  Stripe's own lists, bill by bill, and names any bill on one side only or for
  a different amount. It only reads, and once per person every half minute.
- **Failed orders**: orders paid for that no server could be made for, and
  where their refund is.
- **Alerts**: what needed a look in the last month.

**Staff alerts.** The same alerts reach people where they are: by mail to one
address and in a Discord channel, set at config (Mail, "Staff alerts"; the
Discord webhook under Keys). A sold server that crash-loops or fills its disk,
an order or payment that needs a look, and a machine that stops answering for
three minutes or runs low on disk (each said once, and once more when it is
well). A burst is one message, and there is at most one message every few
minutes (the setting); order, billing and tax alerts can be kept off a channel
others read. What leaves has no customer's email address in it and pings
nobody, and only Discord's own webhook addresses are accepted. A message
Discord refuses is tried again, and given up on in the log.

### Support, and the support address

A customer asks for help from **Support** in their console: a ticket about one
of their servers, their billing, their account or anything else, and the
conversation in it. Staff answer at `support.`, which, like config and the
dashboard, opens only with two-factor sign-in on. Who does what there:

| Account | Tickets | Let into a customer's server | Abuse reports | Emergency access |
| --- | --- | --- | --- | --- |
| Owner | yes | when the customer allows it | yes | yes |
| Admin | yes | when the customer allows it | yes | no |
| Support | yes | when the customer allows it | no | no |
| Billing | yes | never | no | no |

- **Tickets**: a queue of what waits on staff (the most urgent first, then
  whoever has waited longest), internal notes the customer never sees, a
  priority, who has it, and the customer's plans and whether each is paid
  (never what it costs, and never their email address). The customer is
  mailed that there is an answer, not the answer itself. A customer has a few
  tickets open at most, and opens and writes only so many in an hour.
- **Access to a server is the customer's to give.** Staff ask in the ticket;
  the customer switches access on, at one of three levels (its console; its
  console and files; full control, with power and players), for 72 hours at
  most, and can switch it off at any time; closing the ticket ends it too.
  While it is on, staff work in that one server from the support address, and
  every role (an admin's included) holds only what the level holds there.
  Nothing else of the customer's, and none of the house's servers, is there
  at all. The console's live view checks the access again every 15 seconds and
  closes when it ends.
- **What support did** is written for the customer in words ("Sent the
  command: save-all.", "Changed the file plugins/x.yml.") and shown in their
  console, per ticket and for all their servers. Looking at a page that
  refreshes is written once, not once a refresh.

**Abuse reports.** Anybody can report a server from the home page ("Report
abuse" at the foot): what kind of problem, where, what is wrong, a name and an
address (not needed for child sexual abuse material), and a statement that it
is made in good faith. The "are you a person" check applies when it is set
up, and one network sends only a few an hour. Whoever reports gets a receipt
with nothing they typed in it. The owner and admins read reports at the
support address, find the server by its port or name, and decide: nothing to
do, a warning, or stopping the server. A stopped server cannot be started or
started over until the stop is lifted; the customer is mailed the reasons and
the ground (the law, or the acceptable use policy) and how to disagree, and
whoever reported it is told the outcome only. The dashboard also marks a
server that has been busy near its CPU limit for half an hour with no players
on, which is what mining looks like.

**Emergency access** is the owner's alone, for what cannot wait for a
customer to open a ticket (a legal order, an attack in progress): full
control of one server for an hour, after a fresh two-factor code and a written
reason that the customer is mailed at once. Everything done under it is in the
customer's log, like any other access.

### Backups kept off the machine

Every night, at an hour the owner picks at config (**Hosting → Backups**),
everything the business runs on is copied to storage somewhere else
(`app/offsite.py`, `agent/offsite.py`), with [restic](https://restic.net):

- the panel copies its **database** (`pg_dump`, or SQLite's own copy), its
  **own folder** (`DATA_DIR`, less the download cache) and its **secret**;
- each machine's agent copies **every server folder** on it, less its logs and
  caches. A running server saves everything first and pauses writing its world
  until its copy is done, as for a backup kept on the machine.

Each of them has its own place in the storage (`<storage>/panel`,
`<storage>/node-<id>`), and everything is encrypted before it leaves: the
storage company holds only noise. Each night costs only what changed. Old
copies are let go by the owner's rule (by default the newest of each of the
last 7 days, 4 weeks and 6 months); a deleted server's go 30 days after its
last; on Sundays what was let go leaves the storage.

**The recovery key.** Starting backups (it takes a fresh two-factor code)
makes the recovery key and shows it **once**. It opens the panel's copies, and
each machine's copies open with a key made from it for that machine alone, so
a machine that is broken into cannot read the panel's copies or another
machine's. Keep it somewhere other than these machines, such as a password
manager. With it and the storage, everything comes back; without it, nothing
does. Any S3-compatible storage works (`s3:https://<endpoint>/<bucket>`; the
access and secret keys go under **Keys**), as does a folder mounted at the
same path on every machine. Where the storage can keep a key to one folder,
the machines can be given one of their own (also under Keys). Turning on the
bucket's object lock or versioning, where the storage offers it, keeps the
copies even from someone who has the keys.

**The drill.** Once a month, after a good night (or from the Backups tab at
any time), the newest copy of the database is put back into a scratch
database (on SQLite, checked), the secret is read back and compared with the
one in use, the panel's settings come back, each machine brings one server
back whole and checks it byte by byte, and a different twelfth of every
store is read back and checked. A failed night, a failed drill, a machine
without restic and 36 hours with nothing backed up are staff alerts.

#### When a machine is lost

Nothing of BlessForge has to run to get the copies back, only restic, the
storage's keys and the recovery key:

```sh
export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=...
export RESTIC_REPOSITORY=s3:https://<endpoint>/<bucket>/panel
export RESTIC_PASSWORD='<the recovery key>'
restic snapshots                                    # what is kept
restic restore latest --tag db    --target /restore # blessforge.pgdump (or .sqlite3)
restic restore latest --tag keys  --target /restore # blessforge-secret
restic restore latest --tag files --target /restore # the panel's folder
```

1. A new panel machine: install as in Setup, with `BLESSFORGE_SECRET` set to
   the contents of `blessforge-secret` (the keys sealed in the database open
   with it), and the panel's folder put back as its `DATA_DIR`.
2. Put the database back before the panel's first start, with the
   database's own `pg_restore` (a newer one sets a parameter an older
   server refuses):
   `docker compose exec -T postgres pg_restore --no-owner -U blessforge -d blessforge < /restore/blessforge.pgdump`
   (or copy `blessforge.sqlite3` to `STATE_DIR/blessforge.db`).
3. A machine's servers: its key is
   `printf 'blessforge node <id>' | openssl dgst -sha256 -hmac '<the recovery key>'`
   (the hex at the end), with `RESTIC_REPOSITORY=.../node-<id>`, and
   `restic restore latest --tag server:<uuid> --target /` puts a server's
   folder back where it was.
4. Once the panel runs, Backups shows the storage as it was; nightly copies
   carry on into the same places.

### Moving from BlessForge to Kitsuden

`deploy/kitsuden/docker-compose.yml` is the house panel as its own compose
project (`kitsuden`, in `/DATA/AppData/kitsuden`). Its first service,
`import`, runs before anything else starts: if it finds an old BlessForge
install in `/DATA/AppData/blessforge` it **copies** it across and checks
every copied file against the original by SHA-256. The old install's folder
is mounted read-only and is never moved, renamed or deleted.

What comes across: the database (accounts, servers, racks, schedules,
history), the panel's own data, the node's records and world backups, and
every server's folder. What does not: caches, the job queue, and the agent's
token (Kitsuden writes its agent a new one). The old database password and
CurseForge key are carried into `/DATA/AppData/kitsuden/secrets`, so there
is nothing to type.

1. **Look first** (changes nothing):
   `sudo python3 deploy/kitsuden/import_old.py inspect --old /DATA/AppData/blessforge`
   lists every server, how much there is to copy, and anything in the way.
2. **Stop the old install**: every server in the old panel, then the panel
   itself (CasaOS: stop the app; CLI: `docker compose -p blessforge stop`).
   Stop, not uninstall. The import refuses to copy an install that is still
   running, and names the containers that are. (`IMPORT_STOP_OLD: "yes"` in
   the compose file makes it stop them itself; it never removes them.)
3. **Start Kitsuden**: `docker compose -f deploy/kitsuden/docker-compose.yml up -d`,
   or import the file in CasaOS. (It downloads the current image first. With
   a compose file from before that was added, run the same command with
   `pull` in place of `up -d` once: the old panel's image has the same name
   and no import in it, and the import then stops at once with exit 2.) Watch the copy with
   `docker logs -f kitsuden-import`. The copy is a full second copy, so the
   machine needs that much free space; the import checks before it copies.
   Cut short, it carries on where it stopped the next time Kitsuden starts.
4. **Check**: open `http://<machine>:8710`, sign in with the old account,
   start the servers and look at them. Servers that started by themselves
   on the old panel start by themselves here.
5. **Delete the old install** when you are satisfied, and not before:
   `sudo python3 deploy/kitsuden/import_old.py verify --old /DATA/AppData/blessforge --new /DATA/AppData/kitsuden`
   reads the old install once more and confirms that everything it holds
   was brought over and checked (it says so if the old panel was used again
   after the import); then uninstall the old app (or
   `docker compose -p blessforge down`) and remove
   `/DATA/AppData/blessforge`.

Never run the old panel and Kitsuden at the same time: both would start the
same servers on the same ports. To go back before deleting anything, stop
Kitsuden and start the old install again; it was never changed.

The move is run for real on every push by the "Move from BlessForge, live"
job in `.github/workflows/tests.yml`: an old install built from the last
commit before the six panels, a server made on it, the import, the same
account and server in Kitsuden, the server booted from the copied files,
and the old install compared file by file before and after.

### Updating from 2.1 (Crafty)

2.2 no longer drives Crafty: it runs servers through its own node agent. An
existing install can update and move **some** of its servers across while
Crafty keeps running the rest — nothing on Crafty's side is touched.

1. **Back up** the BlessForge state volume (`/data`) and Crafty's servers
   folder. To stay on the Crafty version, pin `ghcr.io/chargeyxd/blessforge:2.1.0`
   (or check out the `v2.1-crafty` tag) instead of `latest`; `:2.2.0` pins this one.
2. **Update the panel** to `latest` and set `ENGINE: "agent"` (the one-box
   `docker-compose.yml` ships `ENGINE: "mock"`, which shows an empty, in-memory
   fleet — your Crafty servers are not gone, BlessForge is just not looking at
   them). Add `PUBLIC_API_URL` (the address nodes reach the panel at) and
   `BLESSFORGE_SECRET` — without it one is generated and kept in `/data`;
   back it up, because node tokens are encrypted with it. Accounts, racks and
   decisions from 2.1 are imported on the first start.
3. **Add a node** on the same machine (or another): [3. A node](#3-a-node).
4. **Move the servers you choose**, a few at a time, with `--only`:

```bash
CRAFTY_URL=https://<crafty>:8443 CRAFTY_TOKEN=... \
  python dev/tools/import_from_crafty.py --dry-run
CRAFTY_URL=... CRAFTY_TOKEN=... python dev/tools/import_from_crafty.py \
  --from-dir /DATA/AppData/big-bear-crafty/servers --only 3,7 --report import.json
```

Stop a server in Crafty before moving it, so both never run the same world.
Each imported server is booted once here; the report says whether it came up.

### Moving servers off Crafty

```bash
CRAFTY_URL=https://<crafty>:8443 CRAFTY_TOKEN=... \
  python dev/tools/import_from_crafty.py --dry-run
CRAFTY_URL=... CRAFTY_TOKEN=... python dev/tools/import_from_crafty.py \
  --from-dir /DATA/AppData/big-bear-crafty/servers --report import.json
```

Run with the panel's own environment. For each Crafty server it creates the
matching server here (name, port, heap, loader, version), copies its folder
— from Crafty's folder on disk, or through Crafty's API without
`--from-dir` — points its command at the node's Java, and boots it once.
Crafty is only ever read. Uninstall it by hand, after a backup, once the
report says every server booted here.

---

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `ENGINE` | `mock` | What runs the servers: `agent` (BlessForge node agents) or `mock` (in memory) |
| `DATABASE_URL` | *(empty — SQLite in the state dir)* | Postgres for anything real: `postgresql+asyncpg://user:pass@host/db`. Migrated on start |
| `POSTGRES_PASSWORD` | *(empty)* | Replaces the password in a postgres `DATABASE_URL`. The one-box compose sets it on `postgres`, `blessforge` and `worker`: the same value on all three. Postgres keeps the password it was first created with |
| `REDIS_URL` | *(empty — jobs run in the panel)* | The job queue. With it set, installs run on the worker and survive a panel restart |
| `WORKER_CONCURRENCY` | `3` | Jobs one worker runs at once |
| `JOB_TIMEOUT_SECONDS` | `21600` | The longest one job may run |
| `BLESSFORGE_SECRET` | *(empty — generated, dev only)* | Encrypts node tokens and the browser-signing key. Required in production; keep it |
| `PUBLIC_API_URL` | `http://127.0.0.1:<PORT>` | How node agents reach this panel; written into each agent's config |
| `BLESSFORGE_HOSTS` | *(empty — one panel on any address)* | The six addresses, as `door=host` pairs: `home=example.com,console=console.example.com,panel=…`. Set, an address that is not listed is not answered |
| `BLESSFORGE_SERVE` | `all` | Which doors this process answers: `all`, `public` (home, console), `private` (panel, config, dash, support) or a list |
| `TRUSTED_PROXIES` | *(this machine; plus private ranges on a one-panel install)* | Addresses or networks whose `X-Forwarded-*` headers are believed. `none` believes nobody |
| `BLESSFORGE_FIRST_RUN` | `code` with `BLESSFORGE_HOSTS`, else `default` | `default` ships `admin` / `password` with a forced change; `code` ships no account and prints a one-time setup code in the log |
| `CUSTOMER_SIGNUP` | `false` | Whether anybody may ask for a customer account at the console address. Off, accounts are made by the owner's invitation only. Closed whatever it says while mail is not set up |
| `MAIL_FROM` | *(empty)* | The sender of account mail: `Name <no-reply@example.com>` or a bare address. The name is what the console calls itself. With `SMTP_HOST`, "mail is set up" |
| `SMTP_HOST` / `SMTP_PORT` | *(empty)* / `587` | The SMTP server (port `465` with `SMTP_TLS=tls`) |
| `SMTP_TLS` | `starttls` | `starttls`, `tls` (encrypted from the first byte) or `none`. `none` is for a relay on the same machine: a name and password are never sent over it |
| `SMTP_USER` / `SMTP_PASSWORD` | *(empty)* | If the server wants them. `SMTP_PASSWORD_FILE` is a file holding the password (a Docker secret) |
| `TURNSTILE_SITE_KEY` / `TURNSTILE_SECRET` | *(empty)* | Cloudflare Turnstile for the console's sign-up, reset and sign-in forms. Both, or it is off |
| `BLESSFORGE_LINK_SCHEME` | `https` | The scheme of links put in emails. `http` exists for a test rig on one machine |
| `GAME_PORT_RANGE` | `25500-25600` | Game ports a node's edge forwards; the Port control warns outside it |
| `CURSEFORGE_API_KEY` | — | Your CurseForge Core API key. Never commit it |
| `CURSEFORGE_API_KEY_FILE` | — | Path to a file holding the key (a Docker secret); wins over the variable |
| `CURSEFORGE_API_KEY_B64` | — | The key base64-encoded, for dialogs that mangle `$` |
| `OLLAMA_URL` | *(empty — assistant off)* | An Ollama endpoint you run. Blank turns the assistant off; nothing else needs it |
| `OLLAMA_API_KEY` | *(empty)* | Bearer token, if that endpoint requires one |
| `AI_MODEL` | `qwen3:4b-instruct` | Model to use |
| `ROULETTE_POOL_PAGES` | `4` | Catalogue pages per category when building a roulette pool |
| `AI_ENABLED` | `true` | Set false to hide the AI panel |
| `AI_TIMEOUT` | `180` | Seconds to wait for the model |
| `HOST_RAM_GB` / `HOST_CPU_COUNT` | auto | Describe the machine the servers run on, when it is not this one |
| `MODRINTH_ENABLED` | `true` | Offer Modrinth as a second mod source. Needs no key |
| `DOWNLOAD_CONCURRENCY` | `8` | Parallel mod downloads |
| `SERVER_READY_TIMEOUT` | `900` | Seconds to wait for a loader install |
| `DEFAULT_MEM_MIN` / `DEFAULT_MEM_MAX` | `2` / `6` | Fallback RAM in GB |
| `MAX_UPLOAD_MB` | `4096` | Size ceiling for a single imported pack archive |
| `MAX_UPLOADS` | `12` | Imported archives kept on disk; the oldest are pruned |
| `UPLOAD_DIR` | `/data/uploads` | Where imported archives are stored |

> **Set at the config address, some of these need no variable.** The mail
> server and sender, whether anybody may ask for a customer account, the
> Turnstile pair and the CurseForge key can each be set there instead, and what
> is set there wins. Each group comes from one place: the variables, or config.

> **`PUBLIC_API_URL` must be reachable from the nodes** — the control plane's
> WireGuard address, not `127.0.0.1`, which on a node is the node itself.

> **The servers run on nodes, not here**, so set `HOST_RAM_GB` and
> `HOST_CPU_COUNT` to describe a node. The optimizer measures the machine it
> runs on, and sizing a heap against the wrong machine is worse than not
> tuning at all.

`/data` is mostly a download cache — deleting `/data/cache` costs nothing but
bandwidth. `/data/uploads` is the exception: an imported pack export exists
nowhere else unless you still have the zip, so keep that if you keep anything.

---

## How an install works

1. Fetch the pack archive — server pack if one exists, otherwise the client zip.
   An imported pack skips this step: the archive is already on disk, and is
   opened from there rather than read into memory.
2. Read loader and Minecraft version from whichever manifest the archive ships
   (CurseForge, ServerPackCreator, Modrinth index, or `variables.txt`).
3. *(Optional)* Inspect every mod jar and present the client-only review.
4. Create the server on a node, from the loader's template.
5. Install the loader: the node fetches it (or BlessForge relays it, checked);
   for Forge and NeoForge the installer runs once on the node, in a
   short-lived container as locked down as the server, and the launch command
   is read back from the files it left.
6. Overlay the pack's files in bounded batches: zip → upload to the node →
   the node checks every member and extracts. Memory stays flat no matter how
   large the pack is.
7. Accept the EULA, size the heap to the host, write JVM flags, pin Java.
8. Record everything in `.blessforge.json` inside the instance.

With a job queue configured all of this runs on the worker, so restarting the
panel mid-install does not stop it; the browser re-attaches and carries on.

That manifest lives in the server directory, so it survives reinstalling this
app and an instance carries its own history with it. Instances created by the
previous version are still read via their old `.modpack-studio.json`.

---

## Notes and limits

- **Loader builds.** The exact Forge, NeoForge or Fabric build a pack names is
  the one installed while its project still publishes it; otherwise the
  newest in the same line, and the install log says so.
- **Quilt** has no template yet, so Quilt packs cannot be created
  automatically. Fabric, Forge and NeoForge all work.
- **Mods that block distribution.** Some authors turn off third-party
  downloads, and CurseForge then gives the file no download URL. BlessForge
  respects that and **never fetches such a file**. It looks for the identical
  jar on Modrinth (by SHA-1), then for the same project on Modrinth (by slug,
  only when the names agree too, and only a build for your Minecraft version
  and loader). Anything left is listed as *blocked by author* in the
  pre-install review, the install report and the Mods tab, with a link to its
  CurseForge page: download it there and upload the jar yourself. Mod Roulette
  leaves such mods out of the pool entirely.
- **Client-only detection is evidence-based, not perfect.** A mod that declares
  `environment=*` while calling client-only code at runtime cannot be caught
  with certainty — that is why the review step exists, and why such mods land
  in **review** rather than being removed silently.
- **An imported pack has no version history.** A private export was never
  released, so there is no list of releases to move between and no update
  check for jars you added by hand. Re-import a fresh export to update it.
- **Archive paths are checked, not trusted.** Members of an imported zip whose
  path points outside the server directory are dropped, and the count is
  reported as a warning on the archive and in the install log.

### Two traps worth knowing about

**Your CurseForge key contains `$`.** Keys are bcrypt-style
(`$2a$10$...`), and Docker Compose expands every `$name` inside environment
values, so the key arrives **truncated** and every call 403s with nothing to
explain it. This repo uses `env_file` with `format: raw` (Compose v2.24+) to
avoid it. If you paste the key into an `environment:` block instead — which is
what the **CasaOS dialog does** — double every `$`: `$$2a$$10$$...`.
BlessForge detects a truncated key and says so rather than showing a bare 403.

**`BLESSFORGE_SECRET` is not optional in production.** Without it a dev box
generates one beside its state and warns. That is fine on a laptop, and a
trap anywhere else: the node tokens and the browser-signing key are encrypted
with it, so a lost secret means registering every node again.

---

## API

The UI is a thin client over a plain HTTP API. Long operations return
`{"job_id": ...}`; follow `/api/jobs/{id}/events` for progress.

```
GET  /api/health                     connections, storage, key warnings
GET  /api/host/specs
GET  /api/ai/status

--- catalogue -------------------------------------------------------------
GET  /api/browse/modpacks?q=&game_version=&loader=
GET  /api/browse/mods?q=&source=curseforge|modrinth
GET  /api/browse/plugins?q=&family=paper&game_version=&category=
GET  /api/modpacks/{id}/files
GET  /api/mods/{source}/{project_id}/versions
GET  /api/plugins/meta                categories and families
GET  /api/plugins/{project_id}/versions?family=&game_version=
GET  /api/plugins/starter?family=&game_version=

--- creating --------------------------------------------------------------
GET  /api/loaders                     what can be created, with version lists
GET  /api/loaders/{family}/versions
POST /api/provision/server            {name, loader, minecraft, port, ...}
POST /api/instances/{id}/loader/reinstall     retry a failed loader install

--- imports and installs --------------------------------------------------
POST /api/uploads/modpack             multipart "file"    -> imported archive
GET  /api/uploads
DEL  /api/uploads/{upload_id}
POST /api/install/preflight           {mod_id, file_id} | {upload_id}
POST /api/install/modpack             + server_name, port, exclude_files[],
                                        disable_files[], optimize
POST /api/instances/{id}/switch-pack-version

--- instances -------------------------------------------------------------
GET  /api/instances
GET  /api/instances/{id}
GET  /api/instances/{id}/stats        just the live numbers
POST /api/instances/{id}/action/{start_server|stop_server|restart_server|kill_server}
DEL  /api/instances/{id}?files=true

--- mods and plugins ------------------------------------------------------
GET  /api/instances/{id}/mods?directory=mods|plugins
POST /api/instances/{id}/mods/toggle          {file, enabled}
POST /api/instances/{id}/mods/bulk-toggle     {files[], enabled}
POST /api/instances/{id}/mods/delete          {files[]}
POST /api/instances/{id}/mods/resolve         -> dependency plan
POST /api/instances/{id}/mods/add             {source, project_id, file_id,
                                               with_dependencies, replace_file}
POST /api/instances/{id}/mods/identify
GET  /api/instances/{id}/mods/updates
GET  /api/instances/{id}/mods/dependencies
POST /api/instances/{id}/plugins/resolve      {project_id}  -> install plan
POST /api/instances/{id}/plugins/add          {project_id, file_id?}
GET  /api/instances/{id}/plugins/audit        every jar in plugins/, opened

--- files -----------------------------------------------------------------
GET  /api/instances/{id}/files?path=
GET  /api/instances/{id}/files/read?path=
POST /api/instances/{id}/files/write          {path, content, allow_world?}
POST /api/instances/{id}/files/create         {parent, name, directory}
POST /api/instances/{id}/files/rename         {path, new_name}
POST /api/instances/{id}/files/delete         {paths[], allow_world?}
POST /api/instances/{id}/files/upload?folder= multipart "file"
GET  /api/instances/{id}/files/download?path= streamed
POST /api/instances/{id}/files/extract        {path}   .zip only
GET  /api/instances/{id}/files/search?q=&root=
GET  /api/instances/{id}/files/usage          per-folder sizes

--- players ---------------------------------------------------------------
GET  /api/instances/{id}/players
POST /api/instances/{id}/players/action       {action, name, reason?}
       action: op | deop | whitelist | unwhitelist | ban | pardon | kick
             | ban-ip | pardon-ip
POST /api/instances/{id}/players/bulk         {action, names[], reason?}
POST /api/instances/{id}/players/whitelist-mode  {enabled} | {reload:true}
POST /api/instances/{id}/players/note         {name, note}
GET  /api/players/lookup?name=&online_mode=

--- configs and tuning ----------------------------------------------------
GET  /api/instances/{id}/configs
GET  /api/instances/{id}/configs/read?path=
POST /api/instances/{id}/configs/write        {path, content}
GET  /api/instances/{id}/properties
POST /api/instances/{id}/properties           {updates{}}
GET  /api/instances/{id}/port
POST /api/instances/{id}/port                 {port, force?}
GET  /api/instances/{id}/optimize             host specs + proposal
POST /api/instances/{id}/optimize             {heap_gb, flags[], properties{}}

--- diagnosis -------------------------------------------------------------
GET  /api/instances/{id}/diagnose
POST /api/instances/{id}/deep-scan
POST /api/instances/{id}/client-scan?directory=      every jar, scored
POST /api/instances/{id}/client-scan/apply    {files[], enabled}
POST /api/instances/{id}/smoke-test           boot once, watch, stop, report
GET  /api/instances/{id}/crash-review         deterministic, no model needed
POST /api/instances/{id}/ai/analyse           {question?}
POST /api/instances/{id}/ai/crash-review
POST /api/instances/{id}/ai/apply             {actions[], confirmed:true}
POST /api/instances/{id}/fix/{accept-eula|java|set-ram|versions}

--- console ---------------------------------------------------------------
GET  /api/instances/{id}/console
GET  /api/instances/{id}/console/stream       server-sent, diffed
POST /api/instances/{id}/command              {command}

--- undo, roulette, decisions ---------------------------------------------
GET  /api/instances/{id}/backups
POST /api/instances/{id}/backups              {reason}
POST /api/instances/{id}/backups/{snap}/restore
GET  /api/roulette/meta
POST /api/roulette/pool | /roll | /reroll | /install | /preview-export
GET  /api/roulette/export/{roll_id}
GET  /api/whitelist?server_id=&verdict=       the allow / block list
POST /api/whitelist                           {file, verdict, scope, reason}
DEL  /api/whitelist/{key}
GET  /api/whitelist/export
POST /api/whitelist/import                    {payload, replace?}
POST /api/whitelist/clear

--- jobs ------------------------------------------------------------------
GET  /api/jobs
GET  /api/jobs/{id}
GET  /api/jobs/{id}/events                    server-sent progress
POST /api/jobs/{id}/cancel
```

The three install endpoints take **either** CurseForge ids **or** an
`upload_id` from a previous import — never a mix.

Everything under `files/` refuses an absolute path, a drive letter, a NUL, or
any `..` segment before the request leaves the panel — and the node checks
again, component by component, refusing links. Two guards, because "the
component downstream happens to refuse" is not one.

The node agents have their own routes, which never accept a browser session:

```
GET  /api/agent/servers                desired state, for the agent (node token)
POST /api/agent/events                 status, crashes, stats (node token)
GET  /api/admin/nodes                  POST registers one: its config, once
GET  /api/admin/nodes/{node_id}/system
GET  /api/instances/{id}/console/socket    a signed websocket URL on the node
POST /api/instances/{id}/files/transfer    a signed link for one file
```

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env.test && $EDITOR .env.test
./dev.sh start        # http://127.0.0.1:8710
./dev.sh restart|stop|status
```

### Front end

Designing a new look? Start with [`DESIGNING.md`](DESIGNING.md): where each
address's screens, components and tokens live, and what a design must leave
alone.

Plain ES modules, served verbatim from `app/static/`. No build step, no
framework, no bundler:

```
index.html          the shell — a <link> for each stylesheet, one module script
css/theme.css       tokens, ornament, motion — shared with the Project Fox page
css/app.css         the shell and the screens
css/shrine.css      the shrine's objects (seals, plaques, the gate), and the business screens
js/core.js          h(), icons, the API client, toasts, modals, formatting
js/app.js           the router, the rail, boot
js/jobs.js          long operations and the activity drawer
js/petals.js        the falling sakura
js/views/*.js       one module per screen, loaded on demand
```

Every screen is a dynamic `import()`, so opening the app downloads the shell
and one view rather than the whole application.

**Looks live in the stylesheets, not in the screens.** The config screens are
the pattern for everything new: `js/views/config/kit.js` is a small set of
parts (a page, a card, a table, a row of facts, a form in a dialog), a view
says only what a thing *is* by class name, and every colour, type size and gap
comes from a token in `theme.css`. No view sets a style. A new look for those
screens is then a change to one block of `shrine.css` and the tokens.

**Caching is a header, not a filename.** A `?v=` fingerprint cannot work
here: a module's own `import './core.js'` carries no query string and nothing
rewrites it. So `.js`, `.css` and `.html` are served `no-cache,
must-revalidate` — a few hundred bytes of 304s on a LAN — and fonts and
images are served `immutable` for a year. Redeploy the container and the
browser has the new code; there is no stale-asset failure mode to reason
about.

Six things in there are less obvious than they look:

* **Nothing is built from an HTML string.** `h()` returns real DOM nodes and
  handlers are attached to the node they belong to. The previous front end
  assembled markup as text and bound by `id` afterwards, which meant a
  handler on a static element was attached once and never rebound — a control
  that closed over a render-time value kept using the first one forever, and
  the symptom was a button that "did nothing" or did the same thing twice.
* **A job owns its stream; the drawer is only a view onto it.** Closing the
  drawer closes the view, never the `EventSource`, and several jobs are
  followed at once. Every terminal frame carries the result, because a client
  closes its stream on the first frame reporting a terminal status and there
  is more than one such frame.
* **The wiggling polygon lives in an explicit layer**, and the layer order is
  the whole trick. Each card, button and loader tile isolates its own stacking
  context and holds three: the blob at `z-index:0` bleeding past the element's
  edges, the fill and border at `1`, everything you read at `2`. It was a
  `z-index:-1` child once — which paints behind the parent's background only
  while the parent is *not* a stacking context, so the first animated
  `transform` put the blob in front of the fill and under the text. Two rules
  keep it honest and `dev/tools/check_frontend.py` enforces both: no blanket
  `.card > *` selector (it outranks `.p5-hl`'s own `position:absolute` and
  collapses the blob to nothing), and no new `z-index:-1` anywhere.
* **No entrance animation starts from `opacity:0`.** They translate, they are
  gated on `html.js-motion`, and `prefers-reduced-motion` turns them off. If a
  document timeline stalls — a background tab, a throttled preview — a
  `fill:both` animation that begins invisible never runs, and the content is
  invisible for good. A page that does not animate beats a page that is blank.
* **Boot does not wait on the network.** `paintNav()` and `route()` run first
  and `refreshHealth()` resolves into the UI afterwards; `/api/health` runs its
  three upstream probes concurrently behind an 8-second cache. Awaiting it made
  the shell wait on CurseForge and Modrinth before drawing anything, which cost
  about 200 ms of DOMContentLoaded and a second of perceived load.
* **The editor's gutter is a plain `<pre>`** sharing the textarea's font
  metrics with `scrollTop` mirrored. No highlighting overlay: it drifts on
  wrap and is a maintenance trap.

The theme is shared with the Project Fox landing page — the same tokens, the
same wiggling-polygon highlight, the same shrine motifs (torii, shimenawa,
chōchin lanterns, sakura mon, ema plaques, falling petals). Archivo Black and
Plus Jakarta Sans are fetched from Google Fonts on a non-blocking link; when
that link cannot be reached, the vendored Space Grotesk and JetBrains Mono
carry the page and `app.js` stamps `no-archivo` on `<html>` so the fallback
takes the display weight. A box with no route to the internet paints
immediately rather than waiting out a DNS timeout on a font.

### Checks

```bash
python dev/tools/run_all_tests.py              # every suite, over HTTP too, and the front end
python dev/tools/run_all_tests.py test_doors   # or one, by name
python dev/tools/test_doors.py                 # each is also its own program
```

That is what CI runs on every branch (`.github/workflows/tests.yml`), on
SQLite and again on Postgres, and no image is published from a commit that
fails it. `test_doors.py` asks for every route at every address as every kind
of account; `test_doors_http.py` walks a new public install from the setup
code to an owner with two-factor on; `test_pools.py` holds the memory split
to its rules, down to six orders racing for room for three;
`test_pool_units.py` feeds the root-run pools script every wrong file it could
be handed. `test_config.py`, `test_catalogue.py`, `test_site.py` and
`test_staff.py` hold the config address to its rules: the unlock and the codes,
prices that are never edited, the floor under every discount, sealed keys,
mail texts, legal versions published eight at once, and that an admin, billing
staff, support staff and a customer cannot change a price from any address.
`test_stripeapi.py`, `test_stripelink.py` and `test_paynotices.py` are the
payment side, against a stand-in Stripe (`dev/tools/_fakestripe.py`) that can
be told to fail, hang up or answer twice: requests that are never sent twice
by mistake, keys that reach no log, the signature check held against values
made with Stripe's own library, one notice address per mode whatever goes
wrong while connecting, every way a forged notice is turned away, and six
workers applying thirty-six notices exactly once each with never two of one
customer in flight. `test_orders.py` is an order from "Pay" to a paid server
and every way it can go otherwise: two customers after the last gap, a lost
notice, a lost answer from Stripe, a payment in the last second, a payment
after the room has gone (refunded), a page that claims to be an order's and
is not, test and live kept apart, and who may not order at all.
`test_billing.py` runs a dozen subscriptions through weeks in seconds:
renewals, missed payments, the three dates, suspension held by the panel and by
the machine, a payment in the instant before the invoice is voided, Stripe
down or a machine refusing in the middle of a deletion, Stripe ending one by
itself, and "Pay now" for nobody else's invoice. `test_billingcheck.py` breaks
each of billing's five rules by hand and sees the daily check find it, say it
once and change nothing; it also signs two customers in and tries every console
route that names a thing with the other one's names (a new route joins the sweep
by itself). `test_dashboard.py` is the dashboard and the staff alerts: each role
over HTTP against each section, nothing changed by looking, revenue for a month
against Stripe's lists (and the differences it must find), crash loops, full
disks and silent machines, and alerts said once, quietly, without addresses or
pings, to Discord and nowhere else. `test_support.py` is support: tickets
between two customers and four kinds of staff, the access switch at each
level against every route that names a server, grants made by hand that the
code never makes (none of them opens anything), the console's socket under a
grant, and the customer's log in words; `test_abuse.py` is reports from the
home page, decisions, a stopped server that stays stopped, and the owner's
emergency access. The guards of these suites were removed once, one at a time,
to see the suite notice. CI also runs the pools on a real kernel (`dev/tools/live_pools.py`:
the installer as root, the agent's own code, containers that really take
memory, and Linux made to choose who gives way). And it runs two customers
side by side for real (`dev/tools/live_soldnet.py`: the firewall installer as
root, the agent's own code, and from inside each customer's container an
attempt on the machine, on the other customer, on your own server and on
private addresses, then the same with the table taken away).
`test_soldnet.py` and `test_net_units.py` are the offline halves of that: the
agent against a pretend Docker, and the root-run script in four shells. The
same job ends with a customer's first day as one run
(`dev/tools/live_customer.py`): a new install with the panel and the agent as
two real processes, mail over SMTP, one customer who signs up and one who is
invited, room given by the owner, and a real Paper server downloaded, booted
on the closed network, pinged from outside and looked at from inside, from
the other customer's console and from the panel. Before that the job does to
a sold server what a heavy modpack does (`dev/tools/live_memory.py`): fills
its file cache, takes its memory to within a few megabytes of the limit, then
past it, and reads back what the JVM was really given, what the agent said
and did, and who the kernel killed. `test_memory.py` is the offline half.

`TEST_DATABASE_URL=postgresql+asyncpg://...` runs the database-backed ones
(`run_all_tests.py --database` picks them out) against a real Postgres — one that exists only for tests, because they empty
it. `test_agent_security.py --live` adds real containers trying to get out
(Linux and Docker only), and `boot_templates.py` downloads and boots every
loader for real; neither is part of the quick loop.

`check_frontend.py` is the one that catches this front end's own failure
modes: a module that only parses as a script (`node --check` accepts a broken
string literal in one — only `--input-type=module` is a real check), an
import or an asset that does not resolve, an API path no route serves, an
icon name that is not in the set, and any change that breaks the polygon's
layering contract.

## Licence

MIT.
