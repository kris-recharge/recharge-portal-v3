"""Adding a site from the Admin onboarding form, against a throwaway Postgres (see conftest.py)."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set")

URL = "/api/admin/fleet/sites"


def _client(email):
    from app import db as app_db
    from app.auth import PortalUser, get_current_user
    from app.routers import maintenance

    app_db._pool = None   # pools are bound to the event loop that made them
    app = FastAPI()
    app.include_router(maintenance.router)
    app.dependency_overrides[get_current_user] = lambda: PortalUser(
        email=email, user_id="00000000-0000-0000-0000-0000000000aa", allowed_evse_ids=None)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _sites(db):
    db.execute("DROP TABLE IF EXISTS sites")
    db.execute("CREATE TABLE sites (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), name text NOT NULL UNIQUE)")
    yield
    db.execute("DROP TABLE sites")


def test_create_then_listed_and_reused():
    with _client("kris.hall@rechargealaska.net") as c:
        r = c.post(URL, json={"name": "  Moose   Pass "})
        assert r.status_code == 201, r.text
        assert r.json()["name"] == "Moose Pass"
        again = c.post(URL, json={"name": "moose pass"})
        assert again.json() == r.json()
        assert c.get("/api/maintenance/sites").json() == [r.json()]


def test_blank_name_rejected(db):
    with _client("kris.hall@rechargealaska.net") as c:
        assert c.post(URL, json={"name": "   "}).status_code == 400
    assert db.execute("SELECT count(*) FROM sites").fetchone()[0] == 0


def test_non_admin_cannot_add(db):
    with _client("someone@aidea.org") as c:
        assert c.post(URL, json={"name": "Nope"}).status_code == 403
    assert db.execute("SELECT count(*) FROM sites").fetchone()[0] == 0
