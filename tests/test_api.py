"""API tests for the cinema backend.

They run on a throwaway SQLite file, so no Postgres is needed. The app is imported
after CINEMA_DB points at that file, because the database module reads the setting
once at import time.
"""
import os, sys, tempfile, pathlib

os.environ.pop("DATABASE_URL", None)
os.environ["CINEMA_DB"] = os.path.join(tempfile.mkdtemp(prefix="cinema-test-"), "test.db")
os.environ["ADMIN_SETUP_TOKEN"] = "test-setup-token"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import pytest
from fastapi.testclient import TestClient

from backend import db
from backend import main as backend_main
from backend.main import app, client_ip, _hits

ADMIN_PASSWORD = "admin-password-1"


@pytest.fixture(scope="session")
def client():
    # https so the secure cookies the app sets are sent back by the test client.
    with TestClient(app, base_url="https://testserver") as c:
        yield c


@pytest.fixture(autouse=True)
def fresh_rate_limits():
    _hits.clear()
    yield
    _hits.clear()


@pytest.fixture(scope="session")
def admin(client):
    r = client.post("/api/admin/login",
                    json={"password": ADMIN_PASSWORD, "setup_token": "test-setup-token"})
    assert r.status_code == 200, r.text
    return client


def first_showtime_id():
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("SELECT id FROM showtimes ORDER BY id LIMIT 1"))
    sid = cur.fetchone()[0]
    con.close()
    return sid


def book(client, seats, phone="01012345678", name="Test Customer"):
    return client.post("/api/bookings", json={
        "showtime_id": first_showtime_id(), "seats": seats,
        "name": name, "phone": phone, "combos": {},
    })


def taken_seats(client, showtime_id):
    r = client.get("/api/seats", params={"showtime_id": showtime_id})
    assert r.status_code == 200, r.text
    return r.json()["taken"]


def test_booking_holds_its_seats(client):
    r = book(client, ["B2"])
    assert r.status_code == 201, r.text
    assert "B2" in taken_seats(client, first_showtime_id())


def test_cancelled_booking_frees_its_seats(client, admin):
    sid = first_showtime_id()
    r = book(client, ["C3"])
    assert r.status_code == 201, r.text
    ref = r.json()["ref"]
    assert "C3" in taken_seats(client, sid)

    r = admin.post("/api/admin/status", json={"kind": "booking", "ref": ref, "status": "cancelled"})
    assert r.status_code == 200, r.text

    assert "C3" not in taken_seats(client, sid), "a cancelled booking still holds its seat"

    again = book(client, ["C3"])
    assert again.status_code == 201, again.text

def test_a_cancelled_booking_cannot_take_back_a_resold_seat(client, admin):
    sid = first_showtime_id()
    first = book(client, ["F7"])
    assert first.status_code == 201, first.text
    first_ref = first.json()["ref"]

    r = admin.post("/api/admin/status", json={"kind": "booking", "ref": first_ref, "status": "cancelled"})
    assert r.status_code == 200, r.text

    second = book(client, ["F7"], phone="01033334444")
    assert second.status_code == 201, second.text
    second_ref = second.json()["ref"]

    # Putting the cancelled booking back would hold F7 twice, so it is refused.
    r = admin.post("/api/admin/status", json={"kind": "booking", "ref": first_ref, "status": "received"})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert "F7" in detail
    # The admin page shows this text under the row, so it has to read as a reason.
    assert "booked again since this booking was cancelled" in detail
    assert "F7" in taken_seats(client, sid)

    # Once the newer booking is cancelled the seat is free again, and the old one can return.
    r = admin.post("/api/admin/status", json={"kind": "booking", "ref": second_ref, "status": "cancelled"})
    assert r.status_code == 200, r.text
    r = admin.post("/api/admin/status", json={"kind": "booking", "ref": first_ref, "status": "received"})
    assert r.status_code == 200, r.text
    assert "F7" in taken_seats(client, sid)


def test_booking_lookup_needs_the_phone_it_was_booked_with(client):
    r = book(client, ["D4"], phone="01098765432")
    assert r.status_code == 201, r.text
    ref = r.json()["ref"]

    assert client.get(f"/api/bookings/{ref}").status_code == 403
    assert client.get(f"/api/bookings/{ref}", params={"phone": "01000000000"}).status_code == 404

    ok = client.get(f"/api/bookings/{ref}", params={"phone": "010 9876 5432"})
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["ref"] == ref
    assert body["seats"] == ["D4"]
    assert body["name"] == "Test Customer"


def test_booking_lookup_is_rate_limited(client):
    r = book(client, ["E5"], phone="01011112222")
    assert r.status_code == 201, r.text
    ref = r.json()["ref"]
    codes = [client.get(f"/api/bookings/{ref}", params={"phone": "01000000000"}).status_code
             for _ in range(21)]
    assert codes[-1] == 429, codes


def test_first_admin_needs_the_setup_token(client):
    con = db.connect(); cur = con.cursor()
    cur.execute(db.q("SELECT value FROM settings WHERE key = 'admin_password_hash'"))
    saved = cur.fetchone()[0]
    cur.execute(db.q("DELETE FROM settings WHERE key = 'admin_password_hash'"))
    con.commit(); con.close()
    try:
        assert client.post("/api/admin/login", json={"password": "brand-new-pass"}).status_code == 403
        assert client.post("/api/admin/login",
                           json={"password": "brand-new-pass", "setup_token": "wrong"}).status_code == 403
        ok = client.post("/api/admin/login",
                         json={"password": "brand-new-pass", "setup_token": "test-setup-token"})
        assert ok.status_code == 200, ok.text
        assert ok.json()["first_run"] is True
    finally:
        con = db.connect(); cur = con.cursor()
        cur.execute(db.q("UPDATE settings SET value = %s WHERE key = 'admin_password_hash'"), (saved,))
        con.commit(); con.close()


def test_my_activity_is_capped(client):
    r = client.post("/api/auth/signup", json={
        "name": "Activity Tester", "email": "activity@example.com",
        "phone": "01055556666", "password": "secret123",
    })
    assert r.status_code == 201, r.text
    uid = r.json()["user"]["id"]

    sid = first_showtime_id()
    con = db.connect(); cur = con.cursor()
    for i in range(105):
        cur.execute(db.q("INSERT INTO bookings (ref, showtime_id, user_id, name, phone, total, created_at) "
                         "VALUES (%s,%s,%s,%s,%s,%s,%s)"),
                    (f"CIN-9{i:05d}", sid, uid, "Activity Tester", "01055556666", 150, "2026-01-01T10:00:00"))
    con.commit(); con.close()

    body = client.get("/api/my/activity").json()
    assert len(body["bookings"]) == 100


def test_client_ip_uses_the_last_forwarded_hop():
    class Req:
        def __init__(self, headers, host="10.0.0.9"):
            self.headers = headers
            self.client = type("C", (), {"host": host})()

    # A caller who types their own x-forwarded-for gets it appended to, not trusted.
    assert client_ip(Req({"x-forwarded-for": "1.2.3.4, 203.0.113.9"})) == "203.0.113.9"
    assert client_ip(Req({"x-forwarded-for": "203.0.113.9"})) == "203.0.113.9"
    assert client_ip(Req({})) == "10.0.0.9"


def test_only_this_machine_may_create_the_first_admin(monkeypatch):
    from backend.main import first_admin_allowed

    class Req:
        def __init__(self, host):
            self.client = type("C", (), {"host": host})()

    monkeypatch.delenv("ADMIN_SETUP_TOKEN", raising=False)
    # A clone run on the machine itself works with no setup at all.
    assert first_admin_allowed(Req("127.0.0.1"), "") is True
    assert first_admin_allowed(Req("::1"), "") is True
    # A visitor from the internet cannot claim the admin seat.
    assert first_admin_allowed(Req("203.0.113.9"), "") is False

    monkeypatch.setenv("ADMIN_SETUP_TOKEN", "deploy-token")
    assert first_admin_allowed(Req("203.0.113.9"), "deploy-token") is True
    assert first_admin_allowed(Req("203.0.113.9"), "wrong") is False
