"""Reading an appliance that has no usable `/device/0`.

Nearly everything answers `/device/0` with every resource in one reply. A Family Hub
refrigerator (25K_REF_LCD_FHUB10.0) answers it with a list of links and never answers the
query for the contents, so its resources are read one at a time from the list in
`/oic/res`. Only appliances connected with an owner key have been seen doing this, and
only they are asked (reference `registry/flat.py`, `config_flow._read_device`).
"""

import time

import cbor2
from smartthings_local.errors import BlockwiseError, SessionResetError

from .const import PER_HREF_BUDGET_S, PER_HREF_TIMEOUT_S
from .resources import INFORMATION_HREF

# How a paired appliance is read, as kept in its store. Absent means `/device/0`.
READ_BATCH_QUERY = "batch_query"    # `/device/0` lists links unless asked for the batch
READ_PER_HREF = "per_href"
BATCH_QUERY = ("if=oic.if.b",)

OIC_RES = ["oic", "res"]
_CONTENT = 0x45



class NotReady(Exception):
    """The appliance answered for one resource and had nothing readable to give yet."""


# Failures of one read that leave the session and every other resource as they were.
ONE_RESOURCE_ONLY = (TimeoutError, SessionResetError, BlockwiseError, NotReady)

# Never read. Onboarding resources hold tokens, a paired phone and nearby networks;
# /oic/sec is refused; /devicelog/file is a raw archive; /device/<n> are collections; the
# appdata mailboxes hold an account list. Nothing here reads any of them.
_SKIP = frozenset({
    "/oic/d", "/oic/p", "/oic/res", "/devicelog/file",
    "/CoapCloudConfResURI", "/DevConfResURI", "/EasySetupResURI", "/WiFiConfResURI",
    "/sec/accesspointlist", "/sec/provisioninginfo",
})
_SKIP_PREFIXES = ("/oic/sec/", "/device/", "/sec/tv/appdata/")


# Listed by a TV and never answered, so each would cost two timeouts (reference
# `tv.UNREAD_HREFS`). `/sec/tv/remotecontrol` takes remote keys, so that it is listed is
# still worth knowing: it is kept as a stub, see `is_stub_rep`.
UNREAD = frozenset({
    "/sec/tv/remotecontrol", "/sec/tv/launchnativeapp", "/autoreconnect/ap",
})
# Answered with nothing in it by a 2018 TV, which takes writes there all the same.
_MAY_BE_EMPTY = frozenset({"/sec/tv/launchapp", "/sec/tv/uicontrol"})


def readable_hrefs(directory) -> list[str]:
    """The hrefs worth reading from a decoded `/oic/res`, grouped by device or flat."""
    found = set()
    for entry in directory if isinstance(directory, list) else ():
        if not isinstance(entry, dict):
            continue
        links = entry["links"] if isinstance(entry.get("links"), list) else [entry]
        for link in links:
            href = link.get("href") if isinstance(link, dict) else None
            if isinstance(href, str) and href.startswith("/"):
                found.add(href)
    return sorted(h for h in found if h not in _SKIP and not h.startswith(_SKIP_PREFIXES))


def segments(href: str) -> list[str]:
    return href.strip("/").split("/")


def read_one(session, href: str) -> dict | None:
    """One resource off an open library session, or None if it is not served. Blocking.

    Not served is a 4.xx. A 5.xx is the appliance unable to answer now: NotReady.

    Paced, because the library spaces only the blocks within one read and these
    appliances drop requests that arrive faster than its rate.
    """
    session.pace()
    code, payload = session.get(segments(href), timeout=PER_HREF_TIMEOUT_S)
    if code >> 5 == 5:
        raise NotReady
    if code == _CONTENT and not payload and href in _MAY_BE_EMPTY:
        return {"href": href}
    if code != _CONTENT or not payload:
        return None
    try:
        rep = cbor2.loads(payload)
    except Exception as exc:
        raise NotReady from exc
    return rep if isinstance(rep, dict) else None


def read_every(session, also=()) -> tuple[dict[str, dict], set[str]]:
    """(every resource the appliance lists, the ones that did not answer). Blocking,
    and up to a minute.

    Each silent one is asked a second time, because this channel loses replies. The
    first value is empty if the appliance is not ready: fewer than half answered, or the
    resource that says which appliance it is did not. `also` is read besides what is
    listed, and the first of it has to answer.
    """
    session.pace()
    code, payload = session.get(OIC_RES, timeout=PER_HREF_TIMEOUT_S * 2)
    hrefs = readable_hrefs(cbor2.loads(payload)) if code == _CONTENT and payload else []
    resources = {href: {"href": href} for href in hrefs if href in UNREAD}
    hrefs = sorted({*hrefs, *also} - UNREAD) if hrefs else []
    missing = set(hrefs)
    deadline = time.monotonic() + PER_HREF_BUDGET_S
    for _attempt in range(2):
        for href in sorted(missing):
            if time.monotonic() >= deadline:
                break
            try:
                rep = read_one(session, href)
            except ONE_RESOURCE_ONLY:
                continue
            missing.discard(href)
            if rep is not None:
                resources[href] = rep
    required = {INFORMATION_HREF, *also[:1]} & set(hrefs)
    answered = len(resources.keys() & set(hrefs))
    if not required <= resources.keys() or not hrefs or 2 * answered < len(hrefs):
        return {}, missing
    return resources, missing
