"""Data layer: schema, encryption, authentication, role-based access and audit log.

Every function that touches patient data takes `actor_id` (the signed-in user)
and checks permission HERE, not in the UI. The role is re-read from the database
on each call, so a stale or tampered session cannot grant extra access.

Dates are stored as clinic-local time (see CLINIC_TZ) without a timezone.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import urllib.request
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import bcrypt
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from sqlalchemy import (Boolean, Column, Date, DateTime, ForeignKey, Index, Integer,
                        LargeBinary, MetaData, String, Table, Text, UniqueConstraint,
                        and_, create_engine, func, insert, or_, select, text, update)
from sqlalchemy.exc import IntegrityError

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

STAFF = ("admin", "doctor", "receptionist")
CONSENT_TYPES = ("data_processing", "ai_chat", "email", "sms", "whatsapp")
RECORD_KINDS = ("visit_note", "prescription", "lab_report")
MAX_UPLOAD_BYTES = 5 * 1024 * 1024


class ClinicError(Exception):
    """A problem that is safe to show to the user."""


class AccessDenied(ClinicError):
    pass


def setting(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def demo_mode() -> bool:
    return setting("DEMO_MODE", "false").lower() == "true"


def now() -> datetime:
    tz = ZoneInfo(setting("CLINIC_TZ", "Asia/Karachi"))
    return datetime.now(tz).replace(tzinfo=None, microsecond=0)


# ------------------------------------------------------------------ schema
meta = MetaData()


def _pk():
    return Column("id", Integer, primary_key=True)


def _fk(name, target, **kw):
    kw.setdefault("nullable", False)
    return Column(name, Integer, ForeignKey(target), index=True, **kw)


users = Table(
    "users", meta, _pk(),
    Column("email_hash", String(64), unique=True, nullable=False),
    Column("email_enc", Text, nullable=False),
    Column("password_hash", String(100), nullable=False),
    Column("role", String(20), nullable=False),
    Column("full_name", String(120), nullable=False),
    Column("phone_enc", Text),
    Column("active", Boolean, nullable=False, default=True),
    Column("failed_logins", Integer, nullable=False, default=0),
    Column("locked_until", DateTime),
    Column("is_demo", Boolean, nullable=False, default=False),
    Column("created_at", DateTime, nullable=False),
)
patients = Table(
    "patients", meta,
    Column("user_id", Integer, ForeignKey("users.id"), primary_key=True),
    Column("dob_enc", Text), Column("gender", String(20)),
    Column("address_enc", Text), Column("emergency_contact_enc", Text),
    Column("language", String(5), nullable=False, default="en"),
)
doctors = Table(
    "doctors", meta,
    Column("user_id", Integer, ForeignKey("users.id"), primary_key=True),
    Column("specialty", String(80), nullable=False),
    Column("bio", Text, default=""),
    Column("fee", Integer, nullable=False, default=0),
    Column("slot_minutes", Integer, nullable=False, default=20),
)
availability = Table(
    "availability", meta, _pk(), _fk("doctor_id", "users.id"),
    Column("weekday", Integer, nullable=False),  # 0 = Monday
    Column("start_min", Integer, nullable=False),
    Column("end_min", Integer, nullable=False),
    UniqueConstraint("doctor_id", "weekday", "start_min"),
)
time_off = Table(
    "time_off", meta, _pk(), _fk("doctor_id", "users.id"),
    Column("day", Date, nullable=False), Column("reason", String(200)),
    UniqueConstraint("doctor_id", "day"),
)
appointments = Table(
    "appointments", meta, _pk(),
    _fk("patient_id", "users.id"), _fk("doctor_id", "users.id"),
    Column("start_at", DateTime, nullable=False),
    Column("status", String(20), nullable=False, default="booked"),
    Column("reason_enc", Text),
    Column("created_by", Integer, nullable=False),
    Column("created_at", DateTime, nullable=False),
)
# The database itself prevents double booking, even if two people click at once.
for _name, _col in (("ux_doctor_slot", appointments.c.doctor_id),
                    ("ux_patient_slot", appointments.c.patient_id)):
    Index(_name, _col, appointments.c.start_at, unique=True,
          sqlite_where=text("status = 'booked'"),
          postgresql_where=text("status = 'booked'"))

records = Table(
    "records", meta, _pk(),
    _fk("patient_id", "users.id"), _fk("author_id", "users.id"),
    Column("kind", String(20), nullable=False),
    Column("title_enc", Text, nullable=False),
    Column("body_enc", Text, nullable=False),
    Column("file_name_enc", Text), Column("file_enc", LargeBinary),
    Column("released", Boolean, nullable=False, default=False),
    Column("created_at", DateTime, nullable=False),
)
invoices = Table(
    "invoices", meta, _pk(), _fk("patient_id", "users.id"),
    _fk("appointment_id", "appointments.id", nullable=True),
    Column("description", String(200), nullable=False),
    Column("amount", Integer, nullable=False),
    Column("status", String(20), nullable=False, default="unpaid"),
    Column("created_at", DateTime, nullable=False),
)
payments = Table(
    "payments", meta, _pk(), _fk("invoice_id", "invoices.id"),
    Column("amount", Integer, nullable=False),
    Column("method", String(30), nullable=False),
    Column("recorded_by", Integer, nullable=False),
    Column("created_at", DateTime, nullable=False),
)
consents = Table(  # append-only history; the latest row wins
    "consents", meta, _pk(), _fk("user_id", "users.id"),
    Column("kind", String(30), nullable=False),
    Column("granted", Boolean, nullable=False),
    Column("created_at", DateTime, nullable=False),
)
notifications = Table(
    "notifications", meta, _pk(), _fk("user_id", "users.id"),
    Column("channel", String(20), nullable=False),
    Column("kind", String(30), nullable=False),
    Column("body_enc", Text, nullable=False),
    Column("send_after", DateTime, nullable=False),
    Column("status", String(20), nullable=False, default="pending"),
    Column("attempts", Integer, nullable=False, default=0),
    Column("dedupe_key", String(120), unique=True, nullable=False),
    Column("created_at", DateTime, nullable=False),
)
followups = Table(
    "followups", meta, _pk(), _fk("patient_id", "users.id"), _fk("doctor_id", "users.id"),
    Column("message_enc", Text, nullable=False),
    Column("send_on", Date, nullable=False),
    Column("status", String(20), nullable=False, default="draft"),  # draft/approved/queued/cancelled
    Column("created_at", DateTime, nullable=False),
)
handoffs = Table(
    "handoffs", meta, _pk(),
    _fk("user_id", "users.id", nullable=True),
    Column("urgency", String(10), nullable=False),
    Column("message_enc", Text, nullable=False),
    Column("contact_enc", Text),
    Column("status", String(20), nullable=False, default="open"),
    Column("reply_enc", Text),
    Column("handled_by", Integer),
    Column("created_at", DateTime, nullable=False),
)
documents = Table(
    "documents", meta, _pk(),
    Column("title", String(160), nullable=False),
    Column("language", String(5), nullable=False),
    Column("category", String(20), nullable=False),  # clinic / health
    Column("content", Text, nullable=False),
    Column("approved_by", Integer, ForeignKey("users.id")),
    Column("approved_at", DateTime),
    Column("is_demo", Boolean, nullable=False, default=False),
)
audit_log = Table(
    "audit_log", meta, _pk(),
    Column("actor_id", Integer), Column("action", String(60), nullable=False),
    Column("target", String(80), default=""),
    Column("created_at", DateTime, nullable=False),
    Column("prev_hash", String(64), nullable=False),
    Column("row_hash", String(64), nullable=False, unique=True),
)

# ------------------------------------------------------------------ engine & crypto
_engine = None
_fernet = None
_key = None


def _load_key() -> bytes:
    key = setting("ENCRYPTION_KEY")
    if key:
        return key.encode()
    url = setting("DATABASE_URL")
    if not demo_mode() or (url and not url.startswith("sqlite")):
        raise RuntimeError("ENCRYPTION_KEY is required. See README, step 3.")
    path = BASE_DIR / ".demo_key"  # throw-away key for local demo data only
    if not path.exists():
        path.write_bytes(Fernet.generate_key())
        path.chmod(0o600)
    return path.read_bytes().strip()


def init_db(url: str | None = None):
    """Connect and create any missing tables. Safe to call repeatedly."""
    global _engine, _fernet, _key
    url = url or setting("DATABASE_URL")
    if not url:
        if not demo_mode():
            raise RuntimeError("Set DATABASE_URL (or DEMO_MODE=true for a local demo).")
        url = f"sqlite:///{BASE_DIR / 'clinic_demo.db'}"
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            url = "postgresql+psycopg://" + url[len(prefix):]
    _key = _load_key()
    _fernet = Fernet(_key)
    args = {"check_same_thread": False, "timeout": 15} if url.startswith("sqlite") else {}
    _engine = create_engine(url, pool_pre_ping=True, connect_args=args)
    meta.create_all(_engine)
    return _engine


def engine():
    return _engine or init_db()


def enc(value: str | None) -> str | None:
    engine()
    return None if value is None else _fernet.encrypt(value.encode()).decode()


def dec(value: str | None) -> str:
    engine()
    return "" if not value else _fernet.decrypt(value.encode()).decode()


def _email_hash(email: str) -> str:
    engine()
    return hmac.new(base64.urlsafe_b64decode(_key), email.strip().lower().encode(),
                    hashlib.sha256).hexdigest()


def _rows(conn, stmt) -> list[dict]:
    return [dict(r._mapping) for r in conn.execute(stmt)]


def _one(conn, stmt) -> dict | None:
    row = conn.execute(stmt).first()
    return dict(row._mapping) if row else None


# ------------------------------------------------------------------ audit
def _audit(conn, actor_id, action: str, target: str = ""):
    """Append a hash-chained audit row. Never put patient details in `target`."""
    if conn.dialect.name == "postgresql":  # serialise writers so the chain cannot fork
        conn.execute(text("SELECT pg_advisory_xact_lock(724001)"))
    last = conn.execute(select(audit_log.c.row_hash).order_by(audit_log.c.id.desc()).limit(1)).scalar()
    prev, ts = last or "0" * 64, now()
    payload = json.dumps([prev, actor_id, action, target, ts.isoformat()])
    row_hash = hmac.new(_key, payload.encode(), hashlib.sha256).hexdigest()
    # identical events in the same second get a distinct, still verifiable, hash
    while conn.execute(select(audit_log.c.id).where(audit_log.c.row_hash == row_hash)).first():
        row_hash = hmac.new(_key, row_hash.encode(), hashlib.sha256).hexdigest()
    conn.execute(insert(audit_log).values(actor_id=actor_id, action=action, target=target,
                                          created_at=ts, prev_hash=prev, row_hash=row_hash))


def audit(actor_id, action: str, target: str = ""):
    with engine().begin() as c:
        _audit(c, actor_id, action, target)


def read_audit(actor_id: int, limit: int = 300) -> list[dict]:
    with engine().begin() as c:
        _require(c, actor_id, "admin")
        return _rows(c, select(audit_log.c.id, audit_log.c.created_at, audit_log.c.actor_id,
                               audit_log.c.action, audit_log.c.target)
                     .order_by(audit_log.c.id.desc()).limit(limit))


def verify_audit_chain(actor_id: int) -> bool:
    with engine().begin() as c:
        _require(c, actor_id, "admin")
        prev = "0" * 64
        for r in _rows(c, select(audit_log).order_by(audit_log.c.id)):
            payload = json.dumps([prev, r["actor_id"], r["action"], r["target"],
                                  r["created_at"].isoformat()])
            h = hmac.new(_key, payload.encode(), hashlib.sha256).hexdigest()
            for _ in range(50):
                if h == r["row_hash"]:
                    break
                h = hmac.new(_key, h.encode(), hashlib.sha256).hexdigest()
            if h != r["row_hash"] or r["prev_hash"] != prev:
                return False
            prev = r["row_hash"]
    return True


# ------------------------------------------------------------------ permissions
def _user(conn, user_id) -> dict:
    u = _one(conn, select(users).where(users.c.id == user_id)) if user_id else None
    if not u or not u["active"]:
        raise AccessDenied("Please sign in again.")
    return u


def _require(conn, actor_id, *roles) -> dict:
    u = _user(conn, actor_id)
    if u["role"] not in roles:
        raise AccessDenied("You do not have permission to do that.")
    return u


def _treats(conn, doctor_id, patient_id) -> bool:
    """A doctor may see a patient only while there is a care relationship."""
    return conn.execute(select(appointments.c.id).where(
        appointments.c.doctor_id == doctor_id, appointments.c.patient_id == patient_id,
        appointments.c.status.in_(("booked", "completed"))).limit(1)).first() is not None


def _require_patient(conn, patient_id):
    if _user(conn, patient_id)["role"] != "patient":
        raise ClinicError("Patient not found.")


# ------------------------------------------------------------------ accounts
def _check_password(pw: str):
    if len(pw) < 10 or not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        raise ClinicError("Password needs at least 10 characters, with letters and numbers.")
    if len(pw.encode()) > 72:
        raise ClinicError("Password is too long (72 bytes maximum).")


def _create_user(conn, email, password, role, full_name, phone="", is_demo=False) -> int:
    email = email.strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ClinicError("Enter a valid email address.")
    if not full_name.strip() or re.search(r"[\[\]()<>!`*_#|\\/:\x00-\x1f]", full_name.strip()):
        raise ClinicError("Enter a full name using letters, spaces, dots, hyphens or apostrophes.")
    _check_password(password)
    if conn.execute(select(users.c.id).where(users.c.email_hash == _email_hash(email))).first():
        raise ClinicError("We could not create that account. Try signing in, or ask reception.")
    return conn.execute(insert(users).values(
        email_hash=_email_hash(email), email_enc=enc(email),
        password_hash=bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode(),
        role=role, full_name=full_name.strip()[:120], phone_enc=enc(phone.strip()),
        active=True, failed_logins=0, is_demo=is_demo, created_at=now())).inserted_primary_key[0]


def register_patient(email, password, full_name, phone="", dob="", gender="", address="",
                     emergency_contact="", language="en", consent: dict | None = None,
                     is_demo=False) -> int:
    consent = consent or {}
    if not consent.get("data_processing"):
        raise ClinicError("Consent to store your information is required to register.")
    with engine().begin() as c:
        uid = _create_user(c, email, password, "patient", full_name, phone, is_demo)
        c.execute(insert(patients).values(
            user_id=uid, dob_enc=enc(dob), gender=gender, address_enc=enc(address),
            emergency_contact_enc=enc(emergency_contact), language=language))
        for kind in CONSENT_TYPES:
            c.execute(insert(consents).values(user_id=uid, kind=kind,
                                              granted=bool(consent.get(kind)), created_at=now()))
        _audit(c, uid, "patient.register", f"user:{uid}")
    return uid


def create_staff(actor_id, email, password, role, full_name, phone="", specialty="",
                 fee=0, bio="", slot_minutes=20) -> int:
    if role not in STAFF:
        raise ClinicError("Unknown staff role.")
    with engine().begin() as c:
        _require(c, actor_id, "admin")
        uid = _create_user(c, email, password, role, full_name, phone)
        if role == "doctor":
            c.execute(insert(doctors).values(user_id=uid, specialty=specialty or "General Medicine",
                                             fee=int(fee), bio=bio, slot_minutes=int(slot_minutes)))
        _audit(c, actor_id, "staff.create", f"user:{uid} role:{role}")
    return uid


def bootstrap_admin():
    """Create the first administrator from ADMIN_EMAIL / ADMIN_PASSWORD."""
    email, pw = setting("ADMIN_EMAIL"), setting("ADMIN_PASSWORD")
    if not email or not pw:
        return
    with engine().begin() as c:
        if c.execute(select(users.c.id).where(users.c.role == "admin")).first():
            return
        uid = _create_user(c, email, pw, "admin", "Clinic Administrator")
        _audit(c, uid, "admin.bootstrap", f"user:{uid}")


def set_user_active(actor_id, user_id, active: bool):
    with engine().begin() as c:
        _require(c, actor_id, "admin")
        if actor_id == user_id:
            raise ClinicError("You cannot disable your own account.")
        if not active and c.execute(select(appointments.c.id).where(
                appointments.c.doctor_id == user_id, appointments.c.status == "booked",
                appointments.c.start_at > now()).limit(1)).first():
            raise ClinicError("This doctor has upcoming appointments. Move or cancel them first.")
        c.execute(update(users).where(users.c.id == user_id).values(active=active))
        _audit(c, actor_id, "user.enable" if active else "user.disable", f"user:{user_id}")


def list_staff(actor_id) -> list[dict]:
    with engine().begin() as c:
        _require(c, actor_id, "admin")
        return _rows(c, select(users.c.id, users.c.full_name, users.c.role, users.c.active)
                     .where(users.c.role.in_(STAFF)).order_by(users.c.role, users.c.full_name))


def authenticate(email: str, password: str) -> dict | None:
    """Return a safe user dict, or None. Locks for 15 minutes after 5 failures."""
    with engine().begin() as c:
        u = _one(c, select(users).where(users.c.email_hash == _email_hash(email)))
        if not u:
            bcrypt.checkpw(b"x", bcrypt.hashpw(b"y", bcrypt.gensalt()))  # similar timing
            return None
        if not u["active"] or (u["locked_until"] and u["locked_until"] > now()):
            _audit(c, u["id"], "login.blocked")
            return None
        if not bcrypt.checkpw(password.encode()[:72], u["password_hash"].encode()):
            fails = u["failed_logins"] + 1
            c.execute(update(users).where(users.c.id == u["id"]).values(
                failed_logins=0 if fails >= 5 else fails,
                locked_until=now() + timedelta(minutes=15) if fails >= 5 else None))
            _audit(c, u["id"], "login.failed")
            return None
        c.execute(update(users).where(users.c.id == u["id"]).values(failed_logins=0, locked_until=None))
        _audit(c, u["id"], "login.ok")
        return {"id": u["id"], "role": u["role"], "name": u["full_name"]}


def is_active(user_id) -> bool:
    with engine().connect() as c:
        return bool(c.execute(select(users.c.active).where(users.c.id == user_id)).scalar())


# ------------------------------------------------------------------ patients & consent
def search_patients(actor_id, query: str = "") -> list[dict]:
    with engine().begin() as c:
        u = _require(c, actor_id, *STAFF)
        stmt = select(users.c.id, users.c.full_name).where(users.c.role == "patient")
        if u["role"] == "doctor":
            stmt = stmt.where(users.c.id.in_(select(appointments.c.patient_id).where(
                appointments.c.doctor_id == actor_id,
                appointments.c.status.in_(("booked", "completed")))))
        if query:
            stmt = stmt.where(func.lower(users.c.full_name).contains(query.lower(), autoescape=True))
        return _rows(c, stmt.order_by(users.c.full_name).limit(200))


def get_patient(actor_id, patient_id) -> dict:
    with engine().begin() as c:
        u = _user(c, actor_id)
        allowed = (actor_id == patient_id or u["role"] == "receptionist"
                   or (u["role"] == "doctor" and _treats(c, actor_id, patient_id)))
        if not allowed:
            _audit(c, actor_id, "patient.denied", f"user:{patient_id}")
        else:
            row = _one(c, select(users, patients).join_from(users, patients)
                       .where(users.c.id == patient_id))
            if not row:
                raise ClinicError("Patient not found.")
            _audit(c, actor_id, "patient.view", f"user:{patient_id}")
    if not allowed:  # raised after the transaction so the denial stays in the log
        raise AccessDenied("You do not have access to this patient.")
    return {"id": patient_id, "full_name": row["full_name"], "email": dec(row["email_enc"]),
            "phone": dec(row["phone_enc"]), "dob": dec(row["dob_enc"]), "gender": row["gender"],
            "address": dec(row["address_enc"]),
            "emergency_contact": dec(row["emergency_contact_enc"]), "language": row["language"]}


def update_own_profile(actor_id, phone, address, emergency_contact, language):
    with engine().begin() as c:
        _require(c, actor_id, "patient")
        c.execute(update(users).where(users.c.id == actor_id).values(phone_enc=enc(phone)))
        c.execute(update(patients).where(patients.c.user_id == actor_id).values(
            address_enc=enc(address), emergency_contact_enc=enc(emergency_contact), language=language))
        _audit(c, actor_id, "patient.update", f"user:{actor_id}")


def _consent(conn, user_id, kind) -> bool:
    return bool(conn.execute(select(consents.c.granted).where(
        consents.c.user_id == user_id, consents.c.kind == kind)
        .order_by(consents.c.id.desc()).limit(1)).scalar())


def get_consents(actor_id) -> dict:
    with engine().connect() as c:
        _require(c, actor_id, "patient")
        return {k: _consent(c, actor_id, k) for k in CONSENT_TYPES}


def has_consent(user_id, kind) -> bool:
    with engine().connect() as c:
        return _consent(c, user_id, kind)


def set_consent(actor_id, kind, granted: bool):
    if kind not in CONSENT_TYPES or kind == "data_processing":
        raise ClinicError("To withdraw data-storage consent, please contact reception.")
    with engine().begin() as c:
        _require(c, actor_id, "patient")
        c.execute(insert(consents).values(user_id=actor_id, kind=kind, granted=granted,
                                          created_at=now()))
        if not granted:
            c.execute(update(notifications).where(
                notifications.c.user_id == actor_id, notifications.c.channel == kind,
                notifications.c.status == "pending").values(status="cancelled"))
        _audit(c, actor_id, "consent.change", f"{kind}:{granted}")


# ------------------------------------------------------------------ doctors & slots
def list_doctors() -> list[dict]:
    """Public directory: no sensitive fields."""
    with engine().connect() as c:
        return _rows(c, select(users.c.id, users.c.full_name, doctors.c.specialty, doctors.c.bio,
                               doctors.c.fee, doctors.c.slot_minutes)
                     .join_from(users, doctors).where(users.c.active).order_by(users.c.full_name))


def get_availability(doctor_id) -> list[dict]:
    with engine().connect() as c:
        return _rows(c, select(availability).where(availability.c.doctor_id == doctor_id)
                     .order_by(availability.c.weekday, availability.c.start_min))


def set_availability(actor_id, doctor_id, weekday: int, start: time | None, end: time | None):
    """Replace one weekday's hours. Pass None to mark the day closed."""
    with engine().begin() as c:
        u = _require(c, actor_id, "doctor", "admin")
        if u["role"] == "doctor" and actor_id != doctor_id:
            raise AccessDenied("Doctors can only change their own hours.")
        c.execute(availability.delete().where(availability.c.doctor_id == doctor_id,
                                              availability.c.weekday == weekday))
        if start and end:
            s, e = start.hour * 60 + start.minute, end.hour * 60 + end.minute
            if e <= s:
                raise ClinicError("End time must be after start time.")
            c.execute(insert(availability).values(doctor_id=doctor_id, weekday=weekday,
                                                  start_min=s, end_min=e))
        # refuse (and roll back) if an existing booking would fall outside the new hours
        for when in c.execute(select(appointments.c.start_at).where(
                appointments.c.doctor_id == doctor_id, appointments.c.status == "booked",
                appointments.c.start_at > now())).scalars():
            minute = when.hour * 60 + when.minute
            if when.weekday() == weekday and not (start and end and s <= minute < e):
                raise ClinicError(f"A booking on {_when(when)} is outside these hours. Move it first.")
        _audit(c, actor_id, "availability.set", f"doctor:{doctor_id} day:{weekday}")


def add_time_off(actor_id, doctor_id, day: date, reason=""):
    with engine().begin() as c:
        u = _require(c, actor_id, "doctor", "admin")
        if u["role"] == "doctor" and actor_id != doctor_id:
            raise AccessDenied("Doctors can only change their own leave.")
        booked = c.execute(select(func.count()).select_from(appointments).where(
            appointments.c.doctor_id == doctor_id, appointments.c.status == "booked",
            appointments.c.start_at >= datetime.combine(day, time.min),
            appointments.c.start_at < datetime.combine(day + timedelta(days=1), time.min))).scalar()
        if booked:
            raise ClinicError(f"{booked} appointment(s) are booked that day. Move them first.")
        try:
            c.execute(insert(time_off).values(doctor_id=doctor_id, day=day, reason=reason[:200]))
        except IntegrityError:
            raise ClinicError("That day is already marked as leave.") from None
        _audit(c, actor_id, "timeoff.add", f"doctor:{doctor_id}")


def _slots(conn, doctor_id, day: date) -> list[datetime]:
    doc = _one(conn, select(doctors).where(doctors.c.user_id == doctor_id))
    if not doc or conn.execute(select(time_off.c.id).where(
            time_off.c.doctor_id == doctor_id, time_off.c.day == day)).first():
        return []
    midnight = datetime.combine(day, time.min)
    taken = set(conn.execute(select(appointments.c.start_at).where(
        appointments.c.doctor_id == doctor_id, appointments.c.status == "booked",
        appointments.c.start_at >= midnight,
        appointments.c.start_at < midnight + timedelta(days=1))).scalars())
    out, current = [], now()
    for a in _rows(conn, select(availability).where(
            availability.c.doctor_id == doctor_id, availability.c.weekday == day.weekday())
            .order_by(availability.c.start_min)):
        minute = a["start_min"]
        while minute + doc["slot_minutes"] <= a["end_min"]:
            slot = midnight + timedelta(minutes=minute)
            if slot > current and slot not in taken:
                out.append(slot)
            minute += doc["slot_minutes"]
    return out


def free_slots(doctor_id: int, day: date) -> list[datetime]:
    if day > now().date() + timedelta(days=90):
        return []
    with engine().connect() as c:
        if not c.execute(select(users.c.id).where(users.c.id == doctor_id, users.c.active)).first():
            return []
        return _slots(c, doctor_id, day)


def next_available_days(doctor_id: int, count=5) -> list[date]:
    out, day = [], now().date()
    for _ in range(45):
        if free_slots(doctor_id, day):
            out.append(day)
            if len(out) == count:
                break
        day += timedelta(days=1)
    return out


# ------------------------------------------------------------------ appointments
def _queue(conn, user_id, kind, message, key, send_after=None):
    """Queue one message per consented channel. Messages carry no clinical detail."""
    for channel in ("email", "sms", "whatsapp"):
        if not _consent(conn, user_id, channel):
            continue
        dedupe = f"{key}:{channel}"
        if conn.execute(select(notifications.c.id).where(notifications.c.dedupe_key == dedupe)).first():
            continue
        conn.execute(insert(notifications).values(
            user_id=user_id, channel=channel, kind=kind, body_enc=enc(message),
            send_after=send_after or now(), status="pending", attempts=0,
            dedupe_key=dedupe, created_at=now()))


def _when(dt: datetime) -> str:
    return dt.strftime("%a %d %b %Y at %H:%M")


def _check_booking_actor(conn, actor_id, patient_id):
    u = _user(conn, actor_id)
    if u["role"] == "patient" and actor_id != patient_id:
        raise AccessDenied("You can only manage your own appointments.")
    if u["role"] not in ("patient", "receptionist"):
        raise AccessDenied("Only patients and reception can manage bookings.")


def _insert_appointment(conn, actor_id, patient_id, doctor_id, start_at, reason_enc) -> int:
    if start_at not in _slots(conn, doctor_id, start_at.date()):
        raise ClinicError("That time is no longer available. Please choose another.")
    try:
        return conn.execute(insert(appointments).values(
            patient_id=patient_id, doctor_id=doctor_id, start_at=start_at, status="booked",
            reason_enc=reason_enc, created_by=actor_id, created_at=now())).inserted_primary_key[0]
    except IntegrityError:
        raise ClinicError("That time clashes with another booking. Please choose another.") from None


def book_appointment(actor_id, patient_id, doctor_id, start_at: datetime, reason="") -> int:
    with engine().begin() as c:
        _check_booking_actor(c, actor_id, patient_id)
        _require_patient(c, patient_id)
        _user(c, doctor_id)
        if start_at.date() > now().date() + timedelta(days=90):
            raise ClinicError("Bookings open 90 days ahead.")
        aid = _insert_appointment(c, actor_id, patient_id, doctor_id, start_at, enc(reason[:500]))
        _queue(c, patient_id, "confirmation",
               f"Your clinic appointment is confirmed for {_when(start_at)}.", f"confirm:{aid}")
        _audit(c, actor_id, "appointment.book", f"appt:{aid}")
    return aid


def _own_booked(conn, actor_id, appointment_id) -> dict:
    a = _one(conn, select(appointments).where(appointments.c.id == appointment_id))
    if not a:
        raise ClinicError("Appointment not found.")
    _check_booking_actor(conn, actor_id, a["patient_id"])
    if a["status"] != "booked" or a["start_at"] <= now():
        raise ClinicError("Only upcoming appointments can be changed.")
    return a


def _cancel_pending(conn, appointment_id):
    conn.execute(update(notifications).where(
        notifications.c.status == "pending",
        or_(notifications.c.dedupe_key.like(f"confirm:{appointment_id}:%"),
            notifications.c.dedupe_key.like(f"remind:{appointment_id}:%")))
        .values(status="cancelled"))


def cancel_appointment(actor_id, appointment_id):
    with engine().begin() as c:
        a = _own_booked(c, actor_id, appointment_id)
        c.execute(update(appointments).where(appointments.c.id == appointment_id)
                  .values(status="cancelled"))
        _cancel_pending(c, appointment_id)
        _queue(c, a["patient_id"], "cancellation",
               f"Your appointment on {_when(a['start_at'])} has been cancelled.",
               f"cancel:{appointment_id}")
        _audit(c, actor_id, "appointment.cancel", f"appt:{appointment_id}")


def reschedule_appointment(actor_id, appointment_id, new_start: datetime) -> int:
    """Atomic: if the new slot fails, the old booking is kept."""
    with engine().begin() as c:
        a = _own_booked(c, actor_id, appointment_id)
        c.execute(update(appointments).where(appointments.c.id == appointment_id)
                  .values(status="rescheduled"))
        aid = _insert_appointment(c, actor_id, a["patient_id"], a["doctor_id"], new_start,
                                  a["reason_enc"])
        _cancel_pending(c, appointment_id)
        _queue(c, a["patient_id"], "reschedule",
               f"Your appointment has moved to {_when(new_start)}.", f"confirm:{aid}")
        _audit(c, actor_id, "appointment.reschedule", f"appt:{appointment_id}->{aid}")
    return aid


def mark_appointment(actor_id, appointment_id, status: str):
    if status not in ("completed", "no_show"):
        raise ClinicError("Unknown status.")
    with engine().begin() as c:
        u = _require(c, actor_id, "doctor", "receptionist")
        a = _one(c, select(appointments).where(appointments.c.id == appointment_id))
        if not a or a["status"] != "booked":
            raise ClinicError("Only booked appointments can be updated.")
        if u["role"] == "doctor" and a["doctor_id"] != actor_id:
            raise AccessDenied("This is another doctor's appointment.")
        if a["start_at"].date() > now().date():
            raise ClinicError("Future appointments cannot be marked yet.")
        c.execute(update(appointments).where(appointments.c.id == appointment_id).values(status=status))
        _cancel_pending(c, appointment_id)
        _audit(c, actor_id, f"appointment.{status}", f"appt:{appointment_id}")


def list_appointments(actor_id, start: date | None = None, end: date | None = None,
                      patient_id: int | None = None) -> list[dict]:
    """Patients see their own, doctors their own list, reception sees all."""
    with engine().connect() as c:
        u = _require(c, actor_id, "patient", "doctor", "receptionist")
        p, d = users.alias("p"), users.alias("d")
        stmt = (select(appointments, p.c.full_name.label("patient"), d.c.full_name.label("doctor"))
                .join(p, p.c.id == appointments.c.patient_id)
                .join(d, d.c.id == appointments.c.doctor_id))
        if u["role"] == "patient":
            stmt = stmt.where(appointments.c.patient_id == actor_id)
        elif u["role"] == "doctor":
            stmt = stmt.where(appointments.c.doctor_id == actor_id)
        if patient_id:
            stmt = stmt.where(appointments.c.patient_id == patient_id)
        if start:
            stmt = stmt.where(appointments.c.start_at >= datetime.combine(start, time.min))
        if end:
            stmt = stmt.where(appointments.c.start_at < datetime.combine(end + timedelta(days=1), time.min))
        out = _rows(c, stmt.order_by(appointments.c.start_at))
    for r in out:
        reason = r.pop("reason_enc")
        # visit reasons are health information: not shown to reception
        r["reason"] = dec(reason) if u["role"] in ("patient", "doctor") else ""
    return out


# ------------------------------------------------------------------ medical records
def _check_upload(name: str, data: bytes):
    if len(data) > MAX_UPLOAD_BYTES:
        raise ClinicError("File is larger than 5 MB.")
    magic = {".pdf": b"%PDF", ".png": b"\x89PNG", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff"}
    sig = magic.get(Path(name).suffix.lower())
    if not sig or not data.startswith(sig):
        raise ClinicError("Only genuine PDF, PNG or JPG files are accepted.")


def add_record(actor_id, patient_id, kind, title, body, file_name=None, file_bytes=None,
               released=False) -> int:
    if kind not in RECORD_KINDS or not title.strip():
        raise ClinicError("Choose a record type and enter a title.")
    if file_bytes:
        _check_upload(file_name or "", file_bytes)
    with engine().begin() as c:
        _require(c, actor_id, "doctor")  # only doctors author clinical records
        _require_patient(c, patient_id)
        if not _treats(c, actor_id, patient_id):
            raise AccessDenied("You have no appointment with this patient.")
        rid = c.execute(insert(records).values(
            patient_id=patient_id, author_id=actor_id, kind=kind, title_enc=enc(title.strip()),
            body_enc=enc(body), file_name_enc=enc(Path(file_name).name) if file_bytes else None,
            file_enc=_fernet.encrypt(file_bytes) if file_bytes else None,
            released=released, created_at=now())).inserted_primary_key[0]
        _audit(c, actor_id, "record.add", f"record:{rid} user:{patient_id}")
    return rid


def release_record(actor_id, record_id):
    with engine().begin() as c:
        _require(c, actor_id, "doctor")
        r = _one(c, select(records.c.patient_id, records.c.author_id).where(records.c.id == record_id))
        if not r or r["author_id"] != actor_id or not _treats(c, actor_id, r["patient_id"]):
            raise AccessDenied("Only the doctor who wrote this record can release it.")
        c.execute(update(records).where(records.c.id == record_id).values(released=True))
        _audit(c, actor_id, "record.release", f"record:{record_id}")


def list_records(actor_id, patient_id) -> list[dict]:
    """Patient: own released records. Doctor: patients they treat. Nobody else."""
    with engine().begin() as c:
        u = _user(c, actor_id)
        own = u["role"] == "patient" and actor_id == patient_id
        allowed = own or (u["role"] == "doctor" and _treats(c, actor_id, patient_id))
        if allowed:
            stmt = select(records, users.c.full_name.label("author")).join(
                users, users.c.id == records.c.author_id).where(records.c.patient_id == patient_id)
            if own:
                stmt = stmt.where(records.c.released)
            rows = _rows(c, stmt.order_by(records.c.created_at.desc(), records.c.id.desc()))
        _audit(c, actor_id, "record.view" if allowed else "record.denied", f"user:{patient_id}")
    if not allowed:
        raise AccessDenied("You do not have access to these medical records.")
    out = []
    for r in rows:
        out.append({"id": r["id"], "kind": r["kind"], "title": dec(r["title_enc"]),
                    "body": dec(r["body_enc"]), "author": r["author"], "released": r["released"],
                    "created_at": r["created_at"], "file_name": dec(r["file_name_enc"]),
                    "file": _fernet.decrypt(r["file_enc"]) if r["file_enc"] else None})
    return out


# ------------------------------------------------------------------ billing
def create_invoice(actor_id, patient_id, description, amount: int, appointment_id=None) -> int:
    if amount <= 0 or not description.strip():
        raise ClinicError("Enter a description and a positive amount.")
    with engine().begin() as c:
        _require(c, actor_id, "receptionist", "admin")
        _require_patient(c, patient_id)
        if appointment_id:
            owner = c.execute(select(appointments.c.patient_id)
                              .where(appointments.c.id == appointment_id)).scalar()
            if owner != patient_id:
                raise ClinicError("That appointment belongs to someone else.")
            if c.execute(select(invoices.c.id).where(invoices.c.appointment_id == appointment_id,
                                                     invoices.c.status != "void")).first():
                raise ClinicError("That appointment already has an invoice.")
        iid = c.execute(insert(invoices).values(
            patient_id=patient_id, appointment_id=appointment_id, description=description[:200],
            amount=int(amount), status="unpaid", created_at=now())).inserted_primary_key[0]
        _audit(c, actor_id, "invoice.create", f"invoice:{iid}")
    return iid


def record_payment(actor_id, invoice_id, amount: int, method: str):
    with engine().begin() as c:
        _require(c, actor_id, "receptionist", "admin")
        stmt = select(invoices).where(invoices.c.id == invoice_id)
        inv = _one(c, stmt.with_for_update())
        if not inv or inv["status"] in ("paid", "void"):
            raise ClinicError("This invoice cannot take a payment.")
        paid = c.execute(select(func.coalesce(func.sum(payments.c.amount), 0))
                         .where(payments.c.invoice_id == invoice_id)).scalar()
        if amount <= 0 or amount > inv["amount"] - paid:
            raise ClinicError(f"Amount must be between 1 and {inv['amount'] - paid}.")
        c.execute(insert(payments).values(invoice_id=invoice_id, amount=int(amount), method=method,
                                          recorded_by=actor_id, created_at=now()))
        c.execute(update(invoices).where(invoices.c.id == invoice_id).values(
            status="paid" if paid + amount == inv["amount"] else "partial"))
        _audit(c, actor_id, "payment.record", f"invoice:{invoice_id}")


def list_invoices(actor_id, patient_id=None) -> list[dict]:
    with engine().connect() as c:
        u = _require(c, actor_id, "patient", "receptionist", "admin")
        if u["role"] == "patient":
            patient_id = actor_id
        paid = (select(payments.c.invoice_id, func.sum(payments.c.amount).label("paid"))
                .group_by(payments.c.invoice_id).subquery())
        stmt = (select(invoices, users.c.full_name.label("patient"),
                       func.coalesce(paid.c.paid, 0).label("paid"))
                .join(users, users.c.id == invoices.c.patient_id)
                .outerjoin(paid, paid.c.invoice_id == invoices.c.id))
        if patient_id:
            stmt = stmt.where(invoices.c.patient_id == patient_id)
        out = _rows(c, stmt.order_by(invoices.c.id.desc()))
    for r in out:
        r["balance"] = 0 if r["status"] == "void" else r["amount"] - r["paid"]
    return out


# ------------------------------------------------------------------ follow-ups & notifications
def create_followup(actor_id, patient_id, message, send_on: date) -> int:
    if not message.strip():
        raise ClinicError("Write the follow-up message.")
    with engine().begin() as c:
        _require(c, actor_id, "doctor")
        if not _treats(c, actor_id, patient_id):
            raise AccessDenied("You have no appointment with this patient.")
        fid = c.execute(insert(followups).values(
            patient_id=patient_id, doctor_id=actor_id, message_enc=enc(message.strip()[:500]),
            send_on=send_on, status="draft", created_at=now())).inserted_primary_key[0]
        _audit(c, actor_id, "followup.draft", f"followup:{fid}")
    return fid


def set_followup_status(actor_id, followup_id, status: str):
    if status not in ("approved", "cancelled"):
        raise ClinicError("Unknown status.")
    with engine().begin() as c:
        _require(c, actor_id, "doctor")
        f = _one(c, select(followups).where(followups.c.id == followup_id))
        if not f or f["doctor_id"] != actor_id or f["status"] not in ("draft", "approved"):
            raise AccessDenied("You cannot change this follow-up.")
        c.execute(update(followups).where(followups.c.id == followup_id).values(status=status))
        _audit(c, actor_id, f"followup.{status}", f"followup:{followup_id}")


def list_followups(actor_id) -> list[dict]:
    with engine().connect() as c:
        _require(c, actor_id, "doctor")
        out = _rows(c, select(followups, users.c.full_name.label("patient"))
                    .join(users, users.c.id == followups.c.patient_id)
                    .where(followups.c.doctor_id == actor_id).order_by(followups.c.id.desc()))
    for r in out:
        r["message"] = dec(r.pop("message_enc"))
    return out


def queue_due_notifications() -> int:
    """Queue 24-hour reminders and doctor-approved follow-ups. Safe to run repeatedly."""
    with engine().begin() as c:
        before = c.execute(select(func.count()).select_from(notifications)).scalar()
        for a in _rows(c, select(appointments).where(
                appointments.c.status == "booked", appointments.c.start_at > now(),
                appointments.c.start_at <= now() + timedelta(hours=24))):
            _queue(c, a["patient_id"], "reminder",
                   f"Reminder: you have a clinic appointment on {_when(a['start_at'])}.",
                   f"remind:{a['id']}")
        for f in _rows(c, select(followups).where(followups.c.status == "approved",
                                                  followups.c.send_on <= now().date())):
            active = c.execute(select(func.count()).select_from(users).where(
                users.c.id.in_((f["patient_id"], f["doctor_id"])), users.c.active)).scalar()
            if active != 2 or not _treats(c, f["doctor_id"], f["patient_id"]):
                c.execute(update(followups).where(followups.c.id == f["id"]).values(status="cancelled"))
                continue
            if not any(_consent(c, f["patient_id"], k) for k in ("email", "sms", "whatsapp")):
                continue  # stays "approved" so staff can see it was never sent
            _queue(c, f["patient_id"], "followup", dec(f["message_enc"]), f"followup:{f['id']}")
            c.execute(update(followups).where(followups.c.id == f["id"]).values(status="queued"))
        added = c.execute(select(func.count()).select_from(notifications)).scalar() - before
    return added


def _post_webhook(url: str, secret: str, payload: dict):
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "X-Clinic-Signature": sig,
        "X-Clinic-Token": secret})
    with urllib.request.urlopen(req, timeout=10) as resp:  # raises on HTTP errors
        resp.read()


def dispatch_notifications(limit=50) -> dict:
    """Send pending messages to n8n. Without a webhook they are only marked 'simulated'."""
    url, secret = setting("N8N_WEBHOOK_URL"), setting("N8N_WEBHOOK_SECRET")
    result = {"sent": 0, "simulated": 0, "failed": 0}
    if url and not demo_mode() and (not url.startswith("https://") or len(secret) < 16):
        raise ClinicError("Use an https webhook URL and a secret of 16+ characters.")
    with engine().begin() as c:
        due = _rows(c, select(notifications, users.c.email_enc, users.c.phone_enc, users.c.is_demo)
                    .join(users, users.c.id == notifications.c.user_id)
                    .where(notifications.c.status == "pending", notifications.c.send_after <= now(),
                           users.c.active)
                    .limit(limit).with_for_update(of=notifications, skip_locked=True))
        for n in due:
            attempts = n["attempts"] + 1
            if not url or n["is_demo"]:  # demo people are never contacted
                status = "simulated"
            else:
                try:
                    _post_webhook(url, secret, {
                        "id": n["id"], "channel": n["channel"], "message": dec(n["body_enc"]),
                        "to": dec(n["email_enc"] if n["channel"] == "email" else n["phone_enc"])})
                    status = "sent"
                except Exception:
                    status = "failed" if attempts >= 3 else "pending"
                    result["failed"] += 1
            if status in result and status != "failed":
                result[status] += 1
            c.execute(update(notifications).where(notifications.c.id == n["id"])
                      .values(status=status, attempts=attempts))
    return result


def list_notifications(actor_id) -> list[dict]:
    with engine().connect() as c:
        u = _require(c, actor_id, "patient", "receptionist", "admin")
        stmt = select(notifications, users.c.full_name.label("recipient")).join(
            users, users.c.id == notifications.c.user_id)
        if u["role"] == "patient":
            stmt = stmt.where(notifications.c.user_id == actor_id)
        out = _rows(c, stmt.order_by(notifications.c.id.desc()).limit(100))
    for r in out:
        body = dec(r.pop("body_enc"))
        # follow-up text is clinical: only the patient may read it here
        r["message"] = body if u["role"] == "patient" or r["kind"] != "followup" else "(private)"
    return out


# ------------------------------------------------------------------ human handoff
def create_handoff(user_id, message, urgency="normal", contact="") -> int:
    with engine().begin() as c:
        hid = c.execute(insert(handoffs).values(
            user_id=user_id, urgency=urgency, message_enc=enc(message[:1000]),
            contact_enc=enc(contact[:120]), status="open", created_at=now())).inserted_primary_key[0]
        _audit(c, user_id, f"handoff.{urgency}", f"handoff:{hid}")
    return hid


def list_handoffs(actor_id, only_open=True) -> list[dict]:
    with engine().connect() as c:
        u = _require(c, actor_id, "patient", "receptionist", "admin")
        stmt = select(handoffs, users.c.full_name, users.c.phone_enc).outerjoin(
            users, users.c.id == handoffs.c.user_id)
        if u["role"] == "patient":
            stmt = stmt.where(handoffs.c.user_id == actor_id)
        elif only_open:
            stmt = stmt.where(handoffs.c.status == "open")
        out = _rows(c, stmt.order_by((handoffs.c.urgency == "urgent").desc(),
                                     handoffs.c.id.desc())
                    .limit(None if only_open and u["role"] != "patient" else 100))
    for r in out:
        r["message"], r["reply"] = dec(r.pop("message_enc")), dec(r.pop("reply_enc"))
        r["contact"] = dec(r.pop("contact_enc")) or dec(r.pop("phone_enc"))
        r["name"] = r.pop("full_name") or "Website visitor"
    return out


def resolve_handoff(actor_id, handoff_id, reply=""):
    with engine().begin() as c:
        _require(c, actor_id, "receptionist", "admin")
        c.execute(update(handoffs).where(handoffs.c.id == handoff_id).values(
            status="resolved", reply_enc=enc(reply), handled_by=actor_id))
        _audit(c, actor_id, "handoff.resolve", f"handoff:{handoff_id}")


# ------------------------------------------------------------------ approved documents
def save_document(actor_id, title, language, category, content) -> int:
    if not title.strip() or not content.strip() or language not in ("en", "ur") \
            or category not in ("clinic", "health"):
        raise ClinicError("Complete every field.")
    with engine().begin() as c:
        _require(c, actor_id, "doctor", "admin")
        did = c.execute(insert(documents).values(
            title=title.strip()[:160], language=language, category=category,
            content=content.strip(), is_demo=False)).inserted_primary_key[0]
        _audit(c, actor_id, "document.draft", f"document:{did}")
    return did


def set_document_approval(actor_id, document_id, approved: bool):
    """Only a doctor can approve what the assistant is allowed to say."""
    with engine().begin() as c:
        _require(c, actor_id, "doctor")
        c.execute(update(documents).where(documents.c.id == document_id).values(
            approved_by=actor_id if approved else None, approved_at=now() if approved else None))
        _audit(c, actor_id, "document.approve" if approved else "document.withdraw",
               f"document:{document_id}")


def list_documents(approved_only=True) -> list[dict]:
    with engine().connect() as c:
        stmt = select(documents)
        if approved_only:
            stmt = stmt.where(documents.c.approved_by.is_not(None))
        return _rows(c, stmt.order_by(documents.c.id))


# ------------------------------------------------------------------ analytics
def analytics(actor_id, days=30) -> dict:
    """Aggregates only: no patient names leave this function."""
    with engine().connect() as c:
        _require(c, actor_id, "admin")
        since = datetime.combine(now().date() - timedelta(days=days - 1), time.min)
        until = datetime.combine(now().date() + timedelta(days=1), time.min)
        appts = _rows(c, select(appointments.c.start_at, appointments.c.status,
                                appointments.c.patient_id, users.c.full_name.label("doctor"))
                      .join(users, users.c.id == appointments.c.doctor_id)
                      .where(appointments.c.start_at >= since, appointments.c.start_at < until,
                             appointments.c.status != "rescheduled"))
        pays = _rows(c, select(payments.c.amount, payments.c.method, payments.c.created_at)
                     .where(payments.c.created_at >= since))
        billed = c.execute(select(func.coalesce(func.sum(invoices.c.amount), 0))
                           .where(invoices.c.status != "void")).scalar()
        collected = c.execute(select(func.coalesce(func.sum(payments.c.amount), 0))).scalar()
        total_patients = c.execute(select(func.count()).select_from(users)
                                   .where(users.c.role == "patient")).scalar()
        upcoming = c.execute(select(func.count()).select_from(appointments).where(and_(
            appointments.c.status == "booked", appointments.c.start_at > now()))).scalar()
    done = [a for a in appts if a["status"] == "completed"]
    missed = [a for a in appts if a["status"] == "no_show"]
    attended_base = len(done) + len(missed)
    return {
        "patients": total_patients, "upcoming": upcoming, "visits": len(done),
        "unique_patients": len({a["patient_id"] for a in done}),
        "no_show_rate": len(missed) / attended_base if attended_base else 0.0,
        "revenue": sum(p["amount"] for p in pays), "outstanding": billed - collected,
        "appointments": [{"date": a["start_at"].date(), "status": a["status"],
                          "doctor": a["doctor"]} for a in appts],
        "payments": [{"date": p["created_at"].date(), "amount": p["amount"],
                      "method": p["method"]} for p in pays],
    }


def new_secret() -> str:
    return secrets.token_urlsafe(32)
