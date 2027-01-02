# SmartThings Local

**English** · **[한국어 README](README.ko.md)**

A Homey app that controls newer Samsung appliances directly on your own network, with
no SmartThings cloud in between.

It is a port of the Home Assistant integration
[mbillow/localthings](https://github.com/mbillow/localthings) to Homey. The app opens a
DTLS-over-CoAP session straight to the appliance to read state and send commands, so
there is no cloud round-trip.

> **Status: in the [Homey App Store](https://homey.app/a/com.lomohome.localthings/)**
> — follow that link for the version actually live, since a submitted release sits
> in certification for a while before it is served. Four air conditioners, an
> induction cooktop, a range hood and three refrigerators are discovered, paired
> and controlled on real hardware, with state arriving by CoAP OBSERVE (polling
> continues as a five-minute safety sweep). All 140 custom capabilities are usable
> in Flows. The remaining fifteen appliance types, soundbars and TVs are routed and
> mapped but not verified against hardware. Design notes
> and measurements are in [`docs/PORTING.md`](docs/PORTING.md); unmapped resources and
> recorded decisions are in [`docs/BACKLOG.md`](docs/BACKLOG.md).

## How it works

| Layer | Detail |
|---|---|
| Transport | DTLS 1.2 on the port the appliance names over `5683/udp`, or one of UDP `49152-49160` when it names none, authenticated with a client certificate |
| Cipher | `ECDHE-ECDSA-AES128-GCM-SHA256` (requires `@SECLEVEL=0`), ciphertext MTU pinned to 1200 |
| Authentication | A client certificate carrying the identifier published by Samsung's cloud gateway. The appliance checks that identifier, not the signature — so the app issues its own |
| Protocol | CoAP, with token-stable Block2 transfers and OBSERVE subscriptions |
| Payload | OCF resource representations encoded as CBOR |
| Modelling | The `/device/0` batch response is parsed into per-href resources, and a per-appliance-type registry maps hrefs onto Homey capabilities |
| Identification | `/oic/d`, where the appliance declares its own OCF device type, then the board token in its model strings. Two independent routes to the same answer |

## Which appliances

Samsung appliances running Tizen RT 3.x / DAWIT 3.0+ firmware — roughly 2022 and later.

**The app claims support for air conditioners, induction cooktops, range hoods and
refrigerators** — the four types verified on real hardware. The code routes all nineteen
types the reference covers (see [Support status](#support-status)), but the other
fifteen are deliberately left out of the app description and tags because they could not be
tested. They may well work; please try one and report what you find. Soundbars and TVs are
named in both, as a trial, because they are added from entries of their own.

If you add an unsupported appliance by IP, the app builds a **support report** from that
appliance's own `/device/0` dump. Per-unit identifiers — serial number, MAC addresses,
your Wi-Fi network name — are redacted; the resource paths and field names needed to map
the type are kept.

Older firmware that only exposes `8888/tcp` (roughly 2018–2022, token-based HTTPS) is
out of scope — but **pairing now says so by name** rather than guessing at cloud-only
firmware. When the port sweep finds nothing, that one TCP port is checked, and an open
one gets its own message. The transport was measured as portable on 2026-11-11 and the
work still waits on somebody with the hardware; `docs/BACKLOG.md` has both.

To check an appliance:

```sh
nmap -Pn -sU -p 5683,49152-49160 "$APPLIANCE_IP"
```

`5683` alone is a good sign. Some appliances keep their secure port outside that range, and
the app asks for it there.

Family Hub refrigerators and some LCD ovens and washer-dryers
take a **per-appliance owner key** instead of a certificate. If you already have the key
for a refrigerator, oven or laundry appliance, enter it while pairing (**Use an owner
key**) or in **Repair**; no certificate is needed for it. Homey keeps the key without
encryption. The app does not explain how to get one. One user has confirmed it on a
dryer (DV90F09F4SU3). It has not been confirmed on a washer, a refrigerator or an
oven, or tried on hardware here.

### Soundbars and TVs

**Nobody has confirmed either on a real device yet.** Both were built from the reference's
code and its dumps of other people's sets. They take nothing but the owner key, so without
one they cannot be added, and this app cannot get one for you.

Add them with the **Samsung Soundbar** and **Samsung TV** entries, not with Samsung
Appliance. Type the address and the key.

| | Soundbar | TV |
|---|---|---|
| Controls | Power, volume, mute, input, sound mode, playback, and the sound settings the bar reports (woofer, bass, treble, night mode, voice, SpaceFit, rear speaker position) | Power, volume, mute, input, sound and picture mode, channel up and down, and Flow cards to change to a channel number or open an app |
| Shows | The track that is playing | The TV's own channel and the app in front |
| Off | The bar answers and says so. No answer means that it is disconnected | No answer, twice in a row, or the answer "off" |
| Switching on | The same switch | Wake-on-LAN. The TV needs "Power On with Mobile", and has to have been read once while on. On another subnet than your Homey it works only if the router passes that packet on |
| State | Read every 30 seconds. Changes are not pushed, because subscribing cuts the SmartThings app off from these devices | the same |

- A turn-on succeeds only once the TV says that it is on, and is an error otherwise. A TV
  that stops answering and that the app cannot wake is shown as unavailable, not as off.
- A TV switched off is not searched for at a new address. If your router gave it one, open
  **Repair**.
- Some soundbars listen on a different port after every power cut and do not say which. The
  app then asks all of them, which takes up to five minutes while adding or repairing.
- Dumps exist for TVs from 2018 to 2024 and for bars from 2021 to 2026. A model in between
  is likely to work and not certain to.

The app's **Add device → Search** does the same thing across your whole network, and
identifies what answers, so you do not need to know any addresses.

> The store descriptions live in [`README.txt`](README.txt) (English) and
> [`README.ko.txt`](README.ko.txt) (Korean). Those two files are the app description at
> review time.

## Installing

Install the app and add your appliances. The app issues its own client certificate on
first run, so there is no separate certificate step and nothing to do on a computer.

### 1 — Install the app

**➡️ [Install from the Homey App Store](https://homey.app/a/com.lomohome.localthings/)**

That is all most people need. To run it from source instead — to develop, or to try a
change that has not been released — you need the
[Homey CLI](https://apps.developer.homey.app/the-basics/getting-started) and Docker.

```sh
npm install -g homey
homey login

git clone https://github.com/moKorean/com.lomohome.localthings.git
cd com.lomohome.localthings
homey app install
```

The first run takes a few minutes while `homey app install` resolves `pythonPackages`
into per-architecture virtualenvs.

> `homey app run` (development mode) **replaces** a permanent installation and
> **removes the app when the run ends**. Unless you are developing, use
> `homey app install`.

### 2 — Nothing. The app issues its own certificate

On first run the app reads the identifier appliances expect from Samsung's gateway,
generates a key, and issues itself a client certificate. **Settings → Apps →
SmartThings Local** shows the identifier, the expiry date, and that the app issued it;
there is also a button to issue a fresh one, for after replacing a Homey or if the
identifier ever changes.

**One certificate covers every Samsung appliance in the house.** The identifier comes
from Samsung's gateway rather than from any appliance, so it is one per installation,
not one per device.

What makes this possible is that **the appliance checks the identifier in the
certificate, not who signed it** — measured against an air conditioner and a
refrigerator, both of which accepted a certificate signed by a key generated on the
spot. So no CA private key is fetched, bundled, pasted or stored, and the app needs
nothing from any other machine. (This also means anything on your LAN could do the
same; the identifier is public, and the `AC14K_M` CA key has been public for years.
Issuing locally does not widen that.)

If Homey has no internet route when the app starts, no certificate is issued then —
open the app settings and use the button once it does.

#### Supplying your own certificate instead (optional)

You can still paste a certificate signed by Samsung's `AC14K_M` CA, and it takes
precedence: the app never replaces a certificate you supplied. Use this if you would
rather hold one signed by Samsung, or if an appliance update ever stops accepting the
app's own.

> **➡️ The walkthrough is in [`docs/CA-SETUP.en.md`](docs/CA-SETUP.en.md).**

```sh
git clone https://github.com/QuiteYellow/SmartThings-Local.git
cd SmartThings-Local
python3 -m venv .venv && .venv/bin/pip install pyOpenSSL
OUT_DIR=./certs TARGET_IP=192.168.1.90 .venv/bin/python setup_cert.py --test
```

Paste `client_fullchain.pem` into **Certificate chain** and `client.key` into **Private
key**. `client.pem` will not work — it is the leaf alone. The app **never receives a CA
private key** either way.

### 3 — Add appliances

**Devices → Add device → SmartThings Local → Search**

The app sweeps your local network, finds appliances that answer and identifies each
one. It takes a minute or two, and results appear as they are found. If you know an
address you can type it instead — the field prefills your subnet, so only the last
number needs typing. For an appliance on another subnet, change the whole address; your
router has to let Homey reach that subnet, including over UDP. The search itself covers
only the subnet your Homey is on.

### If something goes wrong

A device's **⋯ menu → Maintenance → Repair** checks the connection, finds an appliance
that changed address by serial number, or lets you set an address by hand.

You can inspect an installed app without development mode:

```sh
homey api raw --path /api/app/com.lomohome.localthings/diagnostics
```

#### On Self-Hosted Server: `Could not mount /dev/random`

If the app crashes on startup with

```
Error: Could not mount /dev/random : 32
    at file:///app/packages/homey-local/lib/AppLocal.mts:1115:25
```

that failure is not in this app. Every frame is Homey's own runtime, and it fails
inside `AppLocal.start` while the app container is still being set up — before any
Python runs, which is why the report carries no stdout. It reproduces with an
unmodified app straight out of `homey app create`, so it affects **Python-runtime
Homey apps generally**, not this one.

The reported cause is that an **unprivileged LXC container cannot mount
`/dev/random`**, which is what the official Proxmox install script creates by
default. The workaround in
[that thread](https://community.homey.app/t/homey-self-hosted-server-on-proxmox-megathread/146439/58)
is to back the container up and restore it as privileged. `homey app run` has been
reported to work while `homey app install` fails.

If you hit this on a host that is *not* Proxmox, it is worth reporting to Athom —
that would mean the same mount failure reaches another setup too.

## Flow automation

Homey creates Flow cards for **its own built-in capabilities only**. The 140 this app
defines had none, so you could not switch a hood's light from a Flow or raise a
notification from filter wear.

There are now **244 cards** — 64 actions, 140 conditions, 40 triggers.

| Kind | Scope |
|---|---|
| Action | **Every** setable capability. This was the gap that actually blocked automation |
| Condition | **Every** capability. Being able to read a value in a Flow is what makes a sensor worth having |
| Trigger | **Only what is an event** — residual heat, safety shutoff, probe connected, progress. "Child lock changed" is not something a Flow waits for |

That total never lands on one user at once. Every card's device argument carries a
`capabilities=` filter, so **a card is only offered for appliances that have that
capability** — a hood owner sees 21.

### One card for a whole air-conditioner scene

Chaining the single-setting cards makes each one decide what to send from this
app's cache of `/device/0`, which polling refreshes — up to five minutes apart once
the device is on push. A card that runs straight after another can therefore act on
state from before it.

Worse, an acknowledgement is not evidence. Measured on real hardware: switch a
unit on and set its mode about three seconds later, and the write is accepted and
then **overwritten by the mode the appliance restores as it starts**. That is the
setting the reported Flow lost — the one that runs first after "turn on".

**Apply air conditioner settings** takes power, mode, temperature, air purify and
comfort mode in one card. It re-reads the appliance after every step, confirms the
value actually stayed, and re-sends it if the appliance took it back — verified on
hardware to recover exactly the case above. Leave any field on "leave unchanged"
(or temperature at 0) to skip it.

**A setting the appliance already holds is not sent.** Each one costs a write, a settle
wait and a re-read, and a Flow like "when I get home, cool to 24, fan 3, purify on" is
usually asking for what is already there. The decision uses the value just read from the
appliance — the card refreshes before it starts and after every step, so it is seconds
old rather than the five minutes a poll cache can be. Skipped settings are still
verified at the end: applying one setting can knock another out of place, and a setting
skipped as already-correct is exactly the kind that drifts. When there is nothing to
send, the final re-read is skipped too.

**The operating mode takes priority**, because each mode honours only some of the
other settings — and the ones it does not are still accepted on the wire and
answered without a rejection flag. That is what the original report turned out to
be: the comfort-mode card at the end of the Flow was undoing the mode set earlier,
so the setting that ran first looked like the one that failed.

| Mode | Target temp | Fan speed | Direction | Air purify | Wind-Free | Long wind | Speed |
|---|---|---|---|---|---|---|---|
| AI Comfort | ✓ | | ✓ | ✓ | | | |
| Auto | ✓ | | ✓ | ✓ | | | |
| Cool | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| Dry | ✓ | | ✓ | ✓ | ✓ | ✓ | |
| Fan | | ✓ | ✓ | ✓ | ✓ | ✓ | |

Checked mode by mode against the appliance's own interface. The card leaves
anything the chosen mode will not take alone rather than writing it and having it
ignored. `Heat` and `Wind` are absent because these units are cooling-only, and an
unknown mode constrains nothing — the rule is to block only what is confirmed
impossible. The table lives in
[`lib/registry/ac_mode_matrix.py`](lib/registry/ac_mode_matrix.py).

### Homey fires the triggers itself

Homey has a convention for custom capabilities: when `set_capability_value` changes one,
Homey runs a Flow trigger card named `<capability>_true` / `<capability>_false` for a
boolean, or `<capability>_changed` for anything else. The cards use those ids, so the
app has almost no firing code.

It does not fire on every poll because
[`Device._apply`](lib/appliance/device.py) only calls the setter **when the value
actually differs.** Whether or not Homey gates on change internally, the result is the
same.

**Sub-capabilities are the exception.** Homey would look for a card called
`localthings_alarm_hot_surface.2_true`, which cannot exist, so a cooktop's per-burner
residual-heat alarm and a purifier's per-filter alarms would never trigger anything.
**Only those** are dispatched by the app, against the base capability's card — firing
plain capabilities too would trigger every Flow twice.

### Generated and checked

The cards are generated from the capability definitions by
[`scripts/make_flow_cards.py`](scripts/make_flow_cards.py), and a test runs its
`--check` mode: add a capability without its cards and the test fails. **The condition
and action listeners are generated from the same manifest** — writing one per card would
be a hundred near-identical functions, and the first to drift from its card would fail
only for whoever owned that appliance.

Action cards go through `trigger_capability_listener`, not `set_capability_value`. The
latter moves Homey's copy without touching the appliance and does not raise when the
appliance refuses — which would have a Flow report a success it never got.

A write is also refused before it is sent when the unit's own supported-value list
lacks the value, and **that refusal names the list**. The two are worth telling apart:
the appliance refusing a value it received is a different problem from this app
declining to send one, and the message used to read the same either way. Naming the
list is what makes the difference legible afterwards — a refused write sends nothing,
so there is no traffic to inspect and nothing else records what the gate saw.

## What lands in the timeline

Homey writes a timeline line by itself when a **boolean** capability carrying insight
titles changes — which is why power and the absence sensor were already there and
nothing else was. Auto dry and the self check now carry those titles too, so a cycle
starting and finishing shows up as an event, and the absence sensor says which way it
went rather than just that it moved. The fridge door contact carries them as well.

Two things cannot go that way, which is why they were missing: a **number** with
insights becomes a chart and produces no line, and a **string** cannot be logged at
all — not one capability of type `string` in Homey's own library sets `insights`. So
mode and target-temperature changes are written explicitly, with the mode in the words
you picked it by. Off by default, per appliance, under **Settings → Timeline**: a house
of nine appliances writing every setpoint change buries the timeline, and one nobody
wants is worse than none.

## It survives an IP change

Identity is the **serial number** (the device's data id), not the address. When an
address changes:

- After three consecutive failed polls the app sweeps your Homey's subnet, and the one
  the appliance was on if that is another, finds the appliance
  **whose serial matches** and updates itself. No re-pairing.
- One that is not found, because it is off or not back on the network yet, is searched for
  again after 5 minutes and then ever more rarely, down to once an hour, until it answers.
  **Repair** searches at once. No restart of the app is needed. This does not cover an
  appliance that reports no usable serial number, or a TV the app shows as off.
- The serial is checked on every poll, so **two identical units that swap addresses
  cannot end up driving each other** — the app fails rather than binding to the wrong
  appliance.
- The IP, port and connection status in the device's advanced settings always reflect
  reality.

Relocation takes a few minutes, during which the device is unavailable. Reserving a
**static lease** on your router avoids the path entirely.

## Starting a washing machine from a Flow

Use the **Set Cycle** card with *Start*. The machine accepts it only while its own
**Smart Control** (Remote Control) is on. This app cannot
turn that on: it is a button on the machine. So load the machine,
press the button, and let the Flow take over from **Smart control was turned on** — to
wait for a cheaper hour, for example.

## Laundry tile indicator

Washers and dryers expose `measure_remaining_minutes` so **Time remaining** can
be selected as the device tile's status indicator (not yet seen on an actual tile). Existing devices gain it on
refresh after updating the app; no re-pairing is needed. The original
`localthings_remaining_minutes` capability, Flow cards and Insights history are
preserved. The indicator uses the same reading, including zero when a cycle finishes.
It adds no duplicate sensor in the device view, Insights series or Flow card.

## Requirements

- **Homey Pro on firmware v13.0.0 or newer.** The app runs on Homey's Python runtime
  (`"runtime": "python"`, Python 3.14), so it will not install below v13.
- `local` platform only, because it needs LAN UDP. It cannot work on Homey Cloud.
- **A client certificate** — the app issues its own on first run; nothing to prepare.
  You may instead supply one signed by
  `AC14K_M` on your computer, once, and paste it into **Settings → Apps → SmartThings
  Local**. Because the UUID comes from Samsung's gateway rather than from any appliance,
  **one certificate covers every Samsung appliance in the house**, and adding an
  appliance afterwards needs only its IP address. See
  [`docs/CA-SETUP.en.md`](docs/CA-SETUP.en.md).

  The app **never receives a CA private key** — it stores only an already-issued
  certificate.

## Layout

```
app.py                        Entry point (subclasses homey.app.App, exported as homey_export)
api.py                        Settings-page API (validate, store and describe the certificate)
settings/index.html           App settings — certificate entry and issuing instructions (en/ko)
lib/
  const.py                    Measured protocol constants (port ranges, timeouts, source-port bases)
  cert.py                     Certificate validation and description, gateway UUID check (pure cryptography)
  probe.py                    Port sweep, DTLS liveness gate, and the pairing probe
  discovery.py                Subnet sweep, response-based, no false positives
  compat.py                   SDK contract adapters (settings and i18n, sync and async)
  session.py                  asyncio wrapper around DtlsCoapSession
  resources.py                /device/0 batch parsing, serial handling
  registry/                   Type routing (/oic/d, then board tokens) and per-appliance capability maps
    ac_mode_matrix.py         Which settings each air-conditioner mode actually honours
  support.py                  Unsupported-appliance report, with per-unit identifiers redacted
  selfcheck.py                Runtime self-check, once at startup
  appliance/                  Driver and device implementation, separated so a per-type driver could subclass it
    driver.py                 Discovery, pairing, Flow card listeners
    device.py                 Session upkeep, poll loop, writes, capability reconciliation
  av/                         Soundbars and TVs, on top of appliance/. tv.py has being off and turning on
drivers/soundbar/, drivers/tv/  Shims for lib/av, with copies of the views below (scripts/sync_views.py)
drivers/appliance/
  driver.py                   15-line shim subclassing lib/appliance/driver.py
  device.py                   15-line shim subclassing lib/appliance/device.py
  pair/configure.html         Pairing view (en/ko). Manual IP entry prefills the subnet
  repair/reconnect.html       Repair view — check the connection, find by serial, set an address
locales/{en,ko}.json          App i18n (without it, i18n.get_language falls back to en)
scripts/
  make_flow_cards.py          Generates Flow cards from the capability definitions (--check verifies)
  make_store_images.py        Store images; make_driver_images.py does the driver images
  check_reference_coverage.py Reports what the reference routes and this app does not
tests/
  fixtures/                   Real /device/0 dumps, with identifiers obfuscated
  test_registry.py            Registry regression tests
  test_range_hood.py          Pins the hood mapping against a real dump
  test_refrigerator.py        Three refrigerators compared (convertible cooling/freezing, fridge-only)
  test_flow_cards.py          Checks the generated cards against the capability definitions
  test_support_report.py      Checks the redaction in the unsupported-appliance report
python_packages/              Per-architecture venvs built by the Homey CLI (not committed)
```

The transport layer is not reimplemented here; it is delegated to
[`smartthings-local`](https://pypi.org/project/smartthings-local/), declared in
`app.json`'s `pythonPackages` and installed by the Homey CLI into per-architecture
virtualenvs with `uv` at build time.

**There is one driver for every appliance, not one per type.** Soundbars and TVs have their
own, because Homey sorts them and their controls apart. The type is determined at runtime
from the resource surface, so at pairing time there is nothing to base a driver choice
on. Instead each device is created with only the capabilities `Registry.capabilities()`
computed for it, so a unit gets exactly what it reported.

### Support status

All **nineteen** types the reference supports are routed, but they are verified to
different degrees. An unverified entry was ported from the reference's field definitions
and never seen on the appliance itself — and as the range hood demonstrated,
**guessing field names is usually wrong**: it pairs, shows capabilities, and reads
nothing.

| Appliance | Status |
|---|---|
| **Air conditioner** (`RAC/PRAC/KRAC/CAC/WAC/FAC/CAWW/ARA`) | **Verified on hardware.** Power, target and current temperature, mode, fan (High and Turbo apart where the unit has both), comfort modes, airflow, air purify (not offered on `ARTIK051_PRAC` boards, which report the option and refuse every write), auto clean, the panel display light (on all three encodings boards use for it) and edge lighting with the edge light's brightness and colour temperature (both writable), outdoor temperature, UV, absence power saving, humidity, power, dust, both dust filters with their own wash alarms, sound, Smart Cool Clean state and progress, periodic air sensing with its last grade and what it triggers, an operation state code the appliance reports beside its alarms (52) |
| **Induction cooktop** (`COOKTOP`) | **Verified on hardware.** Per-burner level, state, residual heat, pan detection and timer, power, child lock, smart control, safety shutoff, active alarm, energy, Bluetooth probe (26). All read-only: this appliance answers 4.05 to every write, measured at the cooktop |
| **Range hood** (`AHD`) | **Verified on hardware** (AHD-WW-TP1-22). Power, 5-step fan (writable), light on/off and 2-step brightness (writable), auto-ventilation state, filter usage and replacement alarm, air quality and PM10/2.5/1.0, periodic air sensing with its last grade and what it triggers, cumulative energy (18) |
| **Refrigerator** (`REF`) | **Verified on hardware** (three TP2X_REF_21K Kitchen Fit units — convertible cooling, convertible freezing, fridge-only). Per-compartment current and target temperature (writable), convertible-compartment mode (read-only — the appliance refuses the change remotely, including from Samsung's own app), rapid cool (writable), door, two cumulative energy counters, instantaneous power, self check, firmware, sound settings, a contact per door and a switch per ice maker on units that report them one by one (unverified; none of these three does — see below), **AI Energy Mode** (read-only; of the three units only the fridge-only one reports it), whether a self-opening door may open (writable, unverified; none of these three has one) (10). **Kimchi refrigerators** route here too and now read their compartments: storage mode (writable, unverified), ripening status and remaining time, rack count — per compartment on both the one-door and the three-drawer layouts |
| Washer (`WW/WD/WF/WV/WA*`) | Unverified. Machine state, **start / pause / stop the cycle**, progress, remaining time, wash temperature, spin, rinse, cumulative water, sound settings, washes until drum clean, **the running cycle by name** (two course tables, 216 wash cycles; a one-body washer-dryer reports both its wash and its dry cycle), **choosing the cycle** (writable, unverified; only on units that list the cycles they accept), **automatic detergent and softener, and how much** (writable, unverified) |
| Dryer (`DV*`) | Unverified. Machine state, **start / pause / stop the cycle**, progress, remaining time, dry level, drying temperature, wrinkle prevention, sound settings, washes until drum clean, **the running cycle by name** (two course tables, 111 dry cycles), **choosing the cycle** (writable, unverified; only on units that list the cycles they accept) |
| Dishwasher (`ADW`, `DW*`) | Unverified. Machine state, **start / pause / stop the cycle**, progress, sanitize, heated dry, cumulative water, sound, washes until drum clean, **the running cycle by name** (22 cycles) |
| Air purifier (`AIR/TVTL/VTWW/AVT`) | Unverified here, but **a user reports a Blue Sky 5500 working**. **Fan mode is settable** on all three resources boards use for it. Which board that unit runs was not reported, so it is not known which of the four tokens carried it — see BACKLOG. Fan, panel light, pet filter, HEPA filter, air quality, PM10/2.5/1.0, CO2 where the board reports it, periodic air sensing with its last grade and what it triggers |
| Dehumidifier (`DHM`) | Unverified. Humidity, target humidity (writable), filter, panel display and water-tank light (both writable, on the revision that reports them) |
| Oven, range, microwave (`OVEN/RANGE/MICROWAVE`) | Unverified. Operation state, **stop the programme** (stop only — the reference gives this family no start or pause), mode, cavity and target temperature, door — **no heat control**. A gas range also shows **which burners are lit**, decoded only on a board that declares gas. A newer board generation (`-0102X` microwaves, `-0103X` ranges) answers none of the older family's resources and is read through its own: door, child lock, mode, cook time, cavity and target temperature, lamp, Smart Control, the panel's beep, clock auto-sync and 12-hour energy saving, and the vent hood's grease filter |
| Gas cooktop (`CT`) | Unverified. Power state, whether a burner is in use — **read-only** |
| Water purifier (`WATERPURIFIER`) | Unverified against hardware, but read against the reference's dump of a real one. Operation state, filter-door contact, three locks — hot water, cold water and buttons (writable) — water filter, cumulative water |
| Clean station (`VSKR`, `VSWW`) | Unverified against hardware, but read against the reference's dump of a real one. Operation state, dust-bag counter and full warning, auto empty and auto close (both writable) |
| AirDresser (`DF`) | Unverified against hardware, but read against the reference's dumps of three real ones. Operation state, **start / pause / stop the cycle**, progress, remaining time, sanitize (writable), wrinkle prevent (writable) |
| Microfiber filter (`AMF`) | Unverified. The lint filter on a washer's drain. Machine state, its own filter activity vocabulary, water-filter usage and a blockage alarm — plumbed like a washer, but with no washer behind it |
| Air monitor (`ASM`) | Unverified. Air quality, PM10/2.5/1.0, CO2, humidity, battery — sensors only, the board has no power resource |
| Heat pump (`EHS`) | Unverified. Power, leaving-water temperature and setpoint, and six readings decoded from the cycle log — flow and return water temperature, flow rate, circulation pump speed, compressor frequency and, where the board has no better sensor, outdoor temperature. Zone mode, the hot-water loop and away mode need capabilities of their own — see BACKLOG |

**What "unverified" means**: the field names, resource paths and writability were taken
from the reference's definitions, and routing and manifest consistency are covered by
tests — but **the type has never been seen on the actual appliance.** Where the
reference's comments left a shape ambiguous, a value may read wrongly. The shared core
(power, child lock, alarms, energy, operation state) is the same code already working on
the verified types.

**Refrigerator doors, one by one**: a unit that lists `/door/cooler/0`, `/door/freezer/0` or
`/door/cvroom/0` gets a contact for each, beside the combined one. Some appliances report
them wrongly, and the app can only show what they say.

- On some Family Hub models, opening an upper door makes the appliance report every door
  as open. Trust the freezer and convertible-compartment contacts only while the fridge
  door is closed.
- A two-door fridge-freezer with a `TP1X_REF_21K` board gets no freezer contact. What it
  reports there is not the freezer door: opening only the fridge can read as the freezer
  open. On this board both contacts change three to five seconds after the door does, so a
  door opened and shut again within that time may not show. That is while updates arrive by
  push; otherwise it is the next poll. A freezer door left slightly ajar can read as
  closed, and some models never report the freezer door at all.

**A user report is not the same as verification**, and the air purifier row says so
deliberately. "Verified on hardware" means someone here paired the appliance and read
values off it, so a wrong mapping could be caught; a report that a device "works" says
it paired and showed something, which is a genuinely useful signal but cannot tell a
correct reading from a plausible wrong one — that is the failure this project has
already shipped once, on a range hood whose every field was guessed wrong while the
tests passed. What would promote the row is the reporter's `/device/0` dump.

**Soundbar** and **TV**: unverified, from dumps only. See
[Soundbars and TVs](#soundbars-and-tvs).

**No appliance type exposes heat control.** The reference states the principle for
cooktops — an automation must never start heating remotely — and this port applies it to
ovens, ranges, microwaves and cooktops alike, enforced by a test.

`CAC` (Korean ceiling/commercial units) was missing from the reference's routing table
and added here.

### Staying in sync with the reference

A script checks whether the reference has gained appliance support. It compares the
**routing tables directly** rather than release notes, so a token added quietly is still
caught.

```sh
cd ../localthings-reference && git pull && cd -
python3 scripts/check_reference_coverage.py
```

It reports types not yet ported, board tokens the reference routes and this app does
not, tokens the two route differently, and **tokens only this app has**, which are
candidates to contribute upstream.

## Reference projects

Three projects are cloned alongside this one and used as continuous references. None of
them is vendored into this repository.

### 1. `../localthings-reference/` — [mbillow/localthings](https://github.com/mbillow/localthings)

**The port's origin.** A Home Assistant custom integration for local control of newer
Samsung appliances (MIT). Appliance-type detection, the href → entity registry, state
polling and OBSERVE management, the certificate-issuing flow — **the whole
device-modelling layer** is here. This is the part being ported.

It does not implement the low-level transport itself either; it delegates to the
[`smartthings-local`](https://pypi.org/project/smartthings-local/) library from
[QuiteYellow/SmartThings-Local](https://github.com/QuiteYellow/SmartThings-Local) — pure
Python, with only `cbor2` and `pyopenssl` as dependencies. DTLS goes through pyOpenSSL's
`SSL.DTLS_METHOD`.

Files worth reading:

| File | Contents |
|---|---|
| `config_flow.py` | Adding a device: UUID lookup → certificate issue → port sweep → `/device/0` check |
| `coordinator.py` | DTLS session lifecycle, polling, the write path, per-device fixed source port |
| `observe.py` | OBSERVE subscriptions, demotion to polling on failure, retry |
| `registry/` | href → capability → entity mapping (most of the code) |

```sh
cd ../localthings-reference && git pull   # refresh the reference
```

### 2. `../smartthings-local-reference/` — [QuiteYellow/SmartThings-Local](https://github.com/QuiteYellow/SmartThings-Local)

**Source of the transport layer.** The upstream repository for the
[`smartthings-local`](https://pypi.org/project/smartthings-local/) package installed via
`app.json`'s `pythonPackages`. The package alone is enough to run, but the source is
needed when debugging the protocol.

- `smartthings_local/protocol/dtls_session.py` — DTLS handshake and CoAP session. The
  comments here are the evidence for the non-negotiable wire constants
- `smartthings_local/protocol/coap.py` — CoAP encoding and decoding, Block2, OBSERVE
- **`setup_cert.py`** — the certificate-issuing script users run once; see
  [`docs/CA-SETUP.en.md`](docs/CA-SETUP.en.md)
- `mqtt_demo/` — an example bridge built on the library, useful for session lifecycle

### 3. `../homey-pythonscript-reference/` — [jaccoh/homey-pythonscript](https://github.com/jaccoh/homey-pythonscript)

**Proof that Python works on Homey.** A Homey app that runs Python from Advanced Flow.
What it establishes:

- Homey Apps SDK v3 **supports a native Python runtime.** Declare `"runtime": "python"`,
  `"pythonVersion": "3.14"` and `"pythonPackages": [...]` in `app.json`, and export a
  subclass of `homey.app.App` from `app.py` (needs `compatibility: ">=13.0.0"`).
- `pythonPackages` is resolved by the Homey CLI at build time with `uv` into
  **per-architecture virtualenvs** (`python_packages/{amd64,arm64}/.venv/`) shipped with
  the app — so native wheels are fetched for the target architecture, which is
  linux-aarch64 on Homey Pro.
- A venv can even be created and populated at runtime under `/userdata/venvs/`
  (`pythonscript/venv_manager.py`).

**Why that matters here:** Node.js has no DTLS, so the alternative was reimplementing a
DTLS and CoAP stack in pure JavaScript. With the Python runtime, declaring
`smartthings-local` in `pythonPackages` is the entire transport layer, and the reference
integration's Python can be carried across nearly as-is. The full comparison is in
[`docs/PORTING.md`](docs/PORTING.md), section 2.

Files worth reading: `app.json` (how the runtime is declared), `app.py` (entry point and
Flow card registration), `pythonscript/venv_manager.py` (runtime venv management),
`api.py` (the settings-page API).

## Development

```sh
homey app build                    # resolve pythonPackages into per-arch venvs (needs Docker)
homey app validate --level publish
homey app install                  # permanent install
```

> `homey app run` (dev mode) replaces a permanent installation and **removes the app
> when the run ends.** Run `homey app install` again afterwards.

An installed app can be inspected without dev mode:

```sh
homey api raw --path /api/app/com.lomohome.localthings/diagnostics
```

It returns the resolved language, locales, credential sizes, and per-device push state
(subscription count, notifications seen, whether it is observing).

Two more endpoints exist because mapping an appliance correctly means reading what it
actually reports rather than guessing, which is how the range hood shipped with every
field name wrong:

```sh
# every resource each appliance reports (per-unit identifiers redacted; raw=1 opts out)
homey api raw --path /api/app/com.lomohome.localthings/resources

# one path, on every appliance at once — for paths /device/0 does not carry
homey api raw -X POST --path /api/app/com.lomohome.localthings/read-resource \
  --body '{"path":"/oic/d"}'

# write one path and read it straight back, so "accepted but not committed" shows up
homey api raw -X POST --path /api/app/com.lomohome.localthings/write-resource \
  --body '{"host":"192.168.1.203","path":"/temperature/desired/cooler/0",
           "body":{"temperature":4}}'
```

`/oic/d` is the case `read-resource` was added for: it is absent from every `/device/0`
batch response, so whether real hardware populates it could not be answered without a
direct GET. All nine appliances here do.

`homey app build` pulls the official builder images
(`ghcr.io/athombv/python-homey-app-builder-{arm64,amd64}`) and produces
`python_packages/{amd64,arm64}/.venv/`. Those are not committed — about 36 MB of
binaries, reproducible from `app.json`. After a fresh clone, run `homey app build` once.

For local tests and linting:

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check .
```

## Languages

Korean and English are supported, and **any language not declared falls back to
English** — app name, description, 140 capabilities, 244 Flow cards, settings labels,
three webviews and device names alike. `tests/test_i18n.py` enforces it, because adding
a Korean string and forgetting the English one is invisible to whoever wrote it.

Error messages raised from Python are translated too. Homey's server-side i18n resolves
the *app's* language rather than the user's, so the app stores the UI language a webview
reported and uses that — see [`docs/PORTING.md`](docs/PORTING.md), section 11.

## Licence

GPL-3.0-or-later.

The protocol analysis and device registry design build on
[mbillow/localthings](https://github.com/mbillow/localthings) (MIT, © Marc Billow) and
[QuiteYellow/SmartThings-Local](https://github.com/QuiteYellow/SmartThings-Local), and
the DTLS-CoAP transport is `smartthings-local` (MIT, © Jack Nagy) used unmodified. MIT
permits reuse but requires the copyright and permission notices to travel with the code,
so both licences are reproduced in full in [`NOTICE`](NOTICE), which also records which
part of this app derives from which project. The same credit is in the app manifest's
`copyright` and `contributors` (App Store guideline 2.1).

People whose pull requests are part of this app are listed in `contributors` too:
[nepse1](https://github.com/nepse1) fixed the late door updates on some two-door refrigerators
(PR #10), and [jeppeorluff](https://github.com/jeppeorluff) made the remaining-time tile
for washers and dryers (PR #5).

`assets/capabilities/mdi-*.svg` are taken unmodified from
[Material Design Icons](https://pictogrammers.com/library/mdi/) (Pictogrammers Free
License / Apache-2.0). New capability icons come from the same set:

```sh
curl -O https://raw.githubusercontent.com/Templarian/MaterialDesign/master/svg/<name>.svg
```
