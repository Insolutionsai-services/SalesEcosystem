"""Buildings on plots. The sales lead describes one (floors, 2 and 3 BHK per floor, lifts, parking, exceptions for single floors) and every
flat becomes its own catalog item, so quotes, bookings and payments work on flats exactly as they do on plots.
A building sells flat by flat or whole to one buyer, decided by whichever is booked first: check_free() stops the two from clashing."""
from sqlalchemy import select

from ..core.models import Building, Item, Quote, Tenant
from ..core.playbook import setting
from . import catalog
from .activity import log_activity

MAX_FLOORS, MAX_PER_FLOOR, MAX_LIFTS, MAX_PARKING, MAX_FLATS = 40, 12, 8, 4, 240
USES = ("flats", "parking", "shops")
OPEN = ("won", "sent", "pending_approval")  # a won order is a sale, an open quote is a booking: both hold the flat


def floor_name(n: int) -> str:
    return "Ground floor" if n == 0 else f"Floor {n}"


def flat_no(floor: int, i: int) -> str:
    return f"G{i:02d}" if floor == 0 else f"{floor}{i:02d}"


def _int(v, label: str, lo: int, hi: int) -> int:
    try:
        n = int(v or 0)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a whole number")
    if not lo <= n <= hi:
        raise ValueError(f"{label} must be between {lo} and {hi}")
    return n


def _mix(d: dict, where: str) -> dict:
    mix = {"bhk2": _int(d.get("bhk2"), f"2 BHK flats ({where})", 0, MAX_PER_FLOOR), "bhk3": _int(d.get("bhk3"), f"3 BHK flats ({where})", 0, MAX_PER_FLOOR)}
    if not 1 <= sum(mix.values()) <= MAX_PER_FLOOR:
        raise ValueError(f"{where}: set between 1 and {MAX_PER_FLOOR} flats")
    return mix


def clean(config: dict) -> dict:
    """A checked copy of what the sales lead entered. Floors count from the ground: 0 is the ground floor. Raises ValueError in plain words."""
    floors = _int(config.get("floors"), "Floors", 1, MAX_FLOORS)
    out = {"floors": floors, **_mix(config, "every floor"), "lifts": _int(config.get("lifts"), "Lifts", 0, MAX_LIFTS),
           "parking_per_flat": _int(config.get("parking_per_flat"), "Parking per flat", 0, MAX_PARKING), "exceptions": {}, "types": {}}
    for key, e in (config.get("exceptions") or {}).items():
        n = _int(key, "Exception floor", 0, floors - 1)
        use = e.get("use", "flats")
        if use not in USES:
            raise ValueError(f"{floor_name(n)}: use must be flats, parking or shops")
        out["exceptions"][str(n)] = {"use": use, **(_mix(e, floor_name(n)) if use == "flats" else {})}
    mixes = [floor_mix(out, n) for n in range(floors)]
    if sum(m["bhk2"] + m["bhk3"] for m in mixes) > MAX_FLATS:
        raise ValueError(f"a building can have at most {MAX_FLATS} flats")
    if not any(m["bhk2"] + m["bhk3"] for m in mixes):
        raise ValueError("the building needs at least one floor with flats")
    for bhk in ("2", "3"):
        t = (config.get("types") or {}).get(bhk) or {}
        try:
            area, price = float(t.get("area") or 0), float(t.get("price") or 0)
        except (TypeError, ValueError):
            raise ValueError(f"{bhk} BHK area and price must be numbers")
        if any(m["bhk" + bhk] for m in mixes) and not (0 < area <= 100_000 and 0 < price < 1e12):
            raise ValueError(f"enter the area and price of a {bhk} BHK flat")
        out["types"][bhk] = {"area": area, "price": price}
    try:
        whole = float(config.get("whole_price") or 0)
    except (TypeError, ValueError):
        raise ValueError("whole building price must be a number")
    if not 0 <= whole < 1e12:
        raise ValueError("whole building price must be positive")
    out["whole_price"] = whole or None  # None: the sum of its flats
    return out


def floor_mix(c: dict, n: int) -> dict:
    """What is on floor n: the usual mix, or its exception."""
    e = c["exceptions"].get(str(n))
    if e is None:
        return {"use": "flats", "bhk2": c["bhk2"], "bhk3": c["bhk3"]}
    return {"use": e["use"], "bhk2": e.get("bhk2", 0), "bhk3": e.get("bhk3", 0)}


def layout(c: dict) -> list[dict]:
    """Every flat the building should have, ground floor up; on a floor the 2 BHK flats come first."""
    flats = []
    for n in range(c["floors"]):
        m = floor_mix(c, n)
        for i, bhk in enumerate([2] * m["bhk2"] + [3] * m["bhk3"], 1):
            flats.append({"no": flat_no(n, i), "floor": n, "bhk": bhk, **c["types"][str(bhk)]})
    return flats


def parking_place(c: dict) -> str:
    n = next((n for n in range(c["floors"]) if floor_mix(c, n)["use"] == "parking"), None)
    return "Open parking in front" if n is None else floor_name(n)


def whole_price(c: dict) -> float:
    return c["whole_price"] or sum(f["price"] for f in layout(c))


def summary(c: dict) -> str:
    """One line for the catalog, so a customer asking about the plot hears that a building stands on it."""
    flats = layout(c)
    kinds = " and ".join(f"{sum(f['bhk'] == b for f in flats)} x {b} BHK" for b in (2, 3) if any(f["bhk"] == b for f in flats))
    lift = f"{c['lifts']} lift{'s' if c['lifts'] > 1 else ''}" if c["lifts"] else "no lift"
    return f"Whole building of {c['floors']} floors: {len(flats)} flats ({kinds}), {lift}. The price is for the whole building; its flats are also listed one by one"


def is_flat(item: Item) -> bool:
    return item.attrs.get("unit") == "flat"


def slots(item: Item) -> list[int]:
    return [int(x[1:]) for x in str(item.attrs.get("parking") or "").split(", ") if x[1:].isdigit()]


def flats_of(s, tid: int) -> dict[str, list[Item]]:
    """plot sku -> its flats, ground floor up."""
    out: dict[str, list[Item]] = {}
    for i in s.scalars(select(Item).where(Item.tenant_id == tid).order_by(Item.id)):
        if is_flat(i):
            out.setdefault(i.attrs["plot_sku"], []).append(i)
    for flats in out.values():
        flats.sort(key=lambda i: (i.attrs["floor"], i.attrs["flat_no"]))
    return out


def all_of(s, tid: int) -> dict[str, Building]:
    return {b.plot_sku: b for b in s.scalars(select(Building).where(Building.tenant_id == tid))}


def _held(s, tid: int, skip_quote: int | None = None) -> dict[str, str]:
    """sku -> "sold" or "booked", from won orders and open quotes."""
    held: dict[str, str] = {}
    for q in s.scalars(select(Quote).where(Quote.tenant_id == tid, Quote.status.in_(OPEN))):
        if q.id != skip_quote:
            for ln in q.lines:
                held[ln["sku"]] = "sold" if q.status == "won" or held.get(ln["sku"]) == "sold" else "booked"
    return held


def check_free(s, tid: int, items: list[Item], skip_quote: int | None = None) -> None:
    """Before a quote or a sale: no single flat from a building that went whole, no whole building once a flat is gone."""
    skus = {i.sku for i in items}
    whole = {b for b in skus if s.scalars(select(Building.id).where(Building.tenant_id == tid, Building.plot_sku == b)).first()}
    singles = [i for i in items if is_flat(i)]
    if not whole and not singles:
        return
    held = _held(s, tid, skip_quote)
    for i in singles:
        plot = i.attrs["plot_sku"]
        if plot in held or plot in skus:
            raise ValueError(f"{i.name} can't be sold on its own: the whole building is {held.get(plot, 'on the same quote')}")
    if whole:
        flats = flats_of(s, tid)
        for plot in whole:
            gone = next((f for f in flats.get(plot, []) if f.sku in held), None)
            if gone:
                raise ValueError(f"the whole building on {plot} can't be sold: flat {gone.attrs['flat_no']} is already {held[gone.sku]}. Offer the remaining flats")


def mark_sold(s, tenant: Tenant, items: list[Item], why: str) -> None:
    """After a sale: a flat sold takes the whole building off the market, and the whole building takes its flats with it."""
    buildings = all_of(s, tenant.id)
    if not buildings:
        return
    flats = flats_of(s, tenant.id)
    for i in items:
        others = flats.get(i.sku, []) if i.sku in buildings else list(catalog.get_items(s, tenant.id, [i.attrs["plot_sku"]]).values()) if is_flat(i) else []
        for o in others:
            if o.stock:
                catalog.change_stock(s, tenant, o, 0, why)


def _describe(item: Item, b: Building) -> None:
    """The plot's own catalog row now stands for the whole building."""
    item.price = whole_price(b.config)
    item.attrs = {**item.attrs, "building": summary(b.config)}


def save(s, tenant: Tenant, plot_skus: list[str], config: dict, by: str | None = None) -> dict:
    """Puts the same building on one or many plots. All or nothing. Booked and sold flats are never changed or removed."""
    c = clean(config)
    items = catalog.get_items(s, tenant.id, plot_skus)
    missing = [k for k in plot_skus if k not in items or is_flat(items[k])]
    if not plot_skus or missing:
        raise ValueError(f"choose a plot first{': ' + ', '.join(missing) + ' is not a plot' if missing else ''}")
    held, have, flats = _held(s, tenant.id), all_of(s, tenant.id), flats_of(s, tenant.id)
    for sku in dict.fromkeys(plot_skus):
        item = items[sku]
        if sku in held:
            raise ValueError(f"{item.name} is already {held[sku]}, so its building can't be changed")
        b = have.get(sku)
        if b is None:
            b = Building(tenant_id=tenant.id, plot_sku=sku, land_price=item.price)
            s.add(b)
        b.config = c
        _sync_flats(s, tenant, item, flats.get(sku, []), c, held)
        _describe(item, b)
    log_activity(s, tenant.id, None, "building", body=f"Building set on {len(set(plot_skus))} plots", skus=sorted(set(plot_skus)), by=by)
    catalog.reindex(s, tenant.id)  # customers can ask for the new flats right away
    return {"plots": len(set(plot_skus)), "flats": len(layout(c)) * len(set(plot_skus))}


def _sync_flats(s, tenant: Tenant, plot: Item, old: list[Item], c: dict, held: dict[str, str]) -> None:
    old_by_no = {i.attrs["flat_no"]: i for i in old}
    want = layout(c)
    wanted = {f["no"] for f in want}
    for no, i in old_by_no.items():
        if i.sku in held:
            new = next((f for f in want if f["no"] == no), None)
            if new is None or new["bhk"] != i.attrs["bhk"]:
                raise ValueError(f"{plot.name}: flat {no} is already {held[i.sku]} as a {i.attrs['bhk']} BHK, so it must stay as it is")
        elif no not in wanted:
            s.delete(i)
    used = {n for i in old if i.sku in held for n in slots(i)}  # a buyer keeps the parking they were promised
    free = (n for n in range(1, 10_000) if n not in used)
    place = parking_place(c)
    for f in want:
        item = old_by_no.get(f["no"])
        if item is not None and item.sku in held:
            continue
        if item is None:
            item = Item(tenant_id=tenant.id, sku=f"{plot.sku}-{f['no']}", stock=1, currency=setting(tenant, "currency"))
            s.add(item)
        parking = [f"P{next(free)}" for _ in range(c["parking_per_flat"])]
        a = plot.attrs
        item.name = f"{plot.name}, Flat {f['no']} ({f['bhk']} BHK)"
        item.price = f["price"]
        item.description = (f"{f['bhk']} BHK flat, {f['area']:g} sq ft, {floor_name(f['floor']).lower()} of {c['floors']} floors, "
                            f"{'lift' if c['lifts'] else 'no lift'}, {'parking ' + ', '.join(parking) if parking else 'no parking'}")
        item.attrs = {k: v for k, v in {"unit": "flat", "plot_sku": plot.sku, "venture": a.get("venture"), "location": a.get("location"),
                                        "floor": f["floor"], "flat_no": f["no"], "bhk": f["bhk"], "area_sqft": f["area"],
                                        "parking": ", ".join(parking), "parking_at": place if parking else None}.items() if v not in (None, "")}


def remove(s, tenant: Tenant, plot_sku: str, by: str | None = None) -> None:
    """Back to a land plot at its old price. Refused once the building or any flat is booked or sold."""
    b, item = all_of(s, tenant.id).get(plot_sku), catalog.get_items(s, tenant.id, [plot_sku]).get(plot_sku)
    if b is None or item is None:
        raise ValueError("there is no building on this plot")
    held, flats = _held(s, tenant.id), flats_of(s, tenant.id).get(plot_sku, [])
    gone = plot_sku if plot_sku in held else next((f.sku for f in flats if f.sku in held), None)
    if gone:
        raise ValueError(f"the building stays: {gone} is already {held[gone]}")
    for f in flats:
        s.delete(f)
    item.price, item.attrs = b.land_price, {k: v for k, v in item.attrs.items() if k != "building"}
    s.delete(b)
    log_activity(s, tenant.id, None, "building", body=f"Building removed from {plot_sku}", skus=[plot_sku], by=by)
    catalog.reindex(s, tenant.id)


def after_import(s, tenant: Tenant, items: dict[str, Item]) -> None:
    """A catalog CSV rewrites a plot's price and details: keep the new land price, then describe the building again."""
    for sku, b in all_of(s, tenant.id).items():
        if sku in items:
            b.land_price = items[sku].price
            _describe(items[sku], b)
