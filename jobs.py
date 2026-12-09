"""Reminder worker: queue due reminders/follow-ups and send them to n8n.

Schedule it every 15 minutes (cron, Windows Task Scheduler or GitHub Actions):
    python jobs.py
"""
import database as db
from agents import AGENTS

if __name__ == "__main__":
    db.init_db()
    print(AGENTS["followup"].cycle())  # counts only: no patient data in logs
