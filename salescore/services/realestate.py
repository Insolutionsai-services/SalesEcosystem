"""Real-estate view of the same tables: a plot is a catalog item, a sale is a won order, a booking is an open quote,
a client is a broker who brings leads (a lead's attrs["client"] names theirs; source "lead" = our own lead)."""
from collections import defaultdict

from sqlalchemy import select

from ..core.models import Building, Client, Contact, Item, Quote, Tenant
from ..core.playbook import setting
from . import buildings
from .activity import log_activity
from .catalog import get_items, reindex
from .quotes import PAID_SLACK

SIDE_FT, MAX_ROWS = (5, 2000), 200


def enabled(tenant: Tenant) -> bool:
    return setting(tenant, "industry") == "realestate"


def _sales(s, tid: int) -> tuple[dict, dict]:
    """(sku -> won order, sku -> open quote) with each customer attached. The latest quote wins when a plot has several."""
    sold, booked = {}, {}
    rows = s.execute(select(Quote, Contact).join(Contact, Contact.id == Quote.contact_id).where(
        Quote.tenant_id == tid, Quote.status.in_(("won", "sent", "pending_approval"))).order_by(Quote.id)).all()
    for q, c in rows:
        for ln in q.lines:
            (sold if q.status == "won" else booked)[ln["sku"]] = (q, c)
    return sold, booked


def _who(q: Quote, c: Contact) -> dict:
    paid = q.paid_amount or 0
    client = c.attrs.get("client")
    return {"quote_id": q.id, "contact_id": c.id, "name": c.name or c.phone, "phone": c.phone, "price": q.total, "paid": paid,
            "due": round(max(0, q.total - paid), 2), "date": (q.closed_at or q.created_at).date().isoformat(),
            "source": "Client" if client else "Our lead", "client": client or None}


def _building(b: Building, flats: list[Item], state) -> dict:
    """The building on a plot for the blueprint: how it is made up, and every flat with its status, parking and buyer."""
    c, rows = b.config, []
    for f in flats:
        status, who = state(f.sku)
        rows.append({"sku": f.sku, "no": f.attrs["flat_no"], "floor": f.attrs["floor"], "bhk": f.attrs["bhk"], "area": f.attrs["area_sqft"],
                     "price": f.price, "parking": buildings.slots(f), "parking_at": f.attrs.get("parking_at"), "status": status, "buyer": who})
    return {**c, "land_price": b.land_price, "levels": [{"n": n, "name": buildings.floor_name(n), **buildings.floor_mix(c, n)} for n in range(c["floors"])],
            "parking_at": buildings.parking_place(c), "flats": rows}


def _number(v, lo: float, hi: float) -> float | None:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if lo <= n <= hi else None


def _sides(a: dict, size: int | None) -> dict:
    """Breadth (the road side) and length in feet. Not entered yet: estimated from the area as 2 by 3, and marked so nobody takes it for a measurement."""
    breadth, length = _number(a.get("breadth_ft"), *SIDE_FT), _number(a.get("length_ft"), *SIDE_FT)
    if breadth and length:
        return {"breadth": breadth, "length": length, "measured": True}
    breadth = ((size or 200) * 9 / 1.5) ** .5
    return {"breadth": round(breadth), "length": round(breadth * 1.5), "measured": False}


def save_layout(s, tenant: Tenant, skus: list[str], breadth: float | None, length: float | None, row: int | None, by: str | None = None) -> dict:
    """The sides and the row of one or many plots. A blank field keeps what each plot has. The area a plot is sold by is never changed."""
    if (breadth is None) != (length is None):
        raise ValueError("enter both the breadth and the length")
    if breadth is None and row is None:
        raise ValueError("enter the breadth and length, or a row")
    if breadth is not None and not (_number(breadth, *SIDE_FT) and _number(length, *SIDE_FT)):
        raise ValueError(f"breadth and length must be between {SIDE_FT[0]} and {SIDE_FT[1]} feet")
    if row is not None and not 1 <= row <= MAX_ROWS:
        raise ValueError(f"row must be between 1 and {MAX_ROWS}")
    items = get_items(s, tenant.id, skus)
    missing = [k for k in skus if k not in items or buildings.is_flat(items[k])]
    if not skus or missing:
        raise ValueError(f"choose a plot first{': ' + ', '.join(missing) + ' is not a plot' if missing else ''}")
    new = {k: v for k, v in {"breadth_ft": breadth, "length_ft": length, "layout_row": row}.items() if v is not None}
    for item in items.values():
        item.attrs = {**item.attrs, **new}
    log_activity(s, tenant.id, None, "layout", body=f"Layout updated for {len(items)} plots", skus=sorted(items), by=by)
    reindex(s, tenant.id)  # customers can ask for the size right away
    return {"plots": len(items)}


def plots(s, tenant: Tenant) -> dict:
    """Every venture with its plots. A plot is available, booked or sold; "partial" = its building is selling flat by flat."""
    sold, booked = _sales(s, tenant.id)
    built, flats = buildings.all_of(s, tenant.id), buildings.flats_of(s, tenant.id)

    def state(sku: str) -> tuple[str, dict | None]:
        status = "sold" if sku in sold else "booked" if sku in booked else "available"
        return status, _who(*(sold.get(sku) or booked[sku])) if status != "available" else None

    ventures: dict[str, dict] = {}
    for item in s.scalars(select(Item).where(Item.tenant_id == tenant.id).order_by(Item.id)):
        if buildings.is_flat(item):
            continue  # listed under its plot
        a = item.attrs
        num = lambda k: int(float(a[k])) if a.get(k) else None  # noqa: E731  -- CSV attributes arrive as text
        status, who = state(item.sku)
        building = _building(built[item.sku], flats.get(item.sku, []), state) if item.sku in built else None
        if building and status == "available" and any(f["status"] != "available" for f in building["flats"]):
            status = "sold" if all(f["status"] == "sold" for f in building["flats"]) else "partial"
        v = ventures.setdefault(a.get("venture") or "Other", {"name": a.get("venture") or "Other", "location": a.get("location"),
                                                             "plots": [], "available": 0, "booked": 0, "sold": 0, "partial": 0, "sold_value": 0.0,
                                                             "flats": {"available": 0, "booked": 0, "sold": 0}})
        v[status] += 1
        if building:
            for f in building["flats"]:
                v["flats"][status if who else f["status"]] += 1  # sold whole: every flat went with it
                v["sold_value"] += f["price"] if f["status"] == "sold" else 0
        v["sold_value"] += item.price if item.sku in sold else 0
        v["plots"].append({"sku": item.sku, "no": num("plot_no"), "size": num("size_sqyd"), **_sides(a, num("size_sqyd")), "row": int(_number(a.get("layout_row"), 1, MAX_ROWS) or 0), "facing": a.get("facing"),
                           "road": num("road_ft"), "corner": bool(a.get("corner")), "price": item.price, "status": status, "buyer": who, "building": building})
    for v in ventures.values():
        v["sold_value"] = round(v["sold_value"], 2)
        v["plots"].sort(key=lambda p: p["no"] or 0)
        per_row = 10 if len(v["plots"]) > 60 else 5
        for i, p in enumerate(v["plots"]):
            p["row"] = p["row"] or i // per_row + 1  # no row entered: by plot number
    return {"ventures": list(ventures.values())}


def _score(leads: int, buyers: int, value: float, top_value: float, collected: float, billed: float) -> int:
    """0-100: how many of the leads they brought bought (50), how much they sold vs the best client (30), how much of it was paid (20)."""
    conversion = buyers / leads if leads else 0
    return round(50 * conversion + 30 * (value / top_value if top_value else 0) + 20 * (collected / billed if billed else 0))


def _lead_rows(s, tid: int, leads: list[Contact]) -> list[dict]:
    won = defaultdict(list)
    for q in s.scalars(select(Quote).where(Quote.tenant_id == tid, Quote.status == "won")):
        won[q.contact_id].append(q)
    rows = []
    for c in leads:
        orders = won[c.id]
        billed, paid = sum(q.total for q in orders), sum(q.paid_amount or 0 for q in orders)
        rows.append({"id": c.id, "name": c.name or c.phone, "phone": c.phone, "stage": c.stage, "score": c.score,
                     "plots": [ln["sku"] for q in orders for ln in q.lines], "value": round(billed, 2), "paid": round(paid, 2),
                     "due": round(billed - paid, 2) if billed - paid > PAID_SLACK else 0, "city": c.attrs.get("city"), "budget": c.attrs.get("budget")})
    return sorted(rows, key=lambda x: (-x["value"], -(x["score"] or 0)))


def _totals(leads: list[dict]) -> dict:
    return {"leads": len(leads), "buyers": sum(bool(x["plots"]) for x in leads), "plots": sum(len(x["plots"]) for x in leads),
            "value": round(sum(x["value"] for x in leads), 2), "paid": round(sum(x["paid"] for x in leads), 2),
            "due": round(sum(x["due"] for x in leads), 2), "list": leads}


def add_client(s, tenant: Tenant, name: str, phone: str | None = None, city: str | None = None, commission_pct: float = 0) -> Client:
    name = name.strip()
    if not name:
        raise ValueError("client name is needed")
    if any(n.casefold() == name.casefold() for n in s.scalars(select(Client.name).where(Client.tenant_id == tenant.id))):
        raise ValueError(f"a client named {name} already exists")  # leads are linked to their client by name
    client = Client(tenant_id=tenant.id, name=name, phone=(phone or "").strip() or None, city=(city or "").strip() or None,
                    commission_pct=commission_pct)
    s.add(client)
    s.flush()
    return client


def clients(s, tenant: Tenant) -> dict:
    """Clients (the brokers who bring leads), each with their leads' purchases, commission and a score; our own leads are listed apart."""
    by_client = defaultdict(list)
    for c in s.scalars(select(Contact).where(Contact.tenant_id == tenant.id)):
        by_client[c.attrs.get("client")].append(c)
    rows = []
    for cl in s.scalars(select(Client).where(Client.tenant_id == tenant.id).order_by(Client.id)):
        row = {"id": cl.id, "name": cl.name, "phone": cl.phone, "city": cl.city, "commission_pct": cl.commission_pct,
               **_totals(_lead_rows(s, tenant.id, by_client.pop(cl.name, [])))}
        row["commission"] = round(row["paid"] * cl.commission_pct / 100, 2)  # earned on the money actually received
        rows.append(row)
    top = max((r["value"] for r in rows), default=0)
    for r in rows:
        r["score"] = _score(r["leads"], r["buyers"], r["value"], top, r["paid"], r["value"])
    rows.sort(key=lambda r: -r["value"])
    own = _totals(_lead_rows(s, tenant.id, [c for k, group in by_client.items() for c in group]))  # no client, or one not on the list
    return {"clients": rows, "own": own, "leads": own["leads"] + sum(r["leads"] for r in rows),
            "sold_value": round(own["value"] + sum(r["value"] for r in rows), 2), "via_clients": round(sum(r["value"] for r in rows), 2),
            "commission": round(sum(r["commission"] for r in rows), 2), "due": round(own["due"] + sum(r["due"] for r in rows), 2)}
