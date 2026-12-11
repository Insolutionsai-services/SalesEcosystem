"""The real-estate demo company: plots by venture, who bought what, brokers, and that other companies never see any of it."""
import pytest

from salescore.dev_estates import ESTATES_USER, seed_estates
from salescore.services import realestate
from salescore.services.users import check_login


@pytest.fixture
def estates(s):
    return seed_estates(s)


def test_plots_by_venture_with_buyers(s, estates):
    ventures = {v["name"]: v for v in realestate.plots(s, estates)["ventures"]}
    assert list(ventures) == ["Sunrise Meadows", "Lakeview Heights"]
    assert all(len(v["plots"]) == 25 and v["available"] + v["booked"] + v["sold"] == 25 for v in ventures.values())
    sold = next(p for p in ventures["Sunrise Meadows"]["plots"] if p["status"] == "sold")
    assert sold["buyer"]["price"] == sold["price"] and sold["buyer"]["source"] in ("Our lead", "Broker")


CONFIG = {"floors": 4, "bhk2": 1, "bhk3": 1, "lifts": 1, "parking_per_flat": 1, "exceptions": {"0": {"use": "parking"}, "3": {"use": "flats", "bhk2": 0, "bhk3": 1}},
          "types": {"2": {"area": 1100, "price": 6_000_000}, "3": {"area": 1500, "price": 8_000_000}}}


def _free(s, t, n=2):
    return [p for v in realestate.plots(s, t)["ventures"] for p in v["plots"] if p["status"] == "available"][:n]


def _plot(s, t, sku):
    return next(p for v in realestate.plots(s, t)["ventures"] for p in v["plots"] if p["sku"] == sku)


def _buyer(s, t, n=0):
    from sqlalchemy import select
    from salescore.core.models import Contact
    return s.scalars(select(Contact).where(Contact.tenant_id == t.id)).all()[n]


def test_building_makes_flats_with_parking(s, estates):
    from salescore.services import buildings, catalog, estate_ai
    a, b = (p["sku"] for p in _free(s, estates))
    land = _plot(s, estates, a)["price"]
    count = len(estate_ai._plots(s, estates))
    assert buildings.save(s, estates, [a, b], CONFIG) == {"plots": 2, "flats": 10}
    built = _plot(s, estates, a)["building"]
    assert [f["no"] for f in built["flats"]] == ["101", "102", "201", "202", "301"]  # parking on the ground, one 3 BHK on top
    assert [f["bhk"] for f in built["flats"]] == [2, 3, 2, 3, 3] and [f["parking"] for f in built["flats"]] == [[1], [2], [3], [4], [5]]
    assert built["parking_at"] == "Ground floor" and _plot(s, estates, a)["price"] == 36_000_000  # whole building = all its flats
    assert sum(len(v["plots"]) for v in realestate.plots(s, estates)["ventures"]) == 50  # flats are not counted as plots
    assert len(estate_ai._plots(s, estates)) == count - 2  # and don't skew the land rates
    # a catalog CSV rewrites the plot's row: the building survives, the new land price is remembered
    catalog.import_catalog(s, estates, f"sku,name,price,stock,venture,plot_no,size_sqyd\n{a},Plot again,4100000,1,Sunrise Meadows,1,200")
    assert _plot(s, estates, a)["price"] == 36_000_000 and _plot(s, estates, a)["building"]["land_price"] == 4_100_000
    buildings.remove(s, estates, b)
    assert _plot(s, estates, b)["building"] is None and land != 36_000_000


def test_flats_one_by_one_or_the_whole_building_never_both(s, estates):
    from salescore.services import buildings, catalog, quotes
    a, b = (p["sku"] for p in _free(s, estates))
    buildings.save(s, estates, [a, b], CONFIG)
    who = _buyer(s, estates)
    q = quotes.create_quote(s, estates, who, [{"sku": f"{a}-101"}])
    assert _plot(s, estates, a)["status"] == "partial"
    with pytest.raises(ValueError, match="flat 101 is already booked"):
        quotes.create_quote(s, estates, who, [{"sku": a}])
    quotes.close_quote(s, estates, q, "won")
    assert catalog.get_items(s, estates.id, [a])[a].stock == 0  # the whole building is off the market
    whole = quotes.create_quote(s, estates, who, [{"sku": b}])
    with pytest.raises(ValueError, match="whole building is booked"):
        quotes.create_quote(s, estates, who, [{"sku": f"{b}-101"}])
    quotes.close_quote(s, estates, whole, "won")
    assert _plot(s, estates, b)["status"] == "sold" and catalog.get_items(s, estates.id, [f"{b}-101"])[f"{b}-101"].stock == 0
    with pytest.raises(ValueError, match="can't be changed"):
        buildings.save(s, estates, [b], CONFIG)


def test_changing_a_building_keeps_booked_flats(s, estates):
    from salescore.services import buildings, catalog, quotes
    a = _free(s, estates, 1)[0]["sku"]
    buildings.save(s, estates, [a], CONFIG)
    quotes.create_quote(s, estates, _buyer(s, estates), [{"sku": f"{a}-202"}])
    dearer = {**CONFIG, "floors": 6, "parking_per_flat": 2, "types": {"2": {"area": 1100, "price": 7_000_000}, "3": {"area": 1500, "price": 9_000_000}}}
    buildings.save(s, estates, [a], dearer)
    flats = {f["no"]: f for f in _plot(s, estates, a)["building"]["flats"]}
    assert flats["202"]["price"] == 8_000_000 and flats["202"]["parking"] == [4] and flats["502"]["price"] == 9_000_000
    taken = [n for f in flats.values() for n in f["parking"]]
    assert len(taken) == len(set(taken))  # no slot is given twice
    for bad in ({**CONFIG, "floors": 2, "exceptions": {}}, {**CONFIG, "bhk2": 2, "bhk3": 0}):
        with pytest.raises(ValueError, match="202 is already booked"):
            buildings.save(s, estates, [a], bad)
    with pytest.raises(ValueError, match="building stays"):
        buildings.remove(s, estates, a)
    with pytest.raises(ValueError, match="belongs to a building"):
        catalog.delete_item(s, estates, catalog.get_items(s, estates.id, [f"{a}-101"])[f"{a}-101"])


def test_demo_company_gets_its_buildings(s, estates):
    from salescore.dev_estates import add_demo_buildings
    from salescore.services import buildings
    add_demo_buildings(s, estates)
    ventures = realestate.plots(s, estates)["ventures"]
    built = [p["sku"] for v in ventures for p in v["plots"] if p["building"]]
    assert all(v["flats"]["available"] for v in ventures) and any(p["status"] == "available" and not p["building"] for v in ventures for p in v["plots"])
    for sku in built:
        buildings.remove(s, estates, sku)
    add_demo_buildings(s, estates)  # removed by the app itself: they come back
    assert set(buildings.all_of(s, estates.id)) == set(built)
    for sku in built:
        buildings.remove(s, estates, sku, by="Sales lead")
    add_demo_buildings(s, estates)
    assert not buildings.all_of(s, estates.id)  # removed by a person: they stay removed


def test_plots_are_drawn_from_their_measurements(s, estates):
    from salescore.services import catalog
    plots = [p for v in realestate.plots(s, estates)["ventures"] for p in v["plots"]]
    assert all(p["measured"] and abs(p["breadth"] * p["length"] / 9 - p["size"]) < 1 for p in plots)  # the demo sides match the area sold
    assert [p["row"] for p in plots[:6]] == [1, 1, 1, 1, 1, 2]
    a, b = plots[0]["sku"], plots[7]["sku"]
    assert realestate.save_layout(s, estates, [a, b], 35, 52.5, 4) == {"plots": 2}
    assert [(_plot(s, estates, k)["breadth"], _plot(s, estates, k)["length"], _plot(s, estates, k)["row"]) for k in (a, b)] == [(35, 52.5, 4)] * 2
    realestate.save_layout(s, estates, [a], None, None, 2)  # only the row: the sides stay
    assert _plot(s, estates, a)["breadth"] == 35 and _plot(s, estates, a)["row"] == 2 and _plot(s, estates, a)["size"] == plots[0]["size"]
    # a price list without measurements keeps them; a plot that never had any is estimated and says so
    catalog.import_catalog(s, estates, f"sku,name,price,venture,plot_no,size_sqyd\n{a},Plot 1,4100000,Sunrise Meadows,1,200\nSM-99,Plot 99,4100000,Sunrise Meadows,99,150\n")
    assert _plot(s, estates, a)["breadth"] == 35
    new = _plot(s, estates, "SM-99")
    assert not new["measured"] and (new["breadth"], new["length"]) == (30, 45)
    for bad, why in (((30, None, None), "both"), ((None, None, None), "breadth and length"), ((0, 60, None), "between"), ((float("nan"), 60, None), "between"), ((30, 60, 0), "row")):
        with pytest.raises(ValueError, match=why):
            realestate.save_layout(s, estates, [a], *bad)
    with pytest.raises(ValueError, match="nope is not a plot"):
        realestate.save_layout(s, estates, [a, "nope"], 30, 60, None)


def test_building_form_is_checked():
    from salescore.services import buildings
    for bad, why in (({"floors": 0}, "Floors"), ({"bhk2": 0, "bhk3": 0}, "every floor"), ({"types": {}}, "area and price"), ({"lifts": 99}, "Lifts"),
                     ({"exceptions": {"9": {"use": "parking"}}}, "Exception floor"), ({"exceptions": {str(n): {"use": "shops"} for n in range(4)}}, "at least one floor"),
                     ({"floors": "x"}, "whole number"), ({"floors": 40, "bhk2": 12, "bhk3": 0, "exceptions": {}}, "at most 240")):
        with pytest.raises(ValueError, match=why):
            buildings.clean({**CONFIG, **bad})


def test_clients_are_brokers_with_their_leads(s, estates):
    data = realestate.clients(s, estates)
    assert [c["name"] for c in data["clients"]][0] == "Ramesh Reddy" and len(data["clients"]) == 4
    ramesh = data["clients"][0]
    assert ramesh["buyers"] and ramesh["score"] > 0 and sum(x["value"] for x in ramesh["list"]) == ramesh["value"]
    assert ramesh["commission"] == round(ramesh["paid"] * ramesh["commission_pct"] / 100, 2)
    assert data["own"]["leads"] == 8 and data["leads"] == 24  # our own leads are not a client
    assert data["via_clients"] + data["own"]["value"] == data["sold_value"]


def test_sign_in_is_in_the_database_and_only_estates_has_the_pages(s, tenant, estates):  # tenant first: its fixture expects one company
    email, _, _, password = ESTATES_USER
    assert check_login(s, email, password).tenant_id == estates.id
    assert realestate.enabled(estates) and not realestate.enabled(tenant)
    assert seed_estates(s).id == estates.id  # running twice adds nothing


def test_messages_become_wants_and_matches(s, tenant, estates):
    from salescore.services import estate_ai
    words = {"lakeview": "Lakeview Heights", "sunrise": "Sunrise Meadows"}
    w = estate_ai.parse_wants("need a 200 yard east facing plot under 38 lakhs in Lakeview", words)
    assert w == {"budget": 3_800_000, "size": 200, "facing": "east", "venture": "Lakeview Heights"}
    assert estate_ai.parse_wants("budget 1.2 crore", words) == {"budget": 12_000_000}
    plot = {"price": 3_800_000, "size": 200, "facing": "North-East", "venture": "Lakeview Heights"}
    assert estate_ai.match_score(plot, w) == 100
    assert estate_ai.match_score({**plot, "price": 4_600_000}, w) is None  # more than 15% over budget
    assert estate_ai.match_score({**plot, "venture": "Sunrise Meadows"}, w) is None  # named venture must match
    assert estate_ai.inr(6046200) == "₹60,46,200"


def test_alerts_and_exact_answers(s, tenant, estates):
    from salescore.core.utils import now
    from salescore.services import estate_ai
    found = {a["key"]: a for a in estate_ai.alerts(s, estates, now())}
    assert found["double"]["severity"] == "critical" and found["double"]["count"] == 2
    assert found["discount"]["count"] == 1 and found["dues"]["count"] >= 1 and all(a["formula"] for a in found.values())
    assert "Ramesh Reddy" in estate_ai.quick_answer(s, estates, "Which broker has the most pending dues?")
    assert estate_ai.quick_answer(s, estates, "tell me a joke") is None
    assert "Available plots" in estate_ai.quick_answer(s, estates, "how many plots are available in lakeview?")


def test_add_and_delete_client(s, tenant):
    from fastapi.testclient import TestClient

    from salescore.api import deps
    from salescore.api.app import app
    from salescore.core.models import Contact

    tenant.playbook = {**tenant.playbook, "industry": "realestate"}
    s.add(Contact(tenant_id=tenant.id, name="Ravi", phone="919840000001", attrs={"client": "Sri Realty"}))
    s.commit()
    app.dependency_overrides[deps.db] = lambda: s
    try:
        web, h, url = TestClient(app), {"X-API-Key": tenant.api_key}, "/v1/realestate/clients"
        new = web.post(url, json={"name": " Sri Realty ", "commission_pct": 2}, headers=h).json()
        assert web.post(url, json={"name": "sri realty"}, headers=h).status_code == 422  # same broker twice
        assert web.post(url, json={"name": "X", "commission_pct": 101}, headers=h).status_code == 422
        assert web.get(url, headers=h).json()["clients"][0]["leads"] == 1
        assert web.delete(f"{url}/{new['id']}", headers=h).status_code == 200
        after = web.get(url, headers=h).json()
        assert after["clients"] == [] and after["own"]["leads"] == 1  # the lead is kept
    finally:
        app.dependency_overrides.clear()


def test_buy_advice_rule():
    from salescore.services.estate_ai import advice

    assert advice(available=4, waiting=5, recent=0, before=0) == (None, "Buy more")      # more waiting than left
    assert advice(available=4, waiting=0, recent=2, before=2) == (2.0, "Buy more")       # 2 sales a month: 2 months left
    assert advice(available=10, waiting=0, recent=2, before=2) == (5.0, "Enough stock")
    assert advice(available=10, waiting=0, recent=0, before=0) == (None, "Hold buying")


def test_suggestion_figures_match_the_data(s, tenant, estates):
    import statistics

    from sqlalchemy import select

    from salescore.core.models import Item, Quote
    from salescore.core.utils import now
    from salescore.services import estate_ai

    data = estate_ai.suggestions(s, estates, now())
    won = s.scalars(select(Quote).where(Quote.tenant_id == estates.id, Quote.status == "won")).all()
    owed = round(sum(q.total - (q.paid_amount or 0) for q in won if q.total - (q.paid_amount or 0) > 1), 2)
    pay = data["payments"]
    assert pay["total"] == owed == round(sum(a["amount"] for a in pay["ages"]), 2)

    items = {i.sku: i for i in s.scalars(select(Item).where(Item.tenant_id == estates.id))}
    for row in data["pricing"]:
        rates = [ln["amount"] / float(items[ln["sku"]].attrs["size_sqyd"]) for q in won for ln in q.lines
                 if items[ln["sku"]].attrs["venture"] == row["venture"]]
        assert row["sales"] == len(rates) and row["low"] == round(min(rates)) and row["median"] == round(statistics.median(rates))
        assert row["history_min"] == (row["median"] if row["high_demand"] else row["low"])
    assert sum(r["sold"] for r in data["market"]["venture"]) == len({ln["sku"] for q in won for ln in q.lines})
    assert data["engage"] and all(a["quiet_days"] >= b["quiet_days"] for a, b in zip(data["engage"], data["engage"][1:]))
