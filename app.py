"""AI Smart Clinic: Streamlit interface.   Run:  streamlit run app.py"""
from __future__ import annotations

import html
import os
import re
from datetime import date, datetime, time, timedelta
from time import monotonic

import pandas as pd
import plotly.express as px
import streamlit as st

st.set_page_config(page_title="AI Smart Clinic", page_icon="🩺", layout="wide")


def _load_secrets():
    """Streamlit Cloud secrets become environment variables."""
    try:
        for key, value in st.secrets.items():
            if isinstance(value, (str, int, float, bool)):
                os.environ.setdefault(key, str(value))
    except Exception:  # no secrets file locally: .env is used instead
        pass


_load_secrets()

import database as db  # noqa: E402  (after secrets are loaded)
import workflow  # noqa: E402
from agents import AGENTS, fmt, money  # noqa: E402

BLUE, GREEN, GREY, AMBER = "#0B5FA5", "#12A37A", "#9AA9B5", "#D98E04"
STATUS_COLORS = {"completed": GREEN, "booked": BLUE, "cancelled": GREY, "no_show": AMBER}
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
IDLE_SECONDS = 30 * 60

CSS = """
<style>
.stApp {background: linear-gradient(180deg,#F2F9FD 0%,#FFFFFF 320px);}
.hero {background: linear-gradient(120deg,#073B6B,#0B5FA5 55%,#12A37A); color:#fff;
  border-radius:18px; padding:22px 28px; margin-bottom:18px; box-shadow:0 10px 28px rgba(11,95,165,.22);}
.hero h1 {color:#fff; font-size:1.7rem; margin:0; padding:0;}
.hero p {margin:6px 0 0; opacity:.92;}
.cards {display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; margin-bottom:16px;}
.card {background:#fff; border:1px solid #DCEBF5; border-left:5px solid #12A37A; border-radius:14px;
  padding:13px 16px; box-shadow:0 4px 14px rgba(11,95,165,.07);}
.card .label {color:#526579; font-size:.82rem;}
.card .value {color:#073B6B; font-size:1.5rem; font-weight:700; overflow-wrap:anywhere;}
.appt {border-radius:10px; padding:7px 9px; margin-bottom:6px; background:#EAF4FC;
  border-left:4px solid #0B5FA5; font-size:.8rem; color:#102A43;}
.appt.completed {background:#E6F7F1; border-color:#12A37A;}
.appt.no_show {background:#FDF3E0; border-color:#D98E04;}
[class*="st-key-rtl"] {direction:rtl; text-align:right;}
@media (max-width:640px) {.hero {padding:16px;} .hero h1 {font-size:1.3rem;}}
</style>
"""


@st.cache_resource
def start_database():
    db.init_db()
    if db.demo_mode():
        import sample_data
        sample_data.seed()
    db.bootstrap_admin()
    return True


def hero(title: str, subtitle: str = ""):
    st.markdown(f'<div class="hero"><h1>{html.escape(title)}</h1><p>{html.escape(subtitle)}</p></div>',
                unsafe_allow_html=True)


def cards(items: list[tuple]):
    inner = "".join(f'<div class="card"><div class="label">{html.escape(str(k))}</div>'
                    f'<div class="value">{html.escape(str(v))}</div></div>' for k, v in items)
    st.markdown(f'<div class="cards">{inner}</div>', unsafe_allow_html=True)


def plain(text: str) -> str:
    """Show user-written text literally (no links, images or formatting)."""
    return re.sub(r"([\\`*_{}\[\]<>()#+\-.!|~$:])", r"\\\1", text or "")


def flash(message: str):
    st.session_state["flash"] = message
    st.rerun()


def act(fn, *args, ok="Saved.", **kwargs):
    """Run a data action and show a friendly result."""
    try:
        fn(*args, **kwargs)
    except db.ClinicError as exc:
        st.error(str(exc))
    else:
        flash(ok)


def table(rows: list[dict], columns: dict, empty="Nothing to show yet."):
    if not rows:
        st.info(empty)
        return
    st.dataframe(pd.DataFrame(rows)[list(columns)].rename(columns=columns),
                 hide_index=True, width="stretch")


def pick(label, items, fmt_item, key):
    """Selectbox over dicts; returns the chosen dict or None."""
    if not items:
        return None
    by_id = {i["id"]: i for i in items}
    chosen = st.selectbox(label, list(by_id), format_func=lambda i: fmt_item(by_id[i]), key=key)
    return by_id.get(chosen)


# ------------------------------------------------------------------ chat
def chat(user: dict | None):
    s = st.session_state
    lang_label = st.radio("Language / زبان", ["English", "اردو"], horizontal=True, key="chat_lang")
    lang = "ur" if lang_label == "اردو" else "en"
    s.setdefault("chat", [])
    s.setdefault("flow", {})
    st.caption("General information only, not medical advice. In an emergency call "
               f"{db.setting('EMERGENCY_NUMBER', '1122')}.")
    if user and not db.has_consent(user["id"], "ai_chat"):
        st.info("External AI is off for your account, so replies use only built-in logic. "
                "You can change this under Profile & consent.")

    def send(message="", choice="", shown=""):
        recent = [x for x in s.get("sent", []) if monotonic() - x < 60]
        if len(recent) >= 15:
            st.warning("Too many messages. Please wait a minute.")
            return
        s["sent"] = recent + [monotonic()]
        s["chat"].append({"role": "user", "text": shown or message, "lang": lang})
        try:
            out = workflow.handle(message, user, lang, s["flow"], choice)
        except Exception:
            workflow.A.log.exception("Chat failure")
            out = {"text": "Sorry, something went wrong. Please contact reception.",
                   "options": [], "flow": {}, "agent": "System"}
        s["flow"] = out["flow"]
        s["chat"].append({"role": "assistant", "lang": lang, **out})
        s["chat"] = s["chat"][-40:]
        st.rerun()

    quick = {"en": ["Book an appointment", "Clinic hours", "My bills", "Talk to staff"],
             "ur": ["اپائنٹمنٹ بک کریں", "کلینک کے اوقات", "میرا بل", "عملے سے بات"]}[lang]
    for col, label in zip(st.columns(4), quick):
        if col.button(label, key=f"quick_{label}", width="stretch"):
            send(label)

    box = st.container(height=430, border=True)
    with box:
        if not s["chat"]:
            st.chat_message("assistant").write(workflow.A.t(lang, "greeting"))
        for i, m in enumerate(s["chat"]):
            with st.chat_message(m["role"]):
                with st.container(key=f"{'rtl' if m['lang'] == 'ur' else 'ltr'}_{i}"):
                    if m["role"] == "assistant":
                        st.caption(f"🤖 {m['agent']}")
                        st.markdown(m["text"])
                    else:
                        st.markdown(plain(m["text"]))
        last = s["chat"][-1] if s["chat"] else None
        if last and last.get("options"):
            cols = st.columns(3)
            for j, option in enumerate(last["options"][:24]):
                if cols[j % 3].button(option["label"], key=f"opt_{len(s['chat'])}_{j}", width="stretch"):
                    previous = next((m["text"] for m in reversed(s["chat"]) if m["role"] == "user"), "")
                    message = previous if option["value"] == "handoff" else ""
                    send(message, option["value"], option["label"])

    text = st.chat_input("Type your message… / اپنا پیغام لکھیں", max_chars=1000)
    if text:
        send(text)


# ------------------------------------------------------------------ calendar
def week_start(key: str) -> date:
    s = st.session_state
    s.setdefault(key, db.now().date())
    a, b, c, d = st.columns([1, 1, 1, 4])
    if a.button("◀ Week", key=f"{key}_prev", width="stretch"):
        s[key] -= timedelta(days=7)
    if b.button("Today", key=f"{key}_today", width="stretch"):
        s[key] = db.now().date()
    if c.button("Week ▶", key=f"{key}_next", width="stretch"):
        s[key] += timedelta(days=7)
    start = s[key] - timedelta(days=s[key].weekday())
    d.markdown(f"**{start:%d %b} to {start + timedelta(days=6):%d %b %Y}**")
    return start


def schedule_calendar(user):
    start = week_start("staff_week")
    rows = [a for a in db.list_appointments(user["id"], start, start + timedelta(days=6))
            if a["status"] in ("booked", "completed", "no_show")]
    for offset, col in enumerate(st.columns(7)):
        day = start + timedelta(days=offset)
        with col:
            st.markdown(f"**{day:%a %d}**")
            todays = [a for a in rows if a["start_at"].date() == day]
            for a in todays:
                who = a["patient"] if user["role"] == "receptionist" else f"{a['patient']}"
                extra = a["doctor"] if user["role"] == "receptionist" else a["status"]
                st.markdown(f'<div class="appt {a["status"]}"><b>{a["start_at"]:%H:%M}</b> '
                            f'{html.escape(who)}<br>{html.escape(extra)}</div>', unsafe_allow_html=True)
            if not todays:
                st.caption("—")


def slot_calendar(user, patient_id: int, key: str):
    """Click a free time to book it."""
    doctor = pick("Doctor", db.list_doctors(),
                  lambda d: f"{d['full_name']} · {d['specialty']} · {money(d['fee'])}", f"{key}_doc")
    if not doctor:
        st.info("No doctors yet.")
        return
    start = week_start(f"{key}_week")
    selected = st.session_state.get(f"{key}_slot")
    if selected and selected[0] == doctor["id"]:
        with st.container(border=True):
            st.markdown(f"**Confirm:** {doctor['full_name']}, {fmt(selected[1])}")
            reason = st.text_input("Reason for visit (optional)", max_chars=500, key=f"{key}_reason")
            yes, no = st.columns(2)
            if yes.button("Confirm booking", type="primary", key=f"{key}_yes", width="stretch"):
                st.session_state.pop(f"{key}_slot")
                act(db.book_appointment, user["id"], patient_id, doctor["id"], selected[1],
                    reason, ok="Appointment booked.")
            if no.button("Choose another", key=f"{key}_no", width="stretch"):
                st.session_state.pop(f"{key}_slot")
                st.rerun()
    for offset, col in enumerate(st.columns(7)):
        day = start + timedelta(days=offset)
        with col:
            st.markdown(f"**{day:%a %d}**")
            slots = db.free_slots(doctor["id"], day) if day >= db.now().date() else []
            if not slots:
                st.caption("No free times")
                continue
            with st.expander(f"{len(slots)} free"):
                for slot in slots:
                    if st.button(f"{slot:%H:%M}", key=f"{key}_{slot.isoformat()}", width="stretch"):
                        st.session_state[f"{key}_slot"] = (doctor["id"], slot)
                        st.rerun()


def manage_appointments(user, patient_id=None, key="manage"):
    rows = [a for a in db.list_appointments(user["id"], start=db.now().date(), patient_id=patient_id)
            if a["status"] == "booked" and a["start_at"] > db.now()]
    appt = pick("Upcoming appointment", rows,
                lambda a: f"#{a['id']} · {fmt(a['start_at'])} · {a['patient']} with {a['doctor']}",
                f"{key}_pick")
    if not appt:
        st.info("No upcoming appointments.")
        return
    left, right = st.columns(2)
    with left, st.container(border=True):
        st.markdown("**Reschedule**")
        day = st.date_input("New date", value=appt["start_at"].date(), min_value=db.now().date(),
                            key=f"{key}_day")
        slots = db.free_slots(appt["doctor_id"], day)
        slot = st.selectbox("New time", slots, format_func=lambda x: f"{x:%H:%M}", key=f"{key}_time")
        if st.button("Move appointment", key=f"{key}_move", disabled=not slots):
            act(db.reschedule_appointment, user["id"], appt["id"], slot, ok="Appointment moved.")
    with right, st.container(border=True):
        st.markdown("**Cancel**")
        sure = st.checkbox("Yes, cancel this appointment", key=f"{key}_sure_{appt['id']}")
        if st.button("Cancel appointment", key=f"{key}_cancel", disabled=not sure):
            act(db.cancel_appointment, user["id"], appt["id"], ok="Appointment cancelled.")


# ------------------------------------------------------------------ shared pages
def records_view(rows):
    if not rows:
        st.info("No records yet.")
    for r in rows:
        label = r["kind"].replace("_", " ").title()
        state = "" if r["released"] else " · not yet released to patient"
        with st.expander(f"{label} · {plain(r['title'])} · {r['created_at']:%d %b %Y}{state}"):
            st.caption(f"By {plain(r['author'])}")
            st.markdown(plain(r["body"]).replace("\n", "  \n"))
            if r["file"]:
                st.download_button("Download attachment", r["file"], r["file_name"],
                                   key=f"file_{r['id']}")


def billing_page(user):
    hero("Billing", "Invoices and payments")
    rows = db.list_invoices(user["id"])
    s = AGENTS["billing"].summary(user["id"])
    cards([("Billed", money(s["total"])), ("Paid", money(s["paid"])), ("Outstanding", money(s["due"]))])
    table(rows, {"id": "Invoice", "created_at": "Date", "patient": "Patient",
                 "description": "Service", "amount": "Amount", "paid": "Paid",
                 "balance": "Balance", "status": "Status"})
    inv = pick("Invoice to download", rows, lambda i: f"#{i['id']} · {i['patient']} · {money(i['amount'])}",
               "inv_dl")
    if inv:
        st.download_button("Download invoice", AGENTS["billing"].invoice_text(inv),
                           f"invoice_{inv['id']}.txt")
    if user["role"] == "patient":
        st.caption("Online card payment is not connected. Please pay at reception.")
        return
    new, pay = st.columns(2)
    with new, st.container(border=True):
        st.markdown("**New invoice**")
        patients = db.search_patients(user["id"])
        p = pick("Patient", patients, lambda x: f"{x['full_name']} (#{x['id']})", "bill_patient")
        desc = st.text_input("Service", "Consultation")
        amount = st.number_input("Amount", min_value=0, step=100, value=2000)
        if st.button("Create invoice", disabled=not p):
            act(db.create_invoice, user["id"], p["id"], desc, int(amount), ok="Invoice created.")
    with pay, st.container(border=True):
        st.markdown("**Record payment**")
        open_inv = pick("Open invoice", [r for r in rows if r["balance"] > 0],
                        lambda i: f"#{i['id']} · {i['patient']} · due {money(i['balance'])}", "pay_inv")
        if open_inv:
            value = st.number_input("Payment", min_value=1, max_value=open_inv["balance"],
                                    value=open_inv["balance"], key=f"pay_amt_{open_inv['id']}")
            method = st.selectbox("Method", ["cash", "card", "bank", "mobile wallet"])
            if st.button("Record payment"):
                act(db.record_payment, user["id"], open_inv["id"], int(value), method,
                    ok="Payment recorded.")
        else:
            st.info("Nothing outstanding.")


def handoff_queue(user):
    rows = db.list_handoffs(user["id"])
    if not rows:
        st.success("No open requests.")
    for h in rows:
        flag = "🔴 URGENT" if h["urgency"] == "urgent" else "🟦"
        with st.expander(f"{flag} #{h['id']} · {plain(h['name'])} · {h['created_at']:%d %b %H:%M}",
                         expanded=h["urgency"] == "urgent"):
            st.markdown(plain(h["message"]))
            st.caption(f"Contact: {h['contact'] or 'not given'}")
            answer = st.text_area("Reply (visible to the patient)", key=f"h_{h['id']}")
            if st.button("Mark resolved", key=f"hb_{h['id']}"):
                act(db.resolve_handoff, user["id"], h["id"], answer, ok="Request resolved.")


def notifications_page(user):
    hero("Notifications", "Reminders and doctor-approved follow-ups")
    if user["role"] != "patient":
        if st.button("Run reminder cycle now", type="primary"):
            try:
                r = AGENTS["followup"].cycle()
                flash(f"Queued {r['queued']}, sent {r['sent']}, simulated {r['simulated']}, "
                      f"failed attempts {r['failed']}.")
            except db.ClinicError as exc:
                st.error(str(exc))
        if not db.setting("N8N_WEBHOOK_URL"):
            st.warning("Simulation mode: no n8n webhook is set, so nothing is actually sent.")
    table(db.list_notifications(user["id"]),
          {"created_at": "Created", "recipient": "Recipient", "channel": "Channel",
           "kind": "Type", "status": "Status", "message": "Message"})


def documents_page(user):
    hero("Approved knowledge", "The assistant may only quote documents a doctor has approved")
    for d in db.list_documents(approved_only=False):
        mark = "✅ approved" if d["approved_by"] else "⏳ waiting for a doctor"
        with st.expander(f"{d['title']} · {d['language']} · {d['category']} · {mark}"):
            st.markdown(plain(d["content"]))
            if user["role"] == "doctor":
                label = "Withdraw approval" if d["approved_by"] else "Approve"
                if st.button(label, key=f"doc_{d['id']}"):
                    act(db.set_document_approval, user["id"], d["id"], not d["approved_by"])
    with st.form("new_doc", clear_on_submit=True):
        st.markdown("**Add a draft**")
        title = st.text_input("Title")
        a, b = st.columns(2)
        language = a.selectbox("Language", ["en", "ur"])
        category = b.selectbox("Category", ["clinic", "health"])
        content = st.text_area("Content")
        if st.form_submit_button("Save draft"):
            act(db.save_document, user["id"], title, language, category, content,
                ok="Draft saved. A doctor must approve it.")


def availability_editor(user, doctor_id):
    current = {a["weekday"]: a for a in db.get_availability(doctor_id)}
    day = st.selectbox("Weekday", range(7), format_func=lambda i: WEEKDAYS[i], key="av_day")
    now_row = current.get(day)
    to_time = lambda m: time(m // 60, m % 60)  # noqa: E731
    is_open = st.checkbox("Open", value=bool(now_row), key=f"av_open_{day}_{doctor_id}")
    a, b = st.columns(2)
    start = a.time_input("From", to_time(now_row["start_min"]) if now_row else time(9),
                         key=f"av_s_{day}_{doctor_id}")
    end = b.time_input("To", to_time(now_row["end_min"]) if now_row else time(17),
                       key=f"av_e_{day}_{doctor_id}")
    if st.button("Save hours"):
        act(db.set_availability, user["id"], doctor_id, day,
            start if is_open else None, end if is_open else None)
    table([{"d": WEEKDAYS[k], "f": f"{to_time(v['start_min']):%H:%M}",
            "t": f"{to_time(v['end_min']):%H:%M}"} for k, v in sorted(current.items())],
          {"d": "Day", "f": "From", "t": "To"}, empty="No working hours set.")
    off = st.date_input("Add a leave day", value=None, min_value=db.now().date())
    if st.button("Save leave", disabled=off is None):
        act(db.add_time_off, user["id"], doctor_id, off, ok="Leave saved.")


def today_list(user):
    rows = [a for a in db.list_appointments(user["id"], db.now().date(), db.now().date())
            if a["status"] != "rescheduled"]
    cards([("Today", len(rows)), ("Waiting", sum(a["status"] == "booked" for a in rows)),
           ("Completed", sum(a["status"] == "completed" for a in rows))])
    cols = {"start_at": "Time", "patient": "Patient", "doctor": "Doctor", "status": "Status"}
    if user["role"] == "doctor":
        cols["reason"] = "Reason"
    table(rows, cols, empty="No appointments today.")
    appt = pick("Update attendance", [a for a in rows if a["status"] == "booked"],
                lambda a: f"{a['start_at']:%H:%M} · {a['patient']}", "attend")
    if appt:
        a, b = st.columns(2)
        if a.button("Mark completed", width="stretch"):
            act(db.mark_appointment, user["id"], appt["id"], "completed")
        if b.button("Mark no-show", width="stretch"):
            act(db.mark_appointment, user["id"], appt["id"], "no_show")


# ------------------------------------------------------------------ patient pages
def p_home(user):
    hero(f"Welcome, {user['name']}", "Your care at a glance")
    upcoming = [a for a in db.list_appointments(user["id"])
                if a["status"] == "booked" and a["start_at"] > db.now()]
    cards([("Next visit", fmt(upcoming[0]["start_at"]) if upcoming else "None booked"),
           ("Upcoming", len(upcoming)),
           ("Records", len(db.list_records(user["id"], user["id"]))),
           ("Balance due", money(AGENTS["billing"].summary(user["id"])["due"]))])
    table(upcoming, {"start_at": "When", "doctor": "Doctor", "reason": "Reason"},
          empty="You have no upcoming appointments. Open Appointments to book one.")
    st.markdown("#### Our doctors")
    for col, d in zip(st.columns(3), db.list_doctors()[:3]):
        with col, st.container(border=True):
            st.markdown(f"**{plain(d['full_name'])}**")
            st.caption(f"{d['specialty']} · {money(d['fee'])}")
            st.markdown(plain(d["bio"]))


def p_appointments(user):
    hero("Appointments", "Pick a free time, or change an existing booking")
    book, manage = st.tabs(["📅 Book", "✏️ Reschedule or cancel"])
    with book:
        slot_calendar(user, user["id"], "pbook")
    with manage:
        manage_appointments(user, key="pmanage")


def p_records(user):
    hero("Medical records", "Visible only to you and your treating doctors")
    records_view(db.list_records(user["id"], user["id"]))


def p_messages(user):
    hero("Staff replies", "Requests you passed to our team")
    for h in db.list_handoffs(user["id"]):
        with st.container(border=True):
            st.caption(f"#{h['id']} · {h['created_at']:%d %b %H:%M} · {h['status']}")
            st.markdown(plain(h["message"]))
            if h["reply"]:
                st.success(plain(h["reply"]))
    notifications_page(user)


def p_profile(user):
    hero("Profile & consent", "You decide how your information is used")
    p = db.get_patient(user["id"], user["id"])
    with st.form("profile"):
        st.text_input("Email", p["email"], disabled=True)
        phone = st.text_input("Phone", p["phone"])
        address = st.text_input("Address", p["address"])
        emergency = st.text_input("Emergency contact", p["emergency_contact"])
        language = st.selectbox("Preferred language", ["en", "ur"], index=0 if p["language"] == "en" else 1)
        if st.form_submit_button("Save profile"):
            act(db.update_own_profile, user["id"], phone, address, emergency, language)
    st.markdown("#### Consent")
    current = db.get_consents(user["id"])
    labels = {"ai_chat": "Allow an external AI service to help word chat replies",
              "email": "Email reminders", "sms": "SMS reminders", "whatsapp": "WhatsApp reminders"}
    for kind, label in labels.items():
        value = st.toggle(label, value=current[kind], key=f"consent_{kind}")
        if value != current[kind]:
            act(db.set_consent, user["id"], kind, value, ok="Consent updated.")
    if st.button("Request a copy or deletion of my data"):
        act(db.create_handoff, user["id"], "Data access / deletion request", ok="Request sent to staff.")


# ------------------------------------------------------------------ staff pages
def r_dashboard(user):
    hero("Reception desk", "Today's schedule and requests that need a person")
    waiting = db.list_handoffs(user["id"])
    urgent = sum(h["urgency"] == "urgent" for h in waiting)
    if urgent:
        st.error(f"{urgent} URGENT request(s) need attention now.")
    today_list(user)
    st.markdown("#### Human handoff queue")
    handoff_queue(user)


def r_calendar(user):
    hero("Appointment calendar", "All doctors")
    view, book, manage = st.tabs(["🗓️ Week", "➕ Book for a patient", "✏️ Change"])
    with view:
        schedule_calendar(user)
    with book:
        query = st.text_input("Search patient by name")
        p = pick("Patient", db.search_patients(user["id"], query),
                 lambda x: f"{x['full_name']} (#{x['id']})", "rbook_patient")
        if p:
            slot_calendar(user, p["id"], "rbook")
    with manage:
        manage_appointments(user, key="rmanage")


def d_dashboard(user):
    hero(user["name"], "Your clinic day")
    today_list(user)
    st.markdown("#### Week")
    schedule_calendar(user)


def d_patients(user):
    hero("Patients & records", "Only patients who have an appointment with you")
    p = pick("Patient", db.search_patients(user["id"]), lambda x: f"{x['full_name']} (#{x['id']})",
             "d_patient")
    if not p:
        st.info("No patients yet.")
        return
    info = db.get_patient(user["id"], p["id"])
    cards([("Date of birth", info["dob"] or "—"), ("Gender", info["gender"] or "—"),
           ("Phone", info["phone"] or "—")])
    history, add = st.tabs(["History", "Add record"])
    with history:
        table(db.list_appointments(user["id"], patient_id=p["id"]),
              {"start_at": "Visit", "status": "Status", "reason": "Reason"})
        rows = db.list_records(user["id"], p["id"])
        records_view(rows)
        hidden = pick("Release to patient", [r for r in rows if not r["released"] and r["author"] == user["name"]],
                      lambda r: f"#{r['id']} {r['title']}", "release")
        if hidden and st.button("Release"):
            act(db.release_record, user["id"], hidden["id"], ok="Released.")
    with add:
        with st.form(f"record_{p['id']}", clear_on_submit=True):
            kind = st.selectbox("Type", db.RECORD_KINDS, format_func=lambda k: k.replace("_", " ").title())
            title = st.text_input("Title")
            body = st.text_area("Details")
            upload = st.file_uploader("Attachment (PDF or image, max 5 MB)",
                                      type=["pdf", "png", "jpg", "jpeg"])
            released = st.checkbox("Release to patient now")
            if st.form_submit_button("Save record", type="primary"):
                act(db.add_record, user["id"], p["id"], kind, title, body,
                    upload.name if upload else None, upload.getvalue() if upload else None,
                    released, ok="Record saved.")


def d_followups(user):
    hero("Follow-ups", "Nothing is sent until you approve it")
    patients = db.search_patients(user["id"])
    with st.form("followup", clear_on_submit=True):
        p = pick("Patient", patients, lambda x: f"{x['full_name']} (#{x['id']})", "f_patient")
        message = st.text_area("Message (avoid sensitive details: SMS and WhatsApp are not private)",
                               max_chars=500)
        send_on = st.date_input("Send on", db.now().date() + timedelta(days=3), min_value=db.now().date())
        if st.form_submit_button("Save draft") and p:
            act(db.create_followup, user["id"], p["id"], message, send_on, ok="Draft saved.")
    for f in db.list_followups(user["id"]):
        with st.container(border=True):
            st.markdown(f"**{plain(f['patient'])}** · {f['send_on']:%d %b} · `{f['status']}`")
            st.markdown(plain(f["message"]))
            a, b = st.columns(2)
            if f["status"] == "draft" and a.button("Approve", key=f"fa_{f['id']}"):
                act(db.set_followup_status, user["id"], f["id"], "approved", ok="Approved.")
            if f["status"] in ("draft", "approved") and b.button("Cancel", key=f"fc_{f['id']}"):
                act(db.set_followup_status, user["id"], f["id"], "cancelled", ok="Cancelled.")


def d_availability(user):
    hero("Availability", "Working hours and leave")
    availability_editor(user, user["id"])


def style(fig):
    fig.update_layout(plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                      margin=dict(l=10, r=10, t=50, b=10), legend_title_text="")
    return fig


def a_analytics(user):
    hero("Clinic analytics", "Aggregated figures only, no patient identities")
    days = st.segmented_control("Period (days)", [7, 30, 90], default=30) or 30
    a = db.analytics(user["id"], days)
    cards([("Patients", a["patients"]), ("Completed visits", a["visits"]),
           ("Upcoming", a["upcoming"]), ("No-show rate", f"{a['no_show_rate']:.0%}"),
           ("Collected", money(a["revenue"])), ("Outstanding", money(a["outstanding"]))])
    appts, pays = pd.DataFrame(a["appointments"]), pd.DataFrame(a["payments"])
    left, right = st.columns(2)
    if not appts.empty:
        daily = appts.groupby(["date", "status"]).size().reset_index(name="count")
        left.plotly_chart(style(px.bar(daily, x="date", y="count", color="status", title="Appointments per day",
                                       color_discrete_map=STATUS_COLORS)), width="stretch")
        by_doc = appts.groupby("doctor").size().reset_index(name="appointments")
        right.plotly_chart(style(px.bar(by_doc, x="appointments", y="doctor", orientation="h",
                                        title="Appointments by doctor",
                                        color_discrete_sequence=[BLUE])), width="stretch")
    if not pays.empty:
        revenue = pays.groupby("date")["amount"].sum().reset_index()
        left.plotly_chart(style(px.area(revenue, x="date", y="amount", title="Payments collected",
                                        color_discrete_sequence=[GREEN])), width="stretch")
        methods = pays.groupby("method")["amount"].sum().reset_index()
        right.plotly_chart(style(px.pie(methods, names="method", values="amount", hole=.55,
                                        title="Payment methods",
                                        color_discrete_sequence=[BLUE, GREEN, "#5AB0E8", "#8FD6BD"])),
                           width="stretch")
    report = AGENTS["analytics"].report(user["id"], days)
    st.markdown(report)
    st.download_button("Download report", report, f"clinic_report_{days}d.md")


def a_staff(user):
    hero("Staff & doctors", "Accounts, profiles and hours")
    staff = db.list_staff(user["id"])
    table(staff, {"id": "ID", "full_name": "Name", "role": "Role", "active": "Active"})
    add, hours, access = st.tabs(["Add staff", "Doctor hours", "Enable / disable"])
    with add:
        with st.form("staff", clear_on_submit=True):
            role = st.selectbox("Role", ["doctor", "receptionist", "admin"])
            name = st.text_input("Full name")
            email = st.text_input("Email")
            password = st.text_input("Temporary password", type="password")
            st.caption("The next three fields apply to doctors only.")
            specialty = st.text_input("Specialty", "General Medicine")
            fee = st.number_input("Consultation fee", min_value=0, value=2000, step=100)
            bio = st.text_area("Short profile")
            if st.form_submit_button("Create account"):
                act(db.create_staff, user["id"], email, password, role, name, specialty=specialty,
                    fee=fee, bio=bio, ok="Account created.")
    with hours:
        doctor = pick("Doctor", db.list_doctors(), lambda d: d["full_name"], "a_doc")
        if doctor:
            availability_editor(user, doctor["id"])
    with access:
        who = pick("Account", [s for s in staff if s["id"] != user["id"]],
                   lambda s: f"{s['full_name']} ({s['role']})", "a_access")
        if who and st.button("Disable" if who["active"] else "Enable"):
            act(db.set_user_active, user["id"], who["id"], not who["active"])


def a_requests(user):
    hero("Human handoff", "Requests that need a person")
    handoff_queue(user)


def a_audit(user):
    hero("Audit log", "Who did what, and when")
    if st.button("Verify log integrity"):
        if db.verify_audit_chain(user["id"]):
            st.success("Hash chain is intact.")
        else:
            st.error("Integrity check FAILED. Investigate immediately.")
    table(db.read_audit(user["id"]), {"id": "#", "created_at": "Time", "actor_id": "User ID",
                                      "action": "Action", "target": "Target"})


# ------------------------------------------------------------------ sign in
def sign_in(user: dict):
    st.session_state.clear()  # never carry one person's chat into another's session
    st.session_state["user"] = user
    st.session_state["last_seen"] = monotonic()
    st.rerun()


def public_page():
    hero(db.setting("CLINIC_NAME", "AI Smart Clinic"),
         "Book visits, get clinic information and manage your care, in English or اردو")
    login, register, assistant = st.tabs(["🔐 Sign in", "📝 Register", "💬 Ask the receptionist"])
    with login:
        with st.form("login"):
            email = st.text_input("Email")
            password = st.text_input("Password", type="password")
            if st.form_submit_button("Sign in", type="primary"):
                user = db.authenticate(email, password)
                if user:
                    sign_in(user)
                st.error("Sign-in failed. After 5 wrong attempts an account locks for 15 minutes.")
        if db.demo_mode():
            st.info("**Demo accounts** (fictional) · password `DemoPass123!`\n\n"
                    "`patient1@example.test` · `reception@example.test` · "
                    "`dr.ayesha@example.test` · `admin@example.test`")
    with register:
        with st.form("register"):
            name = st.text_input("Full name")
            email = st.text_input("Email ")
            password = st.text_input("Password (10+ characters, letters and numbers)", type="password")
            a, b = st.columns(2)
            phone = a.text_input("Mobile number")
            dob = b.date_input("Date of birth", value=None, min_value=date(1900, 1, 1),
                               max_value=db.now().date())
            gender = a.selectbox("Gender", ["Female", "Male", "Other", "Prefer not to say"])
            language = b.selectbox("Language", ["en", "ur"])
            address = st.text_input("Address")
            emergency = st.text_input("Emergency contact")
            st.markdown("**Consent**")
            consent = {
                "data_processing": st.checkbox("I agree that the clinic stores my information to "
                                               "provide care (required)."),
                "ai_chat": st.checkbox("An external AI service may help word chat replies."),
                "email": st.checkbox("Send me email reminders."),
                "sms": st.checkbox("Send me SMS reminders."),
                "whatsapp": st.checkbox("Send me WhatsApp reminders."),
            }
            if st.form_submit_button("Create account", type="primary"):
                try:
                    db.register_patient(email, password, name, phone, str(dob or ""), gender,
                                        address, emergency, language, consent,
                                        is_demo=db.demo_mode())
                except db.ClinicError as exc:
                    st.error(str(exc))
                else:
                    sign_in(db.authenticate(email, password))
    with assistant:
        chat(None)


def assistant_page(user):
    hero("AI assistant", "Eight specialised agents with a safety guard")
    chat(user)


PAGES = {
    "patient": {"🏠 Home": p_home, "💬 AI assistant": assistant_page, "📅 Appointments": p_appointments,
                "📁 Medical records": p_records, "🧾 Billing": billing_page,
                "✉️ Messages": p_messages, "🔒 Profile & consent": p_profile},
    "receptionist": {"🛎️ Dashboard": r_dashboard, "📅 Calendar": r_calendar, "🧾 Billing": billing_page,
                     "🔔 Notifications": notifications_page},
    "doctor": {"🩺 Dashboard": d_dashboard, "📁 Patients & records": d_patients,
               "🔁 Follow-ups": d_followups, "🕘 Availability": d_availability,
               "📚 Approved knowledge": documents_page},
    "admin": {"📊 Analytics": a_analytics, "👥 Staff & doctors": a_staff, "🧾 Billing": billing_page,
              "🙋 Handoffs": a_requests, "🔔 Notifications": notifications_page,
              "📚 Approved knowledge": documents_page, "🛡️ Audit log": a_audit},
}


def main():
    st.markdown(CSS, unsafe_allow_html=True)
    try:
        start_database()
    except Exception as exc:
        st.error(f"Setup problem: {exc}" if isinstance(exc, (RuntimeError, db.ClinicError))
                 else "Could not start. Check DATABASE_URL and ENCRYPTION_KEY, then see the logs.")
        st.stop()
    if db.demo_mode():
        st.warning("🧪 DEMO MODE: all people and records are fictional. Never enter real patient data.")
    if message := st.session_state.pop("flash", None):
        st.success(message)

    user = st.session_state.get("user")
    if user and (monotonic() - st.session_state.get("last_seen", 0) > IDLE_SECONDS
                 or not db.is_active(user["id"])):
        st.session_state.clear()
        user = None
        st.info("You were signed out. Please sign in again.")
    if not user:
        public_page()
        return
    st.session_state["last_seen"] = monotonic()
    with st.sidebar:
        st.markdown("## 🩺 Smart Clinic")
        st.caption(f"{plain(user['name'])} · {user['role']}")
        page = st.radio("Menu", list(PAGES[user["role"]]), label_visibility="collapsed")
        if st.button("Sign out", width="stretch"):
            db.audit(user["id"], "logout")
            st.session_state.clear()
            st.rerun()
        st.caption(f"Emergency: {db.setting('EMERGENCY_NUMBER', '1122')}")
    try:
        PAGES[user["role"]][page](user)
    except db.ClinicError as exc:
        st.error(str(exc))


main()
