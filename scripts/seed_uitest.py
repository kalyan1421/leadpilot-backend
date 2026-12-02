"""Seed a LOCAL backend with a test org for clicking through the founder UI.

    python scripts/seed_uitest.py            # against http://localhost:8010

Creates (idempotently) one founder, two telecallers and a handful of leads.
Refuses to run against anything but localhost: these are throwaway test
credentials and must never land in a real database. Use with the
`backend-uitest` launch config, which points at the `leadpilot_uitest`
Postgres database.
"""

from __future__ import annotations

import sys
from urllib.parse import urlparse

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8010"

# Test-only credentials for the local UI test database.
FOUNDER = {
    "org_name": "Glow Skin Clinic (UI test)",
    "name": "Test Founder",
    "email": "founder@uitest.example.com",
    "password": "UiTest-Founder-2026!",
}
TELECALLERS = [
    {"name": "Priya Test", "email": "priya@uitest.example.com", "phone": "9000000001"},
    {"name": "Arjun Test", "email": "arjun@uitest.example.com", "phone": "9000000002"},
]
LEADS = [
    {"name": "Meena Rao", "phone": "9876500001", "source": "Meta Ads"},
    {"name": "Karthik S", "phone": "9876500002", "source": "Google Ads"},
    {"name": "Ananya P", "phone": "9876500003", "source": "Walk-in"},
    {"name": "Rahul V", "phone": "9876500004", "source": "Meta Ads"},
    {"name": "Divya K", "phone": "9876500005", "source": "Referral"},
]


def main() -> None:
    host = urlparse(BASE).hostname
    if host not in {"localhost", "127.0.0.1"}:
        sys.exit(f"refusing to seed {BASE}: local test backends only")

    c = httpx.Client(base_url=BASE, timeout=30)
    r = c.post("/api/auth/register", json=FOUNDER)
    if r.status_code not in (200, 201, 400, 409):
        sys.exit(f"register failed: {r.status_code} {r.text}")
    r = c.post("/api/auth/login", json={"email": FOUNDER["email"], "password": FOUNDER["password"]})
    r.raise_for_status()
    c.headers["Authorization"] = f"Bearer {r.json()['access_token']}"

    for t in TELECALLERS:
        r = c.post("/api/team/invite", json={**t, "role": "telecaller"})
        print("invite", t["email"], r.status_code)
    for lead in LEADS:
        r = c.post("/api/leads", json=lead)
        print("lead", lead["name"], r.status_code)
    print(f"\nSeeded. Log in at http://localhost:6001 as {FOUNDER['email']} (password in this script).")


if __name__ == "__main__":
    main()
