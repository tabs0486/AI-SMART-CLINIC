# AI Smart Clinic Management Agent

A bilingual (English / Urdu) clinic assistant: Streamlit UI, Python backend, LangGraph agents,
Groq or any OpenAI-compatible model, PostgreSQL, FAISS and n8n.

> **Status: tested prototype, not a certified medical system.** Use fictional data until the
> go-live checklist at the end is complete.

## Files
| File | What it does |
|---|---|
| `app.py` | Screens for visitor, patient, receptionist, doctor, admin |
| `agents.py` | The 8 agents, safety checks, FAISS search, LLM client |
| `workflow.py` | LangGraph: safety first, then routing |
| `database.py` | Tables, encryption, login, role permissions, audit log, notifications |
| `prompts.py` | LLM prompts, English/Urdu wording, safety keyword lists |
| `sample_data.py` | **Fictional** test data, only with `DEMO_MODE=true` |
| `jobs.py` | Reminder worker |
| `automation/n8n_notifications.json` | n8n workflow: email, SMS, WhatsApp |
| `tests/` | Automated tests |

## How a message flows
```
message -> Safety check --emergency/crisis--> fixed message + urgent staff alert
                        --diagnosis/dose---> refuse + offer staff
                        --otherwise--------> Router -> one of 8 agents, or human handoff
```
The LLM only chooses an agent and rewords doctor-approved text. It cannot read medical records or
change data. Bookings and cancellations need a button click.

## Who can see what
| | Patient | Receptionist | Doctor | Admin |
|---|---|---|---|---|
| Medical records | own, released | no | patients with an appointment | no |
| Demographics | own | yes | own patients | no |
| Appointments | own | all (no visit reason) | own | totals only |
| Billing | own | yes | no | yes |
| Audit log, staff accounts | no | no | no | yes |

## Part A: Run the demo on your computer
1. Install **Python 3.12 or newer** from python.org (on Windows tick "Add Python to PATH").
2. Unzip the project, open a terminal in the `ai-clinic` folder, then:
   ```bash
   python -m venv .venv
   # Windows:   .venv\Scripts\activate
   # Mac/Linux: source .venv/bin/activate
   pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` (Windows: `copy .env.example .env`; others: `cp .env.example .env`).
4. Start: `streamlit run app.py`, then open http://localhost:8501.
5. Sign in with a demo account, password `DemoPass123!`:
   `patient1@example.test`, `reception@example.test`, `dr.ayesha@example.test`, `admin@example.test`.

To reset the demo, stop the app and delete `clinic_demo.db`.

**Things to try:** book through the chat; switch to اردو; type "I have chest pain" and then check the
receptionist queue; ask "which medicine should I take"; as the doctor approve a follow-up; as the
admin run "Run reminder cycle now" and "Verify log integrity".

## Part B: Turn on the AI model (optional)
1. Create a key at console.groq.com.
2. In `.env` set `GROQ_API_KEY=...` and restart.
3. Model names change often. If AI replies stop being reworded, check Groq's models and
   deprecations pages and update `LLM_MODEL`. The app keeps working without the model.

For another OpenAI-compatible provider set `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`.
External AI is used only for signed-in users, and for patients only with their consent. Identifier
removal is best-effort, so review your provider's data terms before using real data.

## Part C: PostgreSQL
1. Create a database (local PostgreSQL, or a managed service in a region your legal adviser accepts).
2. Generate the encryption key **once**:
   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
3. In `.env`:
   ```
   DEMO_MODE=false
   DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/clinic?sslmode=require
   ENCRYPTION_KEY=<the key>
   ADMIN_EMAIL=you@yourclinic.example
   ADMIN_PASSWORD=<10+ characters with letters and numbers>
   ```
4. Use a new, empty database, never the demo one. Tables are created on first start.
5. Sign in as admin, add doctors and reception, set doctor hours, then add clinic and health
   documents. **A doctor must approve each one** before the assistant can quote it.
6. Remove `ADMIN_PASSWORD` from the settings afterwards.

**If you lose `ENCRYPTION_KEY`, encrypted data cannot be recovered.** Store a backup apart from the
database backups. This version has no key rotation tool and no schema migrations (add Alembic
before changing tables on a live database).

## Part D: Notifications with n8n
1. In n8n choose **Import from file** and select `automation/n8n_notifications.json`.
2. Webhook node: create a *Header Auth* credential, name `X-Clinic-Token`, value = a long random
   secret.
3. Add your SMTP credential to *Send email* and Twilio credentials to the SMS and WhatsApp nodes.
   Replace the placeholder sender addresses and numbers. WhatsApp business messages usually need
   pre-approved templates.
4. Activate, then in the app set `N8N_WEBHOOK_URL` (the https production URL) and
   `N8N_WEBHOOK_SECRET` (the same secret).
5. Schedule `python jobs.py` every 15 minutes: cron, Task Scheduler, or the included GitHub Actions
   workflow (add the four secrets and the repository variable `ENABLE_REMINDERS=true`).

Phone numbers must be in international format (+92...). Demo accounts are never contacted.
"Sent" means n8n accepted the message, not that it was delivered. Test the imported workflow in your
n8n version: it has not been run against a live n8n server.

## Part E: Deploy
**Streamlit Community Cloud (demo only is recommended)**
1. Push the folder to GitHub. `.gitignore` excludes `.env`, keys and databases.
2. At share.streamlit.io create an app with main file `app.py`.
3. Under Advanced settings choose Python 3.12 or newer and paste values from
   `.streamlit/secrets.toml.example`.

**Real patient data:** use infrastructure you control, with a signed data-processing agreement,
HTTPS, private networking to PostgreSQL, encrypted backups, secrets in a secret manager and
restricted server access. For example, run `streamlit run app.py --server.address 127.0.0.1` behind
Nginx or Caddy with TLS and rate limiting.

## Tests
```bash
pip install -r requirements-dev.txt
pytest -q
```

## Known limits
- No multi-factor sign-in, password reset, password change or email verification.
- No online payment gateway: payments are recorded by staff. Invoices download as text.
- Patients register themselves; there is no walk-in registration screen.
- Data copy/deletion requests go to staff and are handled manually.
- The chatbot and fixed replies are bilingual; menus and staff screens are English.
- FAISS search matches shared words, not meaning. Add each document in both languages.
- Safety detection is keyword based and **will miss some phrasings**.
- Login lockout and chat limits are basic; add network-level rate limiting.
- Names and some operational fields (invoice descriptions, document text) are not field-encrypted.
  Use disk encryption too.

## Go-live checklist
- [ ] Legal review of the privacy rules that apply to you (HIPAA, GDPR or local law). In Pakistan,
      check the current status of the Personal Data Protection Bill, still a draft when this was built,
      plus PECA and provincial healthcare rules.
- [ ] Privacy notice and consent wording approved
- [ ] A clinician reviews safety keywords, emergency wording and every health document
- [ ] A native speaker reviews the Urdu
- [ ] Confirm the emergency number and set `CLINIC_PHONE`
- [ ] Independent security test, including MFA for staff
- [ ] Staff assigned to watch the urgent queue (it does not page anyone by itself)
- [ ] Backup and restore tried; breach response plan written
- [ ] Retention and deletion policy agreed
