"""FICTIONAL TEST DATA. Never mix with real patient records.

Safeguards:
  * runs only when DEMO_MODE=true;
  * refuses to run on a database that already holds non-demo accounts;
  * every account is flagged is_demo, uses the reserved @example.test domain,
    and is never sent a real notification.

Run:  python sample_data.py
"""
from __future__ import annotations

import random
from datetime import datetime, time, timedelta

from sqlalchemy import insert, select, update

import database as db

DEMO_PASSWORD = "DemoPass123!"  # public on purpose: demo accounts only

DOCUMENTS = [
    ("clinic", "en", "Clinic hours and location",
     "The clinic is open Monday to Saturday, 9:00 AM to 5:00 PM. Closed on Sunday. "
     "Address: 12 Sample Road, Demo Town, Lahore. Phone: 000-0000000."),
    ("clinic", "ur", "کلینک کے اوقات اور پتہ",
     "کلینک پیر سے ہفتہ صبح 9 بجے سے شام 5 بجے تک کھلا ہے۔ اتوار کو بند رہتا ہے۔ "
     "پتہ: 12 سیمپل روڈ، ڈیمو ٹاؤن، لاہور۔ فون: 000-0000000۔"),
    ("clinic", "en", "Registration and first visit procedure",
     "Before your first visit, register online and book an appointment. Arrive 15 minutes early. "
     "Bring your ID card, previous prescriptions, test reports and a list of current medicines."),
    ("clinic", "ur", "رجسٹریشن اور پہلی ملاقات کا طریقہ کار",
     "پہلی ملاقات سے پہلے آن لائن رجسٹریشن کریں اور اپائنٹمنٹ بک کریں۔ 15 منٹ پہلے پہنچیں۔ "
     "اپنا شناختی کارڈ، پرانے نسخے، ٹیسٹ رپورٹس اور موجودہ دواؤں کی فہرست ساتھ لائیں۔"),
    ("clinic", "en", "Cancellation and payment policy",
     "Please cancel or reschedule at least 4 hours before your appointment. "
     "Payment is accepted by cash, card, bank transfer or mobile wallet at reception."),
    ("clinic", "ur", "منسوخی اور ادائیگی کی پالیسی",
     "اپائنٹمنٹ منسوخ یا تبدیل کرنے کے لیے کم از کم 4 گھنٹے پہلے اطلاع دیں۔ "
     "ادائیگی ریسپشن پر نقد، کارڈ، بینک ٹرانسفر یا موبائل والٹ سے کی جا سکتی ہے۔"),
    ("health", "en", "Fever: general information",
     "Fever is a raised body temperature, often caused by an infection. Rest and drink plenty of "
     "fluids. See a doctor if fever lasts more than two or three days, is very high, or comes with "
     "rash, stiff neck, confusion or trouble breathing. Babies with fever need prompt medical care."),
    ("health", "ur", "بخار: عمومی معلومات",
     "بخار جسم کے درجہ حرارت کا بڑھ جانا ہے جو اکثر انفیکشن کی وجہ سے ہوتا ہے۔ آرام کریں اور پانی "
     "زیادہ پئیں۔ اگر بخار دو تین دن سے زیادہ رہے، بہت تیز ہو، یا خارش، گردن میں اکڑاؤ، الجھن یا سانس "
     "میں دشواری ہو تو ڈاکٹر سے ملیں۔ شیر خوار بچوں کے بخار میں فوری طبی امداد ضروری ہے۔"),
    ("health", "en", "Dengue prevention",
     "Dengue is spread by mosquitoes. Remove standing water, use mosquito nets and repellent, and "
     "wear long sleeves. See a doctor quickly if you have fever with severe headache, body pain, "
     "bleeding gums or severe stomach pain."),
    ("health", "ur", "ڈینگی سے بچاؤ",
     "ڈینگی مچھروں سے پھیلتا ہے۔ کھڑا پانی ختم کریں، مچھر دانی اور مچھر بھگانے والا لوشن استعمال کریں "
     "اور پوری آستین کے کپڑے پہنیں۔ بخار کے ساتھ شدید سر درد، جسم درد، مسوڑھوں سے خون یا پیٹ میں شدید "
     "درد ہو تو فوراً ڈاکٹر سے ملیں۔"),
    ("health", "en", "Healthy blood pressure habits",
     "Have your blood pressure checked regularly. Reduce salt, stay active, avoid tobacco and keep "
     "a healthy weight. Do not stop or change prescribed medicines without speaking to your doctor."),
    ("health", "ur", "بلڈ پریشر کے لیے صحت مند عادات",
     "بلڈ پریشر باقاعدگی سے چیک کروائیں۔ نمک کم کریں، متحرک رہیں، تمباکو سے پرہیز کریں اور وزن مناسب "
     "رکھیں۔ ڈاکٹر سے مشورے کے بغیر تجویز کردہ دوا بند یا تبدیل نہ کریں۔"),
]


def seed(force_check: bool = True) -> bool:
    """Return True if data was created, False if demo data already exists."""
    if not db.demo_mode():
        raise RuntimeError("Refusing to seed: set DEMO_MODE=true first.")
    engine = db.init_db()
    with engine.connect() as c:
        if c.execute(select(db.users.c.id).where(db.users.c.is_demo.is_(False))).first():
            raise RuntimeError("Refusing to seed: this database has non-demo accounts.")
        if c.execute(select(db.users.c.id).limit(1)).first():
            return False

    rng = random.Random(7)
    with engine.begin() as c:
        def user(email, role, name):
            return db._create_user(c, email, DEMO_PASSWORD, role, name, "0300-0000000", True)

        user("admin@example.test", "admin", "Demo Admin")
        reception = user("reception@example.test", "receptionist", "Demo Receptionist")
        docs = []
        for email, name, spec, fee, days, bio in [
            ("dr.ayesha@example.test", "Dr. Ayesha Demo", "General Medicine", 2000, range(0, 6),
             "Family physician (fictional profile)."),
            ("dr.bilal@example.test", "Dr. Bilal Demo", "Paediatrics", 2500, (0, 2, 4, 5),
             "Child health (fictional profile)."),
            ("dr.sana@example.test", "Dr. Sana Demo", "Dermatology", 3000, (1, 3, 5),
             "Skin clinic (fictional profile)."),
        ]:
            uid = user(email, "doctor", name)
            c.execute(insert(db.doctors).values(user_id=uid, specialty=spec, fee=fee, bio=bio,
                                                slot_minutes=20))
            for d in days:
                c.execute(insert(db.availability).values(doctor_id=uid, weekday=d,
                                                         start_min=9 * 60, end_min=17 * 60))
            docs.append((uid, fee, set(days)))

    patient_ids = []
    names = ["Ali Testcase", "Fatima Sample", "Hamza Mock", "Zainab Fictional", "Usman Dummy",
             "Maryam Example", "Saad Placeholder", "Hira Trial"]
    for i, name in enumerate(names):
        patient_ids.append(db.register_patient(
            f"patient{i + 1}@example.test", DEMO_PASSWORD, name, "0300-0000000",
            f"19{70 + i * 3}-01-15", rng.choice(["Female", "Male"]), "Fictional address",
            "0300-1111111", "en", {k: True for k in db.CONSENT_TYPES}, is_demo=True))

    today = db.now().date()
    with engine.begin() as c:
        used = set()

        def appt(patient, doc, when, status):
            if (doc, when) in used or (patient, "p", when) in used:
                return None
            used.update({(doc, when), (patient, "p", when)})
            return c.execute(insert(db.appointments).values(
                patient_id=patient, doctor_id=doc, start_at=when, status=status,
                reason_enc=db.enc("Sample visit"), created_by=reception,
                created_at=when - timedelta(days=3))).inserted_primary_key[0]

        for offset in range(-45, 8):
            day = today + timedelta(days=offset)
            for _ in range(rng.randint(2, 5)):
                doc, fee, days = rng.choice(docs)
                if day.weekday() not in days or offset == 0:
                    continue
                when = datetime.combine(day, time(9)) + timedelta(minutes=20 * rng.randrange(24))
                status = "booked" if offset > 0 else rng.choices(
                    ["completed", "no_show", "cancelled"], [8, 1, 1])[0]
                patient = rng.choice(patient_ids)
                aid = appt(patient, doc, when, status)
                if aid and status == "completed":
                    paid = rng.random() < 0.85
                    iid = c.execute(insert(db.invoices).values(
                        patient_id=patient, appointment_id=aid, description="Consultation (sample)",
                        amount=fee, status="paid" if paid else "unpaid",
                        created_at=when)).inserted_primary_key[0]
                    if paid:
                        c.execute(insert(db.payments).values(
                            invoice_id=iid, amount=fee,
                            method=rng.choice(["cash", "card", "bank", "mobile wallet"]),
                            recorded_by=reception, created_at=when))
        # guarantee patient1 and Dr. Ayesha have today's work and history to explore
        first_doc = docs[0][0]
        appt(patient_ids[0], first_doc, datetime.combine(today - timedelta(days=10), time(16, 40)),
             "completed")
        for i, hour in enumerate((10, 11, 12)):
            appt(patient_ids[i], first_doc, datetime.combine(today, time(hour)), "booked")

        doctor1 = docs[0][0]
        for kind, title, body, released in [
            ("visit_note", "SAMPLE visit note", "Fictional note for testing only.", True),
            ("prescription", "SAMPLE prescription",
             "Example medicine A. Fictional entry, not medical advice.", True),
            ("lab_report", "SAMPLE blood test", "Fictional result awaiting doctor review.", False),
        ]:
            c.execute(insert(db.records).values(
                patient_id=patient_ids[0], author_id=doctor1, kind=kind, title_enc=db.enc(title),
                body_enc=db.enc(body), released=released, created_at=db.now()))

        for category, lang, title, content in DOCUMENTS:
            c.execute(insert(db.documents).values(
                title=title, language=lang, category=category, content=content,
                approved_by=doctor1, approved_at=db.now(), is_demo=True))
        c.execute(update(db.users).values(is_demo=True))
        db._audit(c, None, "demo.seed")
    return True


if __name__ == "__main__":
    print("Sample data created." if seed() else "Sample data already present.")
