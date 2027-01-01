"""Protocol and timing constants.

Ported from the reference integration's const.py. The values here are measured
against real hardware, not preferences — see docs/PORTING.md before changing any
of them.
"""

# The drivers of this app, whose devices share one network and one set of source ports.
DRIVERS = ("appliance", "soundbar", "tv")

# App-level settings keys. The client certificate is stored once for the whole
# app: its UUID comes from Samsung's cloud gateway rather than from any
# appliance, so one certificate authenticates to every appliance on the network.
SETTING_LEAF_CERT = "leaf_cert_pem"
SETTING_LEAF_KEY = "leaf_key_pem"
# Where the stored certificate came from: SOURCE_MINTED if the app issued it
# itself, SOURCE_PASTED if the user supplied one. Kept so that re-issuing never
# silently discards a certificate the user went to the trouble of obtaining.
SETTING_CERT_SOURCE = "cert_source"
SOURCE_MINTED = "minted"
SOURCE_PASTED = "pasted"
# Last environment report from the pairing webview. Diagnostic only; lets the
# view's own view of the SDK be inspected from an installed app.
SETTING_PAIR_ENV = "pair_env"
# UI language, as reported by a webview. Homey's server-side i18n resolves the *app's*
# language rather than the user's, so this is the only way a message raised from Python
# can be in the user's language.
SETTING_UI_LANGUAGE = "ui_language"

# Per-device store keys. Credentials are not duplicated here — the device reads
# the app-level certificate at runtime, so rotating it fixes every device at once
# instead of needing each one re-paired.
STORE_HOST = "host"
STORE_PORT = "port"
STORE_SERIAL = "serial"
# Only on an appliance connected with its owner key. Homey keeps a device's store in
# the clear, which the pairing and repair views say before asking for the key.
STORE_OWNER_IDENTITY = "owner_identity"
STORE_OWNER_KEY = "owner_key"
STORE_READ_MODE = "read_mode"
STORE_EPHEMERAL_PORT = "ephemeral_source_port"
# A TV's own: the addresses a magic packet wakes it at, and the apps it was seen running.
STORE_WAKE_MACS = "wake_macs"
STORE_KNOWN_APPS = "known_apps"
# The appliance connects only when DTLS messages are kept short. See lib/probe.py.
STORE_FRAGMENTED = "fragmented"

# The DTLS/CoAP local API binds somewhere in this ephemeral range; which port
# depends on firmware. Newer builds answer on 49154/49155, but older ones have
# been seen as low as 49153, so sweep the whole range for a live UDP port before
# attempting the (expensive) DTLS handshake.
PROBE_PORT_RANGE = list(range(49152, 49161))

# Ports historically seen completing a DTLS handshake. When more than one port
# in the range looks live, these are tried first.
PREFERRED_PROBE_PORTS = [49154, 49155]

# Where an appliance answers unauthenticated CoAP, and so says which port its secure
# server is on. That port is assigned by the appliance's kernel and need not be in the
# range above: one user's refrigerator listens on 35812 and their oven on 49249, with
# 49152-49160 closed on both (issue #14). It also moves across a power cycle.
#
# Asked one after the other, never together: the reference measured two concurrent
# blockwise reads corrupting each other on a dishwasher, 10 malformed answers in 12.
PLAINTEXT_PORTS = (5683, 49153)

# Retries matter here and the budget barely does. With one retry a lost datagram cost
# the reference a run in five; with two it was answered every time, in 0.1-0.6s.
PLAINTEXT_TIMEOUT_S = 2.5
PLAINTEXT_RETRIES = 2

# Reading an appliance one resource at a time (lib/per_href.py). Answers take
# milliseconds; the timeout is for resources that are listed and never answer.
PER_HREF_TIMEOUT_S = 2.5
PER_HREF_BUDGET_S = 60.0
# Every so many polls read everything known rather than only what a capability uses.
PER_HREF_FULL_EVERY = 10

# The OCF multicast port. It answers on every board whatever its real endpoint is, so
# an appliance naming it has named nothing, and it is only ever tried last.
MULTICAST_SECURE_PORT = 5684

# Per-port timeout for the cheap UDP liveness sweep. Closed ports return an
# ICMP port-unreachable almost immediately; a live-but-silent port is only
# detected by this timeout elapsing, so keep it short.
LIVENESS_PROBE_TIMEOUT_S = 1.5

# Deadline for the blockwise /device/0 GET. The slowest device observed returns
# a full dump in ~8s, so 10s leaves headroom without stalling pairing.
PROBE_GET_TIMEOUT_S = 10.0
# The same with short messages, where the state arrives in several times the blocks.
FRAGMENTED_GET_TIMEOUT_S = 3 * PROBE_GET_TIMEOUT_S

# The longest DTLS message such an appliance is asked to send, and how long it is given
# to come back to the Wi-Fi after an ordinary handshake drove it off (reference #504).
FRAGMENT_LENGTH = 1024
FRAGMENTED_SETTLE_S = 15.0

# Bases for the local (client-side) DTLS source port, distinct from the
# destination probe ports above. Binding the same source port on every
# reconnect keeps the client on one 5-tuple, so the appliance evicts an
# orphaned session left by a previous run (unclean shutdown -> no
# close_notify) at handshake time per RFC 6347 4.2.8, instead of holding it
# for 5-15 min while the new session's reads hang.
#
# That eviction is a MAY, not a MUST, and some firmware does not do it: it
# instead reads the plaintext ClientHello as a record inside the epoch it still
# believes is live, fails to parse it, and answers with a fatal alert
# ("tlsv1 alert decode error", alert 50). Retrying on the same port replays the
# same mistake forever, so the port is only the *first* choice — a peer that
# rejects the handshake this way gets retried from the next base, which is an
# unambiguously new association it has no stale state for.
#
# Each base reserves a 256-wide window (offset = last IP octet), and the
# windows do not overlap, so no retry port can collide with another device's
# first-choice port.
DTLS_LOCAL_PORT_BASES = (49700, 50000, 50300)
DTLS_LOCAL_PORT_BASE = DTLS_LOCAL_PORT_BASES[0]
# For an appliance on another subnet than the Homey's, whose last octet may be that of
# an appliance on this one. Each base reserves sixteen windows, told apart by the third
# octet.
DTLS_ROUTED_PORT_BASES = (51200, 55296, 59392)

# How often to re-read the full /device/0 summary.
POLL_INTERVAL_S = 30.0

# --- OBSERVE (push) mode. Values follow the reference integration's observe.py.
#
# After subscribing, the device sends an initial notification per resource. If most
# of them arrive inside the grace period, push is working and the summary poll
# drops to a slow safety sweep; otherwise stay on polling and retry later. Starting
# in poll mode and earning push is deliberate — a device that accepts a
# subscription and then never notifies would otherwise look healthy while going
# silently stale.
# Generous because it no longer blocks anything: the verdict is reached on a later
# poll, so waiting longer costs nothing and a device subscribing 22 resources needs
# well over 15s for its initial notifications to all land.
OBSERVE_GRACE_S = 45.0
# What share of the subscribed resources must have notified for push to be
# considered working.
#
# This is a fair test of the channel, but read `_notified` carefully before tuning
# it, because it counts two different things at once. A registration's response *is*
# its first notification, as the transport library's `subscribe` docstring says —
# two switched-off air conditioners read 27/27 minutes after a fresh install, and a
# unit that makes no state changes has no other way to reach that number. But
# `_notified` is only cleared at re-subscribe, so it also accumulates real changes:
# switching an idle unit on took it 0 -> 7 in 70s with `silent_rounds` and the retry
# window untouched, proving those observations had been live all along.
#
# The consequence is that two devices' counts are comparable only at the same offset
# from their last re-subscribe. Ignoring that produced every contradiction chased on
# 2026-08-03, in both directions — first "the burst loses the initial
# notifications", then an over-correction to "the appliances send none at all".
#
# Tuning this is close to pointless, and that is the measured conclusion rather than
# a guess. Delivery of the initial notifications is simply variable: one switched-off
# air conditioner, sampled 90s after four separate app starts, read 27/27, 27/27,
# 27/27 and 8/27. A unit making no state changes cannot explain that with activity,
# so no threshold survives it — a device reads healthy one round and fails badly the
# next with nothing having changed. docs/BACKLOG.md has the four rounds, and the two
# hypotheses they ruled out (accumulating orphaned observations from killed app
# instances; how recently the app was reinstalled).
#
# What needs replacing is the single-round snapshot, not the fraction. Left as it is
# meanwhile: `_observing` only selects the poll interval (30s vs the 300s sweep), so
# failing this test costs polling and never correctness.
OBSERVE_SUCCESS_FRACTION = 0.8

# Gap between OBSERVE registrations. Written for smartthings-local 0.1.1, whose
# `subscribe()` was unpaced, so 27 registrations left in microseconds. 0.1.32 keeps them
# 200 ms apart by itself.
#
# Added to fix "the registration burst loses the initial notifications each one
# should answer with". Whether it does is still unproven, and the evidence once
# offered for it does not hold: the 26/27 that appeared to vindicate it was measured
# while the unit was being operated for the experiment, so most of those were real
# state changes rather than initial notifications.
#
# The underlying loss is real — a switched-off unit has read anywhere from 8/27 to
# 27/27 across four app starts — but nothing has pinned it on the burst. Four rounds
# in docs/BACKLOG.md ruled out two other explanations and established only that
# delivery is variable, which a burst alone does not account for either.
#
# **Raised from 0.05 on 2026-08-19, and the evidence came from outside.** Upstream
# issue #396 reports the same unpaced burst from the library side with hardware
# measurement this app never had: a firmware ceiling of roughly 14 requests per
# second on the reporter's dryer, and a bridge pacing at exactly 50 ms — 20 rps, the
# value below — wedging it at connect. Their trace shows the appliance answering the
# subscribe round, then timing out every poll from ten seconds on until a forced
# reconnect. So 0.05 was not a safe floor with an unproven benefit; it was above the
# only ceiling anybody has measured.
#
# 0.1 is 10 rps, under that ceiling with margin. It costs 2.7 s per device instead of
# 1.35 s, which is wall-clock and not executor time — `_try_observe` waits with
# `asyncio.sleep`, so the nine appliances still subscribe concurrently. That is what
# makes the old objection to `pace()`'s 0.2 s ("would occupy the shared executor for
# five seconds per device") not apply here either; it was reasoning about the wrong
# resource.
#
# This does not yet close the loss mode above. A ceiling measured on one reporter's
# dryer is not this hardware's ceiling, and the four rounds in docs/BACKLOG.md remain
# the open question — but it moves the value off a number now known to be too fast
# somewhere.
OBSERVE_SUBSCRIBE_SPACING_S = 0.1

OBSERVE_RETRY_S = 600.0
# Summary sweep interval while push is healthy. Still polled, because a missed
# notification is invisible otherwise.
OBSERVE_SWEEP_INTERVAL_S = 300.0
# Re-subscribe periodically; observations expire device-side.
OBSERVE_REFRESH_S = 6 * 3600.0
# After a write, ignore notifications for that resource this long, so a device that
# settles slowly doesn't revert the value just set.
WRITE_SETTLE_S = 4.0

# How long a write that cannot wait gives a session before taking it for dead. Measured
# 2027-01-01: an air conditioner that had just switched itself on left an off unanswered,
# and the 10 s allowed for a whole /device/0 were most of what the user then waited. It
# acknowledges a write in under a second otherwise.
URGENT_WAIT_S = 3.0

# For the writes that are read back before being believed: how long to wait before
# each look, and how many looks.
CONFIRM_WAIT_S = 3.0
CONFIRM_ATTEMPTS = 2

# Consecutive poll failures before searching the network for this appliance by
# serial. Three rather than one: a single timeout is usually the appliance being
# briefly busy, and a full sweep is far more expensive than waiting one interval.
RELOCATE_AFTER_FAILURES = 3

# How long until the next search after one that did not find the appliance, doubling up to
# the second figure. One search is not enough: an appliance that is off, or not back on
# the network yet, is not there to be found, and can return at a new address hours later
# (issue #21). Each asks every address of the subnet, so one that stays off must not
# cause them often.
RELOCATE_AGAIN_S = 300.0
RELOCATE_AGAIN_MAX_S = 3600.0

# How many consecutive poll failures before the device is shown as unavailable.
#
# One above RELOCATE_AFTER_FAILURES, so relocation gets its attempt first — marking
# the device unavailable and then recovering on the same cycle would flash a fault
# the user never needed to see.
#
# Transient failures are normal and are not the user's problem. A restarted app
# leaves the appliance holding an orphaned DTLS association for minutes, and the
# first handshake into it is refused; the app recovers by itself from a different
# source port. Surfacing that immediately put "DTLS handshake error" on a tile for
# something that fixes itself, so the first few failures are logged and retried
# quietly and only a persistent one is reported.
UNAVAILABLE_AFTER_FAILURES = RELOCATE_AFTER_FAILURES + 1

SAMSUNG_CLOUD_HOST = "connect-v2.samsungiotcloud.com"
SAMSUNG_CLOUD_PORT = 443
