"""/v1 endpoints. Routes only parse, authorise and commit; all logic lives in services/ and workflows/."""
import os
import secrets
from pathlib import Path

import httpx

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select

from ..ai import llm
from ..analytics import report
from ..analytics.metrics import analyse
from ..analytics.team import feed, roster
from ..analytics.training import train_tenant
from ..core import agents as agent_config
from ..core.config import PUBLIC_BASE_URL
from ..core.models import Activity, Campaign, Client, Contact, Quote, Task, Tenant, User
from ..core.playbook import setting
from ..core.utils import norm_email, norm_phone, now
from ..marketing import attribution, audience, distribution, orchestrator, poster, strategy
from ..services import access, activity, buildings, pricing, catalog, channels, compliance, contacts, plan, quotes, estate_ai, realestate, receipt, tasks, users, voice_auto
from ..workflows import approvals, copilot, followups, inbound, photo_order, scheduler
from . import schemas
from .deps import admin_user, agent_editor, db, manager, owned, require_admin, signed_in, tenant_of, transaction

router = APIRouter(prefix="/v1")


@router.get("/tenants", dependencies=[Depends(require_admin)])
def list_tenants(s=Depends(db)):
    """Platform owner: every company, where it came from and how far its trial is. Sign-ups from outreach carry source="mail ..."."""
    return [{"id": t.id, "name": t.name, "plan": t.plan, "since": t.plan_started_at.date().isoformat(), "source": t.source, "api_key": t.api_key,
             "members": [u.email for u in s.scalars(select(User).where(User.tenant_id == t.id))],
             "plan_request": (r.data if (r := s.scalars(select(Activity).where(Activity.tenant_id == t.id, Activity.type == "plan_request")
                                                       .order_by(Activity.id.desc()).limit(1)).first()) else None)}
            for t in s.scalars(select(Tenant).order_by(Tenant.id))]


@router.post("/tenants", dependencies=[Depends(require_admin)])
def create_tenant(body: schemas.NewTenant, s=Depends(db)):
    owner = body.model_dump(include={"owner_email", "owner_name", "owner_password"})
    tenant = Tenant(plan="unlimited", **body.model_dump(exclude=set(owner)))  # created by the platform owner: no trial caps
    with transaction(s):
        s.add(tenant)
        s.flush()
        if body.owner_email:
            users.create_user(s, tenant.id, body.owner_email, body.owner_name, body.owner_password or "", "admin")
    return {"id": tenant.id, "api_key": tenant.api_key}


@router.get("/brand")
def brand():
    """Public: the name on the sign-in page. A company's own name shows once its people are signed in."""
    return {"name": "GYC"}


def code_version() -> float:
    """Newest modification time of the server's Python code."""
    return max(p.stat().st_mtime for p in PACKAGE_DIR.rglob("*.py"))


PACKAGE_DIR = Path(__file__).resolve().parent.parent
STARTED_WITH = code_version()


@router.get("/me")
def me(t: Tenant = Depends(tenant_of), user: User | None = Depends(signed_in)):
    return {"id": t.id, "name": t.name, "user": schemas.user_out(user) if user else None, "channel": setting(t, "channel"), "currency": setting(t, "currency"), "industry": setting(t, "industry"),
            "stale": code_version() > STARTED_WITH}  # code changed since start: the UI asks for a restart


def channel_status(t: Tenant) -> dict:
    ok = channels.ready(t)
    return {"channel": setting(t, "channel"),
            "whatsapp": {"ready": ok["whatsapp"], "phone_id": t.wa_phone_id or "", "has_token": bool(t.wa_token),
                         "webhook": f"{PUBLIC_BASE_URL.rstrip('/')}/webhooks/whatsapp"},
            "email": {"ready": ok["email"], "from": os.getenv("SMTP_FROM") or ""}}


@router.get("/channels")
def get_channels(t: Tenant = Depends(tenant_of)):
    """Which ways out are connected. WhatsApp details are saved per company; email comes from SMTP_* in .env."""
    return channel_status(t)


@router.put("/channels/whatsapp", dependencies=[Depends(manager)])
def set_whatsapp(body: schemas.WhatsAppSetup, t: Tenant = Depends(tenant_of), s=Depends(db)):
    if body.phone_id.strip() and plan.is_trial(t):
        raise plan.PlanLimit("public_messaging")
    with transaction(s):
        t.wa_phone_id = body.phone_id.strip() or None
        if body.token.strip():
            t.wa_token = body.token.strip()
        if not t.wa_phone_id:
            t.wa_token = None  # disconnect
    return channel_status(t)


def _ai_status(t: Tenant) -> dict:
    """Whether the company uses its own AI key. The key never leaves the server (only its last 4 characters), and no model names do."""
    return {"has_key": bool(t.gemini_key), "hint": f"••••{t.gemini_key[-4:]}" if t.gemini_key else ""}


@router.get("/ai")
def ai_status(t: Tenant = Depends(tenant_of)):
    return _ai_status(t)


@router.put("/ai/key", dependencies=[Depends(manager)])
def set_gemini_key(body: schemas.GeminiKey, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Saves the company's Gemini key after Google accepts it; a blank key removes it (back to open-source models)."""
    key = body.key.strip()
    s.commit()  # hand the DB connection back while Google is called (up to a few seconds)
    with transaction(s):  # maps a rejected key to a 422
        model = llm.pick_gemini_model(key) if key else None  # also proves Google accepts the key
    with transaction(s):
        t.gemini_key, t.gemini_model = key or None, model
    return _ai_status(t)


@router.post("/channels/test", dependencies=[Depends(manager)])
def test_channel(body: schemas.ChannelTest, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Sends one test message straight out (no consent rules: it goes to your own number or inbox)."""
    email = norm_email(body.to) if "@" in body.to else None
    phone = None if email else norm_phone(body.to)
    if not (email or phone):
        raise HTTPException(422, "enter a phone number or an email address")
    if not plan.own_address(t, email) or (plan.is_trial(t) and not email):
        raise HTTPException(403, f"On the free plan, tests go only to your own email, {t.owner_email}.")
    probe = Contact(tenant_id=t.id, name="Test", phone=phone, email=email)
    if email:
        plan.check(s, t, "emails")   # it leaves from the platform's address, to any address typed in: it counts like any other email
    try:
        used = channels.deliver(t, probe, f"Test message from {t.name}: this channel works.", channel="email" if email else "whatsapp")
    except channels.DELIVERY_ERRORS as e:
        raise HTTPException(502, f"not sent: {e}") from e
    if used == "console":
        raise HTTPException(422, f"{'Email' if email else 'WhatsApp'} isn't connected yet")
    if used == "email" and plan.is_trial(t):
        with transaction(s):
            activity.log_activity(s, t.id, None, "msg_out", "test", "email", kind="test")
    return {"sent": used}


@router.get("/playbook")
def get_playbook(t: Tenant = Depends(tenant_of)):
    return t.playbook


@router.put("/playbook", dependencies=[Depends(manager)])
def put_playbook(playbook: dict, t: Tenant = Depends(tenant_of), s=Depends(db)):
    with transaction(s):
        t.playbook = playbook
        train_tenant(s, t)  # FAQ, intent examples and templates take effect immediately
    return playbook


def _import_contacts(s, t: Tenant, text: str) -> int:
    imported = contacts.import_contacts(s, t, text)
    if setting(t, "auto_first_touch"):
        followups.schedule_first_touch(s, t, imported)
    return len(imported)


IMPORTERS = {"catalog": catalog.import_catalog, "contacts": _import_contacts, "orders": quotes.import_orders}


@router.post("/import/{kind}")
async def import_csv(kind: str, request: Request, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Body: raw CSV. catalog: sku,name,price  contacts: phone or email  orders: phone/email,sku,qty.
    Any extra columns are kept as attributes, so every industry's data fits."""
    importer = IMPORTERS.get(kind)
    if importer is None:
        raise HTTPException(404, f"kind must be one of {sorted(IMPORTERS)}")
    text = (await request.body()).decode("utf-8-sig")
    with transaction(s):
        n = importer(s, t, text)
        s.flush()
        training = train_tenant(s, t)  # new catalog/contacts/orders -> relearn right away
    return {"imported": n, "training": training}


@router.post("/inbound")
def receive(body: schemas.Inbound, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Any channel you integrate yourself (web chat, IndiaMART, portal lead, email parser) posts here."""
    with transaction(s):
        reply = inbound.handle_inbound(s, t, body.text, body.phone, body.email, body.name, body.channel)
    return {"reply": reply}


@router.get("/catalog")
def list_catalog(t: Tenant = Depends(tenant_of), s=Depends(db)):
    return catalog.list_items(s, t.id)


def _item(s, t: Tenant, sku: str):
    item = catalog.get_items(s, t.id, [sku]).get(sku)
    if item is None:
        raise HTTPException(404, "Item not found")
    return item


def _by(user: User | None) -> str:
    return user.email if user else "API key"


@router.put("/catalog/{sku:path}/stock")
def update_stock(sku: str, body: schemas.StockChange, t: Tenant = Depends(tenant_of), user: User | None = Depends(signed_in), s=Depends(db)):
    with transaction(s):
        item = _item(s, t, sku)
        catalog.change_stock(s, t, item, body.stock, body.reason or "Edited by hand", _by(user))
    return catalog.item_dict(item)


@router.post("/catalog", dependencies=[Depends(manager)])
def add_item(body: schemas.NewItem, t: Tenant = Depends(tenant_of), user: User | None = Depends(signed_in), s=Depends(db)):
    with transaction(s):
        item = catalog.add_item(s, t, body.sku, body.name, body.price, body.stock, body.description,
                                {"hsn": body.hsn} if body.hsn else None, _by(user))
        catalog.reindex(s, t.id)  # customers can find the new item right away
    return catalog.item_dict(item)


@router.post("/catalog/delete", dependencies=[Depends(manager)])
def delete_items(body: schemas.DeleteItems, t: Tenant = Depends(tenant_of), user: User | None = Depends(signed_in), s=Depends(db)):
    with transaction(s):
        found = catalog.get_items(s, t.id, body.skus)
        for item in found.values():
            catalog.delete_item(s, t, item, _by(user))
        catalog.reindex(s, t.id)
    return {"deleted": len(found)}


@router.get("/catalog/{sku:path}/history")
def stock_history(sku: str, t: Tenant = Depends(tenant_of), s=Depends(db)):
    rows = s.scalars(select(Activity).where(Activity.tenant_id == t.id, Activity.type == "stock", Activity.data["sku"].as_string() == sku)
                     .order_by(Activity.id.desc()).limit(50))
    return [schemas.activity_out(a) for a in rows]


@router.get("/catalog/search")
def search(q: str, t: Tenant = Depends(tenant_of), s=Depends(db)):
    return catalog.search_catalog(s, t.id, q)


@router.get("/tasks")
def list_tasks(kind: str | None = None, status: str = "open", t: Tenant = Depends(tenant_of), s=Depends(db)):
    """The human work queue: approvals, handoffs, meetings, site visits, callbacks."""
    return [schemas.task_out(x) for x in tasks.list_tasks(s, t.id, status, kind)]


@router.post("/tasks/{task_id}/seen")
def task_seen(task_id: int, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Opening a hand-off's conversation takes it off the queue. Other kinds need a decision, so they stay."""
    with transaction(s):
        task = owned(s, Task, task_id, t)
        if task.kind == "handoff" and task.status == "open":
            task.status = "done"
    return {"status": task.status}


@router.post("/approvals/{task_id}")
def approve(task_id: int, body: schemas.Decision, t: Tenant = Depends(tenant_of), user: User | None = Depends(signed_in),
            s=Depends(db)):
    with transaction(s, error_status=409):
        return approvals.decide(s, t, owned(s, Task, task_id, t), body.approve, body.text, body.send_now,
                                by=user.name if user else "API", send_at=body.send_at, destinations=body.destinations)


@router.get("/contacts")
def list_contacts(t: Tenant = Depends(tenant_of), s=Depends(db)):
    return [schemas.contact_out(c) for c in contacts.list_contacts(s, t.id)]


@router.post("/outreach", dependencies=[Depends(manager)])
def log_outreach(body: schemas.OutreachMail, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """The outreach script mailed a lead outside GYC, or the lead wrote back: record it here so Contacts and the timeline show it."""
    with transaction(s):
        c = contacts.find_or_create_contact(s, t, email=body.email, name=body.name, source="outreach")
        c.attrs = {**c.attrs, **{k: v for k, v in (("kind", body.kind), ("city", body.city)) if v}}
        if body.direction == "in":
            c.last_inbound_at = now()
            if compliance.is_opt_out(body.text):
                c.opted_out = True
            activity.log_activity(s, t.id, c.id, "msg_in", body.text, "email", via="outreach", subject=body.subject)
        else:
            activity.log_activity(s, t.id, c.id, "msg_out", body.subject + "\n\n" + body.text, "email", outreach=body.touch, via="outreach")
    return {"contact_id": c.id}


@router.get("/outreach")
def outreach_summary(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """How the cold outreach is going: every company mailed, how many mails it got, whether it replied or asked to stop."""
    leads = s.scalars(select(Contact).where(Contact.tenant_id == t.id, Contact.source == "outreach").order_by(Contact.id)).all()
    sent = {cid: (n, at) for cid, n, at in s.execute(select(Activity.contact_id, func.count(), func.max(Activity.at)).where(  # mail bodies stay in the DB
        Activity.tenant_id == t.id, Activity.channel == "email", Activity.type == "msg_out", Activity.contact_id.in_([c.id for c in leads]))
        .group_by(Activity.contact_id))} if leads else {}
    out = {c.id: sent.get(c.id, (0,))[0] for c in leads}
    companies = [{"id": c.id, "name": c.name, "email": c.email, "kind": c.attrs.get("kind") or "general", "city": c.attrs.get("city") or "",
                  "mails": out[c.id], "replied": bool(c.last_inbound_at) and not c.opted_out, "stopped": c.opted_out} for c in leads]
    return {"companies_mailed": len(leads), "mails_sent": sum(out.values()),
            "replied": [x["name"] for x in companies if x["replied"]], "stopped": [x["name"] for x in companies if x["stopped"]],
            "last_sent_at": max((at for _, at in sent.values()), default=None), "companies": companies}


@router.get("/contacts/{contact_id}/timeline")
def contact_timeline(contact_id: int, t: Tenant = Depends(tenant_of), s=Depends(db)):
    contact = owned(s, Contact, contact_id, t)
    return {"contact": schemas.contact_out(contact),
            "events": [schemas.activity_out(a) for a in activity.timeline(s, contact.id)]}


@router.get("/quotes")
def list_quotes(status: str | None = None, t: Tenant = Depends(tenant_of), s=Depends(db)):
    return [schemas.quote_out(q) for q in quotes.list_quotes(s, t.id, status)]


@router.get("/campaigns")
def list_campaigns(t: Tenant = Depends(tenant_of), s=Depends(db)):
    return [schemas.campaign_out(c) for c in orchestrator.list_campaigns(s, t.id)]


@router.post("/contacts/{contact_id}/reply")
def human_reply(contact_id: int, body: schemas.HumanReply, t: Tenant = Depends(tenant_of), s=Depends(db)):
    with transaction(s):
        sent = inbound.human_reply(s, t, owned(s, Contact, contact_id, t), body.text, body.resume_bot)
    return {"sent": sent}


@router.post("/contacts/{contact_id}/photo")
async def contact_photo(contact_id: int, request: Request, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Body: a picture the customer sent (PNG, JPEG or WebP, up to 5 MB). The agent reads it and replies with a quote to confirm."""
    data = await request.body()
    with transaction(s):
        reply = photo_order.handle_photo(s, t, owned(s, Contact, contact_id, t), poster.save_upload(data), data)
    return {"reply": reply}


@router.post("/quotes/{quote_id}/close")
def close_quote(quote_id: int, body: schemas.CloseQuote, t: Tenant = Depends(tenant_of), s=Depends(db)):
    with transaction(s):
        quotes.close_quote(s, t, owned(s, Quote, quote_id, t), body.status, body.reason)
    return {"ok": True}


@router.post("/quotes/{quote_id}/payment")
def quote_payment(quote_id: int, body: schemas.Payment, t: Tenant = Depends(tenant_of), s=Depends(db)):
    with transaction(s):
        q = quotes.record_payment(s, t, owned(s, Quote, quote_id, t), body.amount)
        if quotes.is_paid(q):  # fully paid: the receipt goes to the customer
            receipt.send(s, t, q)
    return schemas.quote_out(q)


@router.get("/quotes/{quote_id}/receipt")
def quote_receipt(quote_id: int, t: Tenant = Depends(tenant_of), s=Depends(db)):
    q = owned(s, Quote, quote_id, t)
    if q.status != "won":
        raise HTTPException(409, "receipts are for won orders")
    return Response(receipt.render(s, t, q), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="receipt-{q.id}.pdf"'})


@router.get("/analytics")
def analytics(days: int | None = 30, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Sales dashboard: enquiries, quotes, orders, payments for the last `days` (omit or 0 = all time) + agent results."""
    out = report.report(s, t, days or None)
    if realestate.enabled(t):
        out["ventures"] = [{k: v[k] for k in ("name", "location", "available", "booked", "sold", "sold_value")} for v in realestate.plots(s, t)["ventures"]]
    return out


def _estates(t: Tenant) -> Tenant:
    if not realestate.enabled(t):
        raise HTTPException(404, "this company does not sell plots")
    return t


@router.post("/realestate/clients", dependencies=[Depends(manager)])
def add_estate_client(body: schemas.NewClient, t: Tenant = Depends(tenant_of), s=Depends(db)):
    with transaction(s):
        client = realestate.add_client(s, _estates(t), **body.model_dump())
    return {"id": client.id, "name": client.name}


@router.delete("/realestate/clients/{client_id}", dependencies=[Depends(manager)])
def delete_estate_client(client_id: int, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Removes the broker only: their leads, sales and payments stay and show under direct leads."""
    with transaction(s):
        s.delete(owned(s, Client, client_id, _estates(t)))
    return {"deleted": client_id}


@router.get("/realestate/plots")
def estate_plots(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """The blueprint: every venture with its plots, their status and who bought or booked them."""
    return realestate.plots(s, _estates(t))


@router.put("/realestate/layout", dependencies=[Depends(manager)])
def save_plot_layout(body: schemas.PlotLayout, t: Tenant = Depends(tenant_of), user: User | None = Depends(signed_in), s=Depends(db)):
    """Breadth, length and row of the chosen plots: the Blueprint is drawn from these."""
    with transaction(s):
        return realestate.save_layout(s, _estates(t), body.plots, body.breadth_ft, body.length_ft, body.row, _by(user))


@router.put("/realestate/buildings", dependencies=[Depends(manager)])
def save_building(body: schemas.BuildingSave, t: Tenant = Depends(tenant_of), user: User | None = Depends(signed_in), s=Depends(db)):
    """The building on one or many plots: floors, flats per floor, lifts, parking. Booked and sold flats are never touched."""
    with transaction(s):
        return buildings.save(s, _estates(t), body.plots, body.config, _by(user))


@router.delete("/realestate/buildings/{plot_sku:path}", dependencies=[Depends(manager)])
def remove_building(plot_sku: str, t: Tenant = Depends(tenant_of), user: User | None = Depends(signed_in), s=Depends(db)):
    with transaction(s):
        buildings.remove(s, _estates(t), plot_sku, _by(user))
    return {"removed": plot_sku}


@router.get("/realestate/suggestions")
def estate_suggestions(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """AI suggestions: what to buy, what to charge, payments to collect and leads to call back, each with its formula."""
    return estate_ai.suggestions(s, _estates(t), now())


@router.get("/realestate/clients")
def estate_clients(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Clients (brokers) with the leads they brought, purchases, dues, commission and scores."""
    return realestate.clients(s, _estates(t))


@router.get("/plan")
def plan_status(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Trial banner: days left, limits and usage, and where to book a demo."""
    return plan.status(s, t)


@router.get("/plans")
def plans_page(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Plan & billing page: presets, unit prices built from provider costs, the company's plan and its last plan request."""
    pricing.sync(s)   # prices edited at /admin take effect at once
    last = s.scalars(select(Activity).where(Activity.tenant_id == t.id, Activity.type == "plan_request").order_by(Activity.id.desc()).limit(1)).first()
    st = plan.status(s, t)
    return {**pricing.catalog(), "current": {**pricing.current(t), "days_left": st["days_left"], "expired": st["expired"]},
            "request": last.data if last else None}


@router.get("/pricing/costs", dependencies=[Depends(require_admin)])
def pricing_costs(companies: int | None = None):
    """Platform owner: what each unit costs us per provider, what the customer pays, and so the margin (?companies=25 to plan ahead)."""
    return pricing.cost_sheet(companies)


@router.post("/plan/request")
def request_plan(body: schemas.PlanRequest, user: User = Depends(admin_user), s=Depends(db)):
    """Sales lead: ask for a plan. The price is worked out here, recorded, and the GYC team switches it on after confirming."""
    t = s.get(Tenant, user.tenant_id)
    pricing.sync(s)
    with transaction(s):
        q = pricing.stamp(pricing.quote(body.model_dump()), user.email)
        activity.log_activity(s, t.id, None, "plan_request", f"Asked for the {q['label']} plan", **q)
    return q


@router.post("/campaigns")
def create_campaign(body: schemas.NewCampaign, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """A manager's own campaign idea: still runs Creative -> Verification -> Approval."""
    with transaction(s):
        c = orchestrator.launch_custom(s, t, body.name, body.goal, body.segment, body.channel,
                                       body.writer, body.message, body.visual)
    return schemas.campaign_out(c)


@router.get("/audience/options")
def audience_options(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Standard customer criteria with the values found in this company's data (and how many customers each)."""
    return audience.options(s, t)


@router.post("/audience/preview")
def audience_preview(body: schemas.Audience, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Live count while building an audience: matched, reachable with consent, will receive, holdout."""
    return audience.preview(s, t, body.segment)


@router.get("/campaigns/{campaign_id}/recipients")
def campaign_recipients(campaign_id: int, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Who a sent campaign went to, and how interested each person who replied is."""
    return attribution.recipients(s, t, owned(s, Campaign, campaign_id, t))


@router.post("/campaigns/{campaign_id}/poster")
def campaign_poster(campaign_id: int, body: schemas.PosterWords, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Design (or redesign) the campaign poster with the company name; optional own words."""
    with transaction(s):
        c = orchestrator.redesign_poster(s, t, owned(s, Campaign, campaign_id, t), body.headline, body.subline, body.cta)
    return schemas.campaign_out(c)


@router.post("/campaigns/{campaign_id}/image")
async def campaign_image(campaign_id: int, request: Request, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Body: the company's own poster (PNG, JPEG or WebP, up to 5 MB)."""
    data = await request.body()
    with transaction(s):
        c = orchestrator.attach_upload(s, t, owned(s, Campaign, campaign_id, t), data)
    return schemas.campaign_out(c)


@router.delete("/campaigns/{campaign_id}/image")
def campaign_image_remove(campaign_id: int, t: Tenant = Depends(tenant_of), s=Depends(db)):
    with transaction(s):
        c = orchestrator.remove_image(s, t, owned(s, Campaign, campaign_id, t))
    return schemas.campaign_out(c)


@router.get("/marketing/recommendations")
def recommendations(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Strategy agent: ranked plays (who, offer, channel, when, expected results). No LLM, no cost."""
    return [p.to_dict() for p in strategy.recommend(s, t)]


@router.get("/marketing/destinations")
def marketing_destinations(t: Tenant = Depends(tenant_of)):
    """Where a campaign can go, for the choice on the draft."""
    return distribution.available(t)


@router.post("/marketing/launch")
def launch(body: schemas.LaunchPlay, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Runs Creative -> Verification for a recommended play and queues it for approval."""
    with transaction(s):
        c = orchestrator.launch_play(s, t, body.play, body.visual)
    return schemas.campaign_out(c)


@router.post("/marketing/measure")
def measure(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Analytics agent: re-measure recent campaigns now (also runs daily)."""
    with transaction(s):
        n = attribution.refresh(s, t)
    return {"measured": n}


@router.get("/feed")
def activity_feed(limit: int = 40, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """What the agents did recently, in plain words (newest first)."""
    return feed(s, t, min(limit, 200))


@router.post("/copilot")
def ask_copilot(body: schemas.CopilotMessage, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Manager copilot: plain-language questions and instructions to the agent team."""
    with transaction(s):
        return copilot.ask(s, t, body.message, body.history)


@router.get("/agents")
def list_agents(t: Tenant = Depends(tenant_of), user: User | None = Depends(signed_in), x_api_key: str | None = Header(None), s=Depends(db)):
    """Each agent with its on/off state, 30-day activity and editable settings. A rep only sees the agents the sales lead shared."""
    levels = None if x_api_key else access.resolve(user)["agents"]
    team = [a for a in roster(s, t) if levels is None or levels.get(a["key"]) != "hidden"]
    for a in team:
        a["fields"] = agent_config.fields_with_values(t, a["key"])
        a["locked_reason"] = agent_config.ALWAYS_ON.get(a["key"])
        a["can_edit"] = levels is None or levels.get(a["key"]) == "edit"
    return {"agents": team, "presets": [{"key": k, "label": v["label"], "on": v["on"]} for k, v in agent_config.PRESETS.items()]}


@router.put("/agents/{key}", dependencies=[Depends(agent_editor)])
def update_agent(key: str, body: schemas.AgentUpdate, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Switch an agent on/off and/or change its settings; the local models retrain right away."""
    with transaction(s):
        t.playbook = agent_config.update(t.playbook, key, body.values, body.enabled)
        train_tenant(s, t)
    return {"key": key, "status": agent_config.state(t, key), "fields": agent_config.fields_with_values(t, key)}


@router.post("/agents/preset", dependencies=[Depends(manager)])
def apply_preset(body: schemas.Preset, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """One click: run only what this company needs (e.g. replies only, campaigns only)."""
    with transaction(s):
        t.playbook = agent_config.apply_preset(t.playbook, body.preset)
    return {k: agent_config.state(t, k) for k in agent_config.FIELDS}


def voice_caller(x_api_key: str | None = Header(None), user: User | None = Depends(signed_in)) -> None:
    """Real phone calls cost money: the lead, the API key, or a rep with edit access to the Voice agent."""
    agent_editor("voice", x_api_key, user)


# ---- Voice agent: the app owns the settings and the screens; the phone-call engine runs as its own small service (voice/phone.py) ----
VOICE_URL = os.getenv("VOICE_URL", "http://127.0.0.1:8766")


def _voice(method: str, path: str, timeout: float = 30, **kw):
    try:
        r = httpx.request(method, VOICE_URL + path, headers={"X-Voice-Key": os.getenv("VOICE_KEY", "")}, timeout=timeout, **kw)
    except httpx.HTTPError:
        raise HTTPException(503, "Phone calls aren't available right now.")
    if r.status_code >= 400:
        detail = r.json().get("detail") if r.headers.get("content-type", "").startswith("application/json") else None
        raise HTTPException(503 if r.status_code == 401 else r.status_code, detail or "The voice service refused the request.")  # 401 would sign the person out; 502 means the number was refused
    return r.json()


def _call_script(t: Tenant, s) -> dict:
    v = {k: setting(t, f"voice.{k}") for k in ("agent_name", "company_short", "language", "tone", "main_idea", "goal", "questions")}
    v["max_call_min"] = voice_auto.call_limit(s, t)
    if not (v["main_idea"] or "").strip() or not (v["goal"] or "").strip():
        raise HTTPException(400, "Fill in the main idea and the goal of the call first, then save.")
    return {**v, "company": t.name, "tenant_id": t.id, "questions": [q.strip() for q in (v["questions"] or "").splitlines() if q.strip()]}


@router.get("/voice/status")
def voice_status(t: Tenant = Depends(tenant_of), s=Depends(db)):
    used, budget = voice_auto.minutes_used(s, t), voice_auto.budget(t)
    try:
        st = _voice("GET", "/status", timeout=3)   # only these: the phone company and setting names stay on the server
        return {"running": True, "minutes_used": used, "minutes_budget": budget, **{k: st.get(k) for k in ("busy", "phone_ready", "ai_ready")}}
    except HTTPException as e:
        return {"running": False, "reason": e.detail, "minutes_used": used, "minutes_budget": budget}


@router.post("/voice/chat")
def voice_chat(body: schemas.VoiceChat, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Rehearse the call: same script, same model, no phone. When it ends, the call is recorded like a real one (who = "Practice call")."""
    plan.check(s, t, "call_minutes")
    out = _voice("POST", "/chat", timeout=45, json={"config": {**_call_script(t, s), "customer_business": body.business}, "history": body.history, "end": body.end})
    sm = out.get("summary")
    if plan.is_trial(t):   # practice runs on the platform's free keys too, so it counts against the free minutes
        with transaction(s):
            activity.log_activity(s, t.id, None, "voice_turn")
    if sm and body.history:
        talk = [*body.history, *([{"role": "assistant", "content": out["reply"]}] if out.get("reply") else [])]
        with transaction(s):
            activity.log_activity(s, t.id, None, "call", sm.get("needs"), "voice", outcome=sm.get("outcome", "unclear"), needs=sm.get("needs"),
                                  feedback=sm.get("feedback"), answers=sm.get("answers") or {}, next_step=sm.get("next_step"),
                                  transcript=talk, phone="Practice call")
    return out


@router.post("/voice/say")
def voice_say(body: schemas.VoiceSay, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """The agent's spoken voice for the rehearsal chat (WAV audio)."""
    if (why := voice_auto.out_of_minutes(s, t)):
        raise HTTPException(400, why)
    try:
        r = httpx.post(VOICE_URL + "/tts", headers={"X-Voice-Key": os.getenv("VOICE_KEY", "")}, json={"text": body.text}, timeout=60)
    except httpx.HTTPError:
        raise HTTPException(503, "The voice service isn't running.")
    if r.status_code >= 400:
        raise HTTPException(502, "The voice service couldn't speak that.")
    return Response(r.content, media_type="audio/wav")


@router.post("/voice/hear")
async def voice_hear(request: Request, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Words from a recording made in the page (Whisper). The language is the one set for the call: English only unless changed."""
    audio = await request.body()

    def hear():   # off the event loop: the speech service can take seconds, and every other request would wait behind it
        if (why := voice_auto.out_of_minutes(s, t)):
            raise HTTPException(400, why)
        lang = setting(t, "voice.language")
        return _voice("POST", "/hear", timeout=30, params={"lang": lang if lang in ("te", "en") else "auto"}, content=audio)
    return await run_in_threadpool(hear)


@router.get("/voice/calls")
def voice_calls(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Recent phone calls: the CRM records the voice service wrote when each call ended."""
    rows = s.execute(select(Activity, Contact.name, Contact.phone).outerjoin(Contact, Contact.id == Activity.contact_id)
                     .where(Activity.tenant_id == t.id, Activity.type == "call").order_by(Activity.at.desc()).limit(20)).all()
    return [{"at": a.at.strftime("%d %b %H:%M"), "who": name or phone or (a.data or {}).get("phone"),
             "summary": {k: (a.data or {}).get(k) for k in ("outcome", "needs", "feedback", "answers", "next_step")},
             "transcript": (a.data or {}).get("transcript", [])} for a, name, phone in rows]


@router.post("/voice/result", include_in_schema=False)
def voice_result(body: schemas.VoiceResult, x_voice_key: str | None = Header(None), s=Depends(db)):
    """The voice service reports a finished call. The shared key is the only credential: it is made fresh by `make dev`."""
    key = os.getenv("VOICE_KEY")
    if not key or not secrets.compare_digest(x_voice_key or "", key):
        raise HTTPException(403, "not allowed")
    t = s.get(Tenant, body.tenant_id)
    if not t:
        raise HTTPException(404, "unknown company")
    phone = norm_phone(body.to, setting(t, "country_code"))
    contact = s.scalar(select(Contact).where(Contact.tenant_id == t.id, Contact.phone == phone)) if phone else None
    sm, first = body.summary or {}, [x["first_audio_s"] for x in body.timings if x.get("first_audio_s")]
    with transaction(s):
        activity.log_activity(s, t.id, contact.id if contact else None, "call", sm.get("needs"), "voice",
                              outcome=sm.get("outcome", "unclear"), needs=sm.get("needs"), feedback=sm.get("feedback"),
                              answers=sm.get("answers") or {}, next_step=sm.get("next_step"), transcript=body.transcript, phone=phone, duration_s=round(body.duration_s),
                              reply_s=round(sum(first) / len(first) + 0.7, 1) if first else None)   # 0.7 s: the wait to be sure the caller finished
    return {"ok": True}


@router.post("/voice/call", dependencies=[Depends(voice_caller)])
def voice_call(body: schemas.VoiceCall, t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Phone one customer now. A person must confirm they agreed to calls; people who opted out are never called.
    Free companies practise in the browser; a real line is set up by the team once they contact us (then their plan is unlimited)."""
    if plan.is_trial(t):
        raise plan.PlanLimit("phone_calls")
    if not body.agreed:
        raise HTTPException(400, "Confirm that this person agreed to receive calls.")
    if not agent_config.enabled(t, "voice"):
        raise HTTPException(400, "Switch the Voice agent on first.")
    phone = norm_phone(body.to, setting(t, "country_code"))
    if not phone or len(phone) < 11:
        raise HTTPException(400, "Enter a full phone number, e.g. 98765 43210.")
    contact = s.scalar(select(Contact).where(Contact.tenant_id == t.id, Contact.phone == phone))
    if contact and contact.opted_out:
        raise HTTPException(403, "This customer opted out. They are not called.")
    if not voice_auto.lawful_hour(t, now()):
        raise HTTPException(400, "Calls can only go out between 09:00 and 21:00.")
    if (why := voice_auto.out_of_minutes(s, t)):
        raise HTTPException(400, why)
    biz = voice_auto.business(contact) if contact else ""
    return _voice("POST", "/dial", timeout=60, json={"to": "+" + phone, "config": {**_call_script(t, s), "customer_business": biz}})


@router.get("/team")
def team(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """The agent roster from the plan with each agent's activity."""
    return roster(s, t)


@router.post("/tick")
def tick(daily: bool = False, t: Tenant = Depends(tenant_of), s=Depends(db)):
    with transaction(s):
        return scheduler.tick(s, t, daily)


@router.post("/train", dependencies=[Depends(manager)])
def train(t: Tenant = Depends(tenant_of), s=Depends(db)):
    """Relearn this company's data now: catalog index, FAQ, intents, lead-scoring model."""
    return train_tenant(s, t)


@router.get("/insights")
def insights(t: Tenant = Depends(tenant_of), s=Depends(db)):
    with transaction(s):
        return analyse(s, t)
