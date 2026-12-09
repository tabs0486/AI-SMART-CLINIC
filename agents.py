"""The eight specialised agents.

Design rule: the LLM only (1) picks which agent should answer and (2) rephrases
doctor-approved text. It never reads patient records and cannot change data.
All actions run through database.py with the signed-in user's permissions, and
bookings/cancellations need an explicit button click.

Each agent returns: {"text": str, "options": [{"label","value"}], "flow": dict}
"""
from __future__ import annotations

import hashlib
import logging
import re
from contextvars import ContextVar
from datetime import date, datetime

import faiss
import numpy as np

import database as db
import prompts as P

log = logging.getLogger("clinic.agents")


def reply(text, options=None, flow=None) -> dict:
    return {"text": text, "options": options or [], "flow": flow or {}}


def t(lang, key, **kw) -> str:
    return P.T[lang][key].format(**kw)


def money(amount) -> str:
    return f"{db.setting('CURRENCY', 'PKR')} {amount:,.0f}"


def fmt(dt: datetime) -> str:
    return dt.strftime("%a %d %b, %H:%M")


# ------------------------------------------------------------------ safety
def _matches(patterns, text) -> bool:
    low = text.lower().replace("’", "'")
    return any(re.search(p, low) for p in patterns)


def safety_check(text: str) -> str | None:
    """Return 'crisis', 'emergency', 'clinical' or None. Never calls a model."""
    if _matches(P.CRISIS_PATTERNS, text):
        return "crisis"
    if _matches(P.EMERGENCY_PATTERNS, text):
        return "emergency"
    if _matches(P.CLINICAL_PATTERNS, text):
        return "clinical"
    return None


def redact(text: str) -> str:
    """Best-effort removal of identifiers before text leaves for an LLM provider."""
    text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "[email]", text)
    text = re.sub(r"\b\d{5}-\d{7}-\d\b", "[id-number]", text)
    text = re.sub(r"\+?\d[\d\s-]{7,}\d", "[number]", text)
    return re.sub(r"(?i)\b(my name is|i am|mera naam)\s+[A-Z][a-z]+(\s[A-Z][a-z]+)?", r"\1 [name]", text)


# ------------------------------------------------------------------ LLM (optional)
# Set per request by workflow.handle(): False when a patient has not consented.
LLM_ALLOWED: ContextVar[bool] = ContextVar("llm_allowed", default=True)


def llm_available() -> bool:
    return LLM_ALLOWED.get() and bool(db.setting("LLM_API_KEY") or db.setting("GROQ_API_KEY"))


def llm(system: str, user: str, max_tokens=900) -> str | None:
    """OpenAI-compatible chat call. Returns None on any problem so callers can fall back."""
    if not llm_available():
        return None
    try:
        from openai import OpenAI
        client = OpenAI(api_key=db.setting("LLM_API_KEY") or db.setting("GROQ_API_KEY"),
                        base_url=db.setting("LLM_BASE_URL", "https://api.groq.com/openai/v1"),
                        timeout=20, max_retries=1)
        result = client.chat.completions.create(
            model=db.setting("LLM_MODEL", "openai/gpt-oss-120b"), temperature=0,
            max_tokens=max_tokens,  # generous: reasoning models spend tokens before answering
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}])
        return (result.choices[0].message.content or "").strip() or None
    except Exception as exc:  # never log message content
        log.warning("LLM unavailable: %s", type(exc).__name__)
        return None


# ------------------------------------------------------------------ FAISS over approved documents
class KnowledgeBase:
    """Local, offline text matching: hashed words and character 3-grams in FAISS.

    This is lexical (shared words), not semantic. English questions match English
    documents and Urdu matches Urdu, so keep both versions of each document.
    """
    DIM = 2048
    STOP = set("a an the is are am i my me do does you your to of in on at for and or what how when "
               "where can with have has it this that please tell about clinic doctor".split()) | set(
        "ہے ہیں کا کی کے کو سے میں پر اور کیا کب کہاں مجھے میرا میری آپ ہوں کریں بارے بتائیں کلینک ڈاکٹر".split())

    def __init__(self):
        self._signature = None
        self._index = None
        self._docs: list[dict] = []

    def _vector(self, text: str) -> np.ndarray:
        v = np.zeros(self.DIM, dtype="float32")
        for word in re.findall(r"[^\W_]+", text.lower()):
            if word in self.STOP:
                continue
            grams = [word] * 3 + [f" {word} "[i:i + 3] for i in range(len(word))]
            for g in grams:
                v[int.from_bytes(hashlib.md5(g.encode()).digest()[:4], "big") % self.DIM] += 1
        norm = np.linalg.norm(v)
        return v / norm if norm else v

    def _refresh(self):
        docs = db.list_documents(approved_only=True)
        signature = tuple((d["id"], d["approved_at"]) for d in docs)
        if signature == self._signature:
            return
        self._signature, self._docs = signature, docs
        self._index = faiss.IndexFlatIP(self.DIM)
        if docs:
            self._index.add(np.stack([self._vector(f"{d['title']} {d['title']} {d['content']}")
                                      for d in docs]))

    def search(self, query: str, lang: str, category=None, threshold=0.14) -> dict | None:
        self._refresh()
        if not self._docs:
            return None
        scores, ids = self._index.search(self._vector(query)[None, :], len(self._docs))
        for score, i in zip(scores[0], ids[0]):
            d = self._docs[i]
            if score >= threshold and d["language"] == lang and category in (None, d["category"]):
                return d
        return None


kb = KnowledgeBase()


def grounded_answer(question: str, doc: dict, lang: str) -> str:
    """Rephrase approved text with the LLM; fall back to the text itself if anything looks wrong."""
    verbatim = f"**{doc['title']}**\n\n{doc['content']}"
    out = llm(P.GROUNDED_PROMPT.format(language=P.LANGUAGE_NAMES[lang]),
              f"APPROVED TEXT:\n{doc['content']}\n\nQUESTION:\n{redact(question)}")
    new_medicine = set(re.findall(P.MEDICINES, (out or "").lower())) - set(
        re.findall(P.MEDICINES, doc["content"].lower()))
    if not out or "NO_ANSWER" in out or new_medicine or _matches(P.UNSAFE_OUTPUT_PATTERNS, out):
        return verbatim
    # any number the model adds that is not in the approved text is rejected
    if set(re.findall(r"\d+", out)) - set(re.findall(r"\d+", doc["content"])):
        return verbatim
    return f"{out}\n\n_Source: {doc['title']}_"


# ------------------------------------------------------------------ agents
class Agent:
    name = "Agent"

    def run(self, message: str, user: dict | None, lang: str, flow: dict) -> dict:
        raise NotImplementedError


class ReceptionistAgent(Agent):
    name = "AI Receptionist"

    def run(self, message, user, lang, flow):
        low = message.lower()
        if re.search(r"doctor|specialist|fee|charges|ڈاکٹر|فیس", low) and not re.search(
                r"hour|open|address|اوقات|پتہ", low):
            lines = [f"- **{d['full_name']}**: {d['specialty']}, {money(d['fee'])}"
                     for d in db.list_doctors()]
            return reply(t(lang, "doctors") + "\n" + "\n".join(lines))
        doc = kb.search(message, lang, "clinic")
        if doc:
            return reply(grounded_answer(message, doc, lang))
        return reply(t(lang, "greeting"))


class SchedulingAgent(Agent):
    """Step-by-step booking, rescheduling and cancelling."""
    name = "Appointment Scheduling"

    def run(self, message, user, lang, flow):
        if not user or user["role"] != "patient":
            return reply(t(lang, "login" if not user else "staff_only"))
        low = message.lower()
        upcoming = [a for a in db.list_appointments(user["id"], start=db.now().date())
                    if a["status"] == "booked" and a["start_at"] > db.now()]
        wants_new = re.search(r"\bbook|make an appointment|بک کر", low) and not re.search(
            r"cancel|resched|منسوخ|تبدیل", low)
        if wants_new:
            return self._doctor_choice(lang)
        if re.search(r"cancel|منسوخ", low):
            return self._choose_appt(upcoming, lang, "cancel")
        if re.search(r"resched|move|change|postpone|تبدیل|منتقل", low):
            return self._choose_appt(upcoming, lang, "move")
        if re.search(r"my appointment|upcoming|when is|show|میری اپائنٹمنٹ(?!.*بک)", low):
            if not upcoming:
                return reply(t(lang, "no_appts"))
            return reply(t(lang, "your_appts") + "\n" + "\n".join(
                f"- {a['doctor']}: {fmt(a['start_at'])}" for a in upcoming))
        return self._doctor_choice(lang)

    @staticmethod
    def _doctor_choice(lang):
        return reply(t(lang, "pick_doctor"),
                     [{"label": f"{d['full_name']} · {d['specialty']}", "value": f"doc:{d['id']}"}
                      for d in db.list_doctors()], {"action": "book"})

    def _choose_appt(self, upcoming, lang, action):
        if not upcoming:
            return reply(t(lang, "no_appts"))
        return reply(t(lang, "pick_appt_cancel" if action == "cancel" else "pick_appt_move"),
                     [{"label": f"{a['doctor']} · {fmt(a['start_at'])}", "value": f"appt:{a['id']}"}
                      for a in upcoming] + [{"label": t(lang, "no"), "value": "abort"}],
                     {"action": action})

    def choose(self, value: str, user: dict, lang: str, flow: dict) -> dict:
        """Handle a button click. Nothing changes until 'confirm'."""
        if not user or user["role"] != "patient":
            return reply(t(lang, "login"))
        kind, _, arg = value.partition(":")
        try:
            if kind == "abort" or not flow:
                return reply(t(lang, "aborted"))
            if kind == "doc":
                return self._days(int(arg), lang, flow)
            if kind == "day":
                day = date.fromisoformat(arg)
                slots = db.free_slots(flow["doctor_id"], day)
                if not slots:
                    return reply(t(lang, "no_slots"))
                return reply(t(lang, "pick_slot", day=day.strftime("%a %d %b")),
                             [{"label": s.strftime("%H:%M"), "value": f"slot:{s.isoformat()}"}
                              for s in slots] + [{"label": t(lang, "no"), "value": "abort"}], flow)
            if kind == "slot":
                flow = {**flow, "start": arg}
                return self._confirm(t(lang, "confirm_book", doctor=self._doctor(flow["doctor_id"]),
                                       when=fmt(datetime.fromisoformat(arg))), lang, flow)
            if kind == "appt":
                appt = next((a for a in db.list_appointments(user["id"]) if a["id"] == int(arg)), None)
                if not appt:
                    return reply(t(lang, "no_appts"))
                flow = {**flow, "appointment_id": appt["id"]}
                if flow["action"] == "move":
                    return self._days(appt["doctor_id"], lang, flow)
                return self._confirm(t(lang, "confirm_cancel", doctor=appt["doctor"],
                                       when=fmt(appt["start_at"])), lang, flow)
            if kind == "confirm":
                if flow["action"] == "cancel":
                    db.cancel_appointment(user["id"], flow["appointment_id"])
                    return reply(t(lang, "cancelled"))
                start = datetime.fromisoformat(flow["start"])
                if flow["action"] == "move":
                    db.reschedule_appointment(user["id"], flow["appointment_id"], start)
                    return reply(t(lang, "moved", when=fmt(start)))
                aid = db.book_appointment(user["id"], user["id"], flow["doctor_id"], start)
                return reply(t(lang, "booked", doctor=self._doctor(flow["doctor_id"]),
                               when=fmt(start), id=aid))
        except db.ClinicError as exc:
            return reply(t(lang, "error", error=exc))
        except (KeyError, ValueError):
            return reply(t(lang, "aborted"))
        return reply(t(lang, "aborted"))

    @staticmethod
    def _doctor(doctor_id) -> str:
        return next((d["full_name"] for d in db.list_doctors() if d["id"] == doctor_id), "?")

    def _days(self, doctor_id, lang, flow):
        days = db.next_available_days(doctor_id)
        if not days:
            return reply(t(lang, "no_slots"))
        return reply(t(lang, "pick_day", doctor=self._doctor(doctor_id)),
                     [{"label": d.strftime("%a %d %b"), "value": f"day:{d.isoformat()}"} for d in days]
                     + [{"label": t(lang, "no"), "value": "abort"}], {**flow, "doctor_id": doctor_id})

    @staticmethod
    def _confirm(text, lang, flow):
        return reply(text, [{"label": t(lang, "yes"), "value": "confirm"},
                            {"label": t(lang, "no"), "value": "abort"}], flow)


class PatientSupportAgent(Agent):
    """Procedures and account help. Personal details are collected only in the
    registration form (encrypted), never through free-text chat."""
    name = "Patient Support"

    def run(self, message, user, lang, flow):
        doc = kb.search(message, lang, "clinic")
        return reply(grounded_answer(message, doc, lang) if doc else t(lang, "support"))


class MedicalRecordsAgent(Agent):
    name = "Medical Records"

    def run(self, message, user, lang, flow):
        if not user:
            return reply(t(lang, "login"))
        if user["role"] != "patient":
            return reply(t(lang, "staff_only"))
        kinds = [r["kind"] for r in db.list_records(user["id"], user["id"])]
        return reply(t(lang, "records", rx=kinds.count("prescription"),
                       lab=kinds.count("lab_report"), visit=kinds.count("visit_note")))


class HealthInformationAgent(Agent):
    name = "Health Information"

    def run(self, message, user, lang, flow):
        doc = kb.search(message, lang, "health")
        if not doc:
            return reply(t(lang, "no_info"),
                         [{"label": "👤 " + ("عملے سے بات" if lang == "ur" else "Talk to staff"),
                           "value": "handoff"}])
        return reply(grounded_answer(message, doc, lang))


class BillingAgent(Agent):
    name = "Billing"

    def run(self, message, user, lang, flow):
        if not user:
            return reply(t(lang, "login"))
        if user["role"] != "patient":
            return reply(t(lang, "staff_only"))
        s = self.summary(user["id"])
        return reply(t(lang, "billing", count=s["count"], total=money(s["total"]),
                       paid=money(s["paid"]), due=money(s["due"])))

    def summary(self, actor_id, patient_id=None) -> dict:
        inv = [i for i in db.list_invoices(actor_id, patient_id) if i["status"] != "void"]
        return {"count": len(inv), "total": sum(i["amount"] for i in inv),
                "paid": sum(i["paid"] for i in inv), "due": sum(i["balance"] for i in inv)}

    def invoice_text(self, inv: dict) -> str:
        return "\n".join([
            db.setting("CLINIC_NAME", "Smart Clinic"), "=" * 36,
            f"Invoice #{inv['id']}   {inv['created_at']:%d %b %Y}", f"Patient: {inv['patient']}",
            f"Service: {inv['description']}", f"Amount : {money(inv['amount'])}",
            f"Paid   : {money(inv['paid'])}", f"Balance: {money(inv['balance'])}",
            f"Status : {inv['status'].upper()}"])


class FollowUpAgent(Agent):
    name = "Follow-up"

    def run(self, message, user, lang, flow):
        if not user:
            return reply(t(lang, "login"))
        if user["role"] != "patient":
            return reply(t(lang, "staff_only"))
        n = sum(a["status"] == "booked" and a["start_at"] > db.now()
                for a in db.list_appointments(user["id"]))
        return reply(t(lang, "followup", n=n))

    def cycle(self) -> dict:
        """Run by jobs.py or the staff button: queue what is due, then send."""
        return {"queued": db.queue_due_notifications(), **db.dispatch_notifications()}


class AnalyticsAgent(Agent):
    name = "Clinic Analytics"

    def run(self, message, user, lang, flow):
        if not user or user["role"] != "admin":
            return reply(t(lang, "staff_only"))
        return reply(self.report(user["id"]))

    def report(self, actor_id, days=30) -> str:
        """Computed from aggregates, so the figures are never model-generated."""
        a = db.analytics(actor_id, days)
        busiest = ""
        done = [x["doctor"] for x in a["appointments"] if x["status"] == "completed"]
        if done:
            top = max(set(done), key=done.count)
            busiest = f"\n- Most visits: {top} ({done.count(top)})"
        return (f"**Clinic performance, last {days} days**\n"
                f"- Completed visits: {a['visits']} ({a['unique_patients']} distinct patients)\n"
                f"- No-show rate: {a['no_show_rate']:.0%}\n"
                f"- Payments collected: {money(a['revenue'])}\n"
                f"- Outstanding (all time): {money(a['outstanding'])}\n"
                f"- Upcoming bookings: {a['upcoming']}{busiest}")


AGENTS: dict[str, Agent] = {
    "reception": ReceptionistAgent(), "scheduling": SchedulingAgent(),
    "support": PatientSupportAgent(), "records": MedicalRecordsAgent(),
    "health": HealthInformationAgent(), "billing": BillingAgent(),
    "followup": FollowUpAgent(), "analytics": AnalyticsAgent(),
}

# ------------------------------------------------------------------ intent routing
KEYWORDS = [  # order matters
    ("handoff", r"human|real person|staff|complain|talk to (someone|a person)|insaan|عملے|انسان|شکایت"),
    ("followup", r"remind|follow[- ]?up|notification|یاد دہانی|فالو"),
    ("scheduling", r"appointment|book|resched|\bcancel\b|منسوخ|slot|appoint|اپائنٹمنٹ|بک|وقت لینا"),
    ("billing", r"bill|invoice|payment status|balance|owe|paid|بل\b|بقایا|رسید"),
    ("records", r"my (prescription|report|record|result|history|lab)|medical record|میری (رپورٹ|نسخہ)|میرا ریکارڈ|میرے (نسخے|ٹیسٹ)"),
    ("analytics", r"analytics|statistics|revenue|performance"),
    ("support", r"regist|procedure|first visit|bring|privacy|password|account|polic|رجسٹر|رجسٹریشن|طریقہ|پالیسی|ادائیگی"),
    ("reception", r"\b(hi|hello|salam|assalam)\b|hour|open|close|address|locat|phone|doctor|fee|charges|pay|السلام|سلام|اوقات|پتہ|کھل|ڈاکٹر|فیس"),
    ("health", r"fever|cough|pain|headache|dengue|blood pressure|sugar|diabet|flu|cold|health|symptom|rash|bukhar|بخار|کھانسی|درد|ڈینگی|بلڈ پریشر|شوگر|صحت"),
]


def route_intent(message: str) -> str:
    low = message.lower()
    for intent, pattern in KEYWORDS:
        if re.search(pattern, low):
            return intent
    label = llm(P.ROUTER_PROMPT, redact(message), max_tokens=400)
    label = (label or "").strip().lower()
    return label if label in AGENTS or label == "handoff" else "health"
