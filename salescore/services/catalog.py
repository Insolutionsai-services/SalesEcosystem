"""The tenant's catalog: anything they sell (SKU, plot, service, plan). Prices live here, nowhere else."""
from sqlalchemy import select

from ..core.models import Item, Tenant
from ..core.playbook import setting
from ..core.utils import parse_csv
from ..ml import store
from ..ml.text_index import TextIndex
from .activity import log_activity

MIN_MATCH = 0.05


LAYOUT = ("breadth_ft", "length_ft", "layout_row")  # where a plot stands in the layout and its sides, in feet


def item_dict(item: Item) -> dict:
    return {"sku": item.sku, "name": item.name, "description": item.description, "price": item.price,
            "currency": item.currency, "stock": item.stock, **item.attrs}


def item_doc(item: Item) -> str:
    """The text an item is matched on."""
    return " ".join(map(str, [item.sku, item.name, item.description or "", *item.attrs.values()]))


def get_items(s, tenant_id: int, skus) -> dict[str, Item]:
    return {i.sku: i for i in s.scalars(select(Item).where(Item.tenant_id == tenant_id, Item.sku.in_(list(skus))))}


def change_stock(s, tenant: Tenant, item: Item, stock: float | None, reason: str, by: str | None = None) -> None:
    """The one way stock changes (sales, hand edits): every change is written to the activity log with before and after."""
    if item.stock == stock:
        return
    log_activity(s, tenant.id, None, "stock", body=reason, sku=item.sku, name=item.name, before=item.stock, after=stock, by=by)
    item.stock = stock


def reindex(s, tenant_id: int) -> None:
    """After items are added or deleted: refresh only the item index inside the trained brain (lead model and FAQ stay as they are)."""
    brain = store.load(tenant_id)
    if brain:
        s.flush()
        brain.catalog = build_index(s, tenant_id)
        store.save(tenant_id, brain)


def add_item(s, tenant: Tenant, sku: str, name: str, price: float, stock: float | None = None, description: str | None = None,
             attrs: dict | None = None, by: str | None = None) -> Item:
    if get_items(s, tenant.id, [sku]):
        raise ValueError(f"{sku} is already in the catalog. Use Update stock to change it")
    item = Item(tenant_id=tenant.id, sku=sku, name=name, price=price, stock=stock, description=description or None,
                currency=setting(tenant, "currency"), attrs=attrs or {})
    s.add(item)
    log_activity(s, tenant.id, None, "stock", body="Item added", sku=sku, name=name, before=None, after=stock, by=by)
    return item


def delete_item(s, tenant: Tenant, item: Item, by: str | None = None) -> None:
    from . import buildings  # buildings imports this module
    if buildings.is_flat(item) or item.sku in buildings.all_of(s, tenant.id):
        raise ValueError(f"{item.sku} belongs to a building. Change or remove the building in Settings first")
    log_activity(s, tenant.id, None, "stock", body="Item deleted", sku=item.sku, name=item.name, before=item.stock, after=None, by=by, deleted=True)
    s.delete(item)


def build_index(s, tenant_id: int) -> TextIndex:
    items = s.scalars(select(Item).where(Item.tenant_id == tenant_id)).all()
    return TextIndex([i.sku for i in items], [item_doc(i) for i in items])


def catalog_index(s, tenant_id: int) -> TextIndex:
    """The trained index (instant); built on the fly only if the tenant has never been trained."""
    brain = store.load(tenant_id)
    return brain.catalog if brain else build_index(s, tenant_id)


def search_catalog(s, tenant_id: int, query: str, k: int = 5) -> list[dict]:
    """Fuzzy match free text ("2 inch pvc elbow", "east facing plot"). Price and stock are read live from the DB."""
    # ponytail: TF-IDF char n-grams are fine to ~50k items; move to pgvector + embeddings beyond that
    hits = catalog_index(s, tenant_id).search(query, k, MIN_MATCH)
    items = get_items(s, tenant_id, [sku for sku, _ in hits])
    if hits and not items:  # the saved index is from an older catalog: rebuild it once from the live one
        reindex(s, tenant_id)
        hits = catalog_index(s, tenant_id).search(query, k, MIN_MATCH)
        items = get_items(s, tenant_id, [sku for sku, _ in hits])
    return [item_dict(items[sku]) | {"match": round(score, 3)} for sku, score in hits if sku in items]


def import_catalog(s, tenant: Tenant, text: str) -> int:
    """CSV with sku, name, price; optional description, currency, stock; other columns become attributes."""
    rows = parse_csv(text)
    existing = get_items(s, tenant.id, [r.get("sku") for r in rows])
    for row in rows:
        if not row.get("sku") or not row.get("name") or not row.get("price"):
            raise ValueError(f"catalog row needs sku, name, price: {row}")
        sku = row.pop("sku")
        item = existing.get(sku)
        is_new = item is None
        item = item or Item(tenant_id=tenant.id, sku=sku)
        item.name, item.price = row.pop("name"), float(row.pop("price"))
        item.description = row.pop("description", None) or None
        item.currency = row.pop("currency", None) or setting(tenant, "currency")
        stock = row.pop("stock", None)
        new_stock = float(stock) if stock else None
        if is_new:
            item.stock = new_stock
            log_activity(s, tenant.id, None, "stock", body="Item added (catalog import)", sku=sku, name=item.name, before=None, after=new_stock)
        else:
            change_stock(s, tenant, item, new_stock, "Catalog import")
        kept = {k: v for k, v in (item.attrs or {}).items() if k in LAYOUT}  # a price list without measurements keeps the ones already entered
        item.attrs = {**kept, **{k: v for k, v in row.items() if v}}
        s.add(item)
        existing[sku] = item
    from . import buildings  # buildings imports this module
    buildings.after_import(s, tenant, existing)
    return len(rows)


def list_items(s, tenant_id: int, limit: int = 1000) -> list[dict]:
    return [item_dict(i) for i in s.scalars(select(Item).where(Item.tenant_id == tenant_id).order_by(Item.sku).limit(limit))]
