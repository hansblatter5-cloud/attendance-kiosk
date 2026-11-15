"""Creates a department, a day shift and four accounts with random passwords. Run once: python seed.py"""
import secrets

from main import hash_password, pool

ACCOUNTS = [("Entrance Kiosk", "kiosk@example.com", "kiosk"), ("Site Manager", "manager@example.com", "manager"),
            ("Amina Worker", "amina@example.com", "worker"), ("Juma Worker", "juma@example.com", "worker")]

with pool.connection() as c:
    dep = c.execute("""INSERT INTO departments (name) VALUES ('Operations')
                       ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id""").fetchone()["id"]
    shift = c.execute("""INSERT INTO shifts (name, start_time, end_time, late_grace_minutes)
                         VALUES ('Day shift', '08:00', '17:00', 10) RETURNING id""").fetchone()["id"]
    for name, email, role in ACCOUNTS:
        pw = secrets.token_urlsafe(9)
        row = c.execute("""INSERT INTO users (name, email, password_hash, role, department_id, shift_id)
                           VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
                        (name, email, hash_password(pw), role, dep, shift if role == "worker" else None)).fetchone()
        print(f"{role:8} {email:22} {pw}" if row else f"{email} already exists, skipped")
