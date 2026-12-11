"""Request bodies and response shapes."""
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

from ..ai.llm import UNAVAILABLE_NOTE
from ..core.models import Activity, Campaign, Contact, Quote, Task, User


class NewTenant(BaseModel):
    name: str
    playbook: dict = {}
    wa_phone_id: str | None = None
    wa_token: str | None = None
    owner_email: str | None = None     # first admin who signs in to the UI
    owner_name: str = ""
    owner_password: str | None = None


class NewClient(BaseModel):
    name: str = Field(max_length=200)
    phone: str | None = Field(None, max_length=32)
    city: str | None = Field(None, max_length=100)
    commission_pct: float = Field(0, ge=0, le=100)


class Payment(BaseModel):
    amount: float


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class NewItem(BaseModel):
    sku: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
    price: float = Field(ge=0)
    stock: float | None = Field(None, ge=0)
    description: str | None = None
    hsn: Annotated[str, StringConstraints(strip_whitespace=True)] | None = None


class DeleteItems(BaseModel):
    skus: list[Text] = Field(min_length=1)


class StockChange(BaseModel):
    stock: float | None = Field(None, ge=0)  # None = stop tracking stock for this item
    reason: Annotated[str, StringConstraints(strip_whitespace=True)] = ""


Short = Annotated[str, StringConstraints(max_length=200)]   # the database columns hold 200; longer input is refused, not a server error


class Login(BaseModel):
    email: Short
    password: Short


class SignUp(BaseModel):
    name: Short = ""
    company: Short = ""
    email: Short
    password: Short
    source: str = ""  # the ?from=... tags of the link that brought them, if any


class EmailOnly(BaseModel):
    email: str


class VerifyCode(BaseModel):
    email: Short
    code: Short
    new_password: Short = ""   # password reset only


class PasswordChange(BaseModel):
    current: str
    new: str


class NewUser(BaseModel):
    name: str = ""
    email: str
    password: str
    role: str = "member"
    access: dict | None = None         # screens and agent levels for a sales rep; empty = standard access


class UserEdit(BaseModel):
    role: str | None = None
    password: str | None = None        # admin reset
    access: dict | None = None         # sales lead sets what this rep may open and change
    reset_access: bool = False         # back to the standard sales-rep access


class PlanRequest(BaseModel):
    plan: str
    cycle: str = "month"
    agents: list[str] = []             # custom plan only
    usage: dict[str, int] = {}         # custom plan: chosen step per usage row
    voice: bool = False                # Voice agent add-on for Starter / Growth
    addons: dict[str, dict] = {}       # {addon: {pack: index, qty: n}}


class BuildingSave(BaseModel):
    plots: list[str] = Field(max_length=500)  # the same building on each of these plots
    config: dict                              # checked by buildings.clean


class PlotLayout(BaseModel):
    plots: list[str] = Field(max_length=1000)
    breadth_ft: float | None = None  # the road side; None = keep
    length_ft: float | None = None
    row: int | None = None


class GeminiKey(BaseModel):
    key: str = Field("", max_length=200)  # blank = remove


class WhatsAppSetup(BaseModel):
    phone_id: str = ""
    token: str = ""          # blank = keep the saved token


class ChannelTest(BaseModel):
    to: str                  # a phone number (WhatsApp) or an email address


class Inbound(BaseModel):
    text: str
    phone: str | None = None
    email: str | None = None
    name: str | None = None
    channel: str | None = "api"


class Decision(BaseModel):
    approve: bool
    text: str | None = None  # optional edited message that replaces the draft
    send_now: bool = False   # campaigns: ignore the planned send time
    send_at: str | None = None  # campaigns: send at this company-local time instead, "YYYY-MM-DDTHH:MM"
    destinations: list[str] | None = None  # campaigns: only these, see distribution.DESTINATIONS


class HumanReply(BaseModel):
    text: str
    resume_bot: bool = False


class CloseQuote(BaseModel):
    status: str
    reason: str = ""


class NewCampaign(BaseModel):
    name: str
    goal: str = ""
    segment: dict = {}
    channel: str = "messaging"   # messaging | social
    writer: str = "ai"           # ai = Creative writes it | own = message below, sent as written
    message: str | None = None
    visual: str = "none"         # none | ai_poster | upload (upload the file next, to /campaigns/{id}/image)


class LaunchPlay(BaseModel):
    play: str
    visual: str = "none"


class PosterWords(BaseModel):
    headline: str | None = None
    subline: str | None = None
    cta: str | None = None


class Audience(BaseModel):
    segment: dict = {}


class AgentUpdate(BaseModel):
    enabled: bool | None = None
    values: dict = {}


class VoiceChat(BaseModel):
    history: list[dict] = []   # [{role: user|assistant, content}], empty = the call just connected
    end: bool = False
    business: str = ""         # what business the customer runs, for the opening line


class VoiceSay(BaseModel):
    text: str


class VoiceResult(BaseModel):
    duration_s: float = 0   # how long the call lasted, for the minutes budget
    tenant_id: int
    to: str = ""
    summary: dict = {}
    transcript: list[dict] = []
    timings: list[dict] = []


class VoiceCall(BaseModel):
    to: str
    agreed: bool = False      # the person confirmed this customer agreed to be called


class Preset(BaseModel):
    preset: str


class CopilotMessage(BaseModel):
    message: str
    history: list[dict] = []


def fields(obj, *names: str) -> dict:
    return {n: getattr(obj, n) for n in names}


def user_out(u: User) -> dict:
    from ..services import access
    return {**fields(u, "id", "name", "email", "role", "last_login_at"), "access": access.resolve(u), "custom_access": bool(u.access) and u.role != "admin"}


class OutreachMail(BaseModel):
    """One cold email the outreach script sent (direction out), or a reply it found in the inbox (direction in)."""
    email: str
    name: str = ""
    subject: str = ""
    text: str = ""
    direction: str = "out"
    touch: int = 0       # 0 first mail, 1 day-3, 2 day-7
    kind: str = ""       # business kind the template was picked for
    city: str = ""


def contact_out(c: Contact) -> dict:
    return fields(c, "id", "name", "phone", "email", "stage", "score", "segment", "source", "attrs",
                  "opted_out", "bot_paused", "last_inbound_at", "created_at")


def activity_out(a: Activity) -> dict:
    return fields(a, "id", "type", "channel", "body", "data", "at")


def quote_out(q: Quote) -> dict:
    return fields(q, "id", "contact_id", "lines", "subtotal", "discount_pct", "tax", "total", "status", "note",
                  "valid_until", "created_at", "closed_at", "paid_at") | {"paid_amount": q.paid_amount or 0}


def campaign_out(c: Campaign) -> dict:
    return fields(c, "id", "name", "goal", "segment", "draft", "status", "stats", "created_at", "play", "channel",
                  "plan", "variants", "image_brief", "checks", "results", "send_at", "sent_at") | {
        "image_url": f"/media/{c.image}" if c.image else None}


def task_out(t: Task) -> dict:
    out = fields(t, "id", "kind", "status", "contact_id", "due_at", "data")
    if str(out["data"].get("reason", "")).startswith("AI unavailable:"):  # older tasks stored the provider's raw error
        out["data"] = {**out["data"], "reason": UNAVAILABLE_NOTE}
    return out
