"""Phase 2: full download profiles — CRUD, activate, default, job defaults."""
from __future__ import annotations

from sqlmodel import Session

from backend.db import engine
from backend.models import DownloadProfile, User, utcnow

VALID_COOKIES = "\n".join([
    "# Netscape HTTP Cookie File",
    "youtube.com\tFALSE\t/\tTRUE\t9999999999\tSID\tabc123",
])


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _register(client, email="p2@example.com", pw="password123"):
    r = client.post("/v1/auth/register", json={"email": email, "password": pw})
    assert r.status_code == 201, r.text
    return r.cookies.get("mp_session")


def _create_profile(client, cookie, **kwargs):
    payload = {"name": "My Profile", **kwargs}
    r = client.post("/v1/profiles", json=payload, cookies={"mp_session": cookie})
    assert r.status_code == 201, r.text
    return r.json()


def _get_user(email: str) -> User | None:
    from sqlmodel import select
    with Session(engine) as s:
        return s.exec(select(User).where(User.email == email)).first()


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

def test_list_profiles_empty(client):
    cookie = _register(client)
    r = client.get("/v1/profiles", cookies={"mp_session": cookie})
    assert r.status_code == 200
    assert r.json() == []


def test_create_minimal_profile(client):
    cookie = _register(client, "pmin@example.com")
    p = _create_profile(client, cookie)
    assert p["name"] == "My Profile"
    assert p["preset"] is None
    assert p["download_folder"] is None
    assert p["bandwidth_limit_kbps"] == 0.0
    assert p["cookie_profile_id"] is None
    assert p["is_default"] is False
    assert p["is_active"] is False


def test_create_full_profile(client):
    cookie = _register(client, "pfull@example.com")
    p = _create_profile(
        client, cookie,
        name="Work",
        preset="720p",
        download_folder="/tmp/work",
        bandwidth_limit_kbps=512.0,
        is_default=False,
    )
    assert p["preset"] == "720p"
    assert p["download_folder"] == "/tmp/work"
    assert p["bandwidth_limit_kbps"] == 512.0


def test_invalid_preset_rejected(client):
    cookie = _register(client, "pinv@example.com")
    r = client.post(
        "/v1/profiles",
        json={"name": "Bad", "preset": "8k"},
        cookies={"mp_session": cookie},
    )
    assert r.status_code == 400


def test_get_profile(client):
    cookie = _register(client, "pget@example.com")
    p = _create_profile(client, cookie, name="Fetched")
    r = client.get(f"/v1/profiles/{p['id']}", cookies={"mp_session": cookie})
    assert r.status_code == 200
    assert r.json()["name"] == "Fetched"


def test_get_other_users_profile_returns_404(client):
    cookie_a = _register(client, "pga@example.com")
    cookie_b = _register(client, "pgb@example.com")
    p = _create_profile(client, cookie_a, name="A's profile")
    r = client.get(f"/v1/profiles/{p['id']}", cookies={"mp_session": cookie_b})
    assert r.status_code == 404


def test_update_profile(client):
    cookie = _register(client, "pupd@example.com")
    p = _create_profile(client, cookie)
    r = client.patch(
        f"/v1/profiles/{p['id']}",
        json={"name": "Updated", "bandwidth_limit_kbps": 1024.0},
        cookies={"mp_session": cookie},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["name"] == "Updated"
    assert data["bandwidth_limit_kbps"] == 1024.0


def test_clear_folder_via_patch(client):
    cookie = _register(client, "pclr@example.com")
    p = _create_profile(client, cookie, download_folder="/tmp/x")
    r = client.patch(
        f"/v1/profiles/{p['id']}",
        json={"clear_folder": True},
        cookies={"mp_session": cookie},
    )
    assert r.status_code == 200
    assert r.json()["download_folder"] is None


def test_delete_profile(client):
    cookie = _register(client, "pdel@example.com")
    p = _create_profile(client, cookie)
    r = client.delete(f"/v1/profiles/{p['id']}", cookies={"mp_session": cookie})
    assert r.status_code == 204
    r2 = client.get("/v1/profiles", cookies={"mp_session": cookie})
    assert r2.json() == []


def test_cannot_delete_other_users_profile(client):
    cookie_a = _register(client, "pda@example.com")
    cookie_b = _register(client, "pdb@example.com")
    p = _create_profile(client, cookie_a)
    r = client.delete(f"/v1/profiles/{p['id']}", cookies={"mp_session": cookie_b})
    assert r.status_code == 404


def test_max_profiles_enforced(client):
    cookie = _register(client, "pmax@example.com")
    from backend.api.profiles import MAX_PROFILES_PER_USER
    for i in range(MAX_PROFILES_PER_USER):
        r = client.post(
            "/v1/profiles",
            json={"name": f"P{i}"},
            cookies={"mp_session": cookie},
        )
        assert r.status_code == 201
    r = client.post("/v1/profiles", json={"name": "overflow"}, cookies={"mp_session": cookie})
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Activate / deactivate
# ---------------------------------------------------------------------------

def test_activate_profile(client):
    cookie = _register(client, "pact@example.com")
    p = _create_profile(client, cookie)
    r = client.post(f"/v1/profiles/{p['id']}/activate", cookies={"mp_session": cookie})
    assert r.status_code == 200
    assert r.json()["is_active"] is True

    # /v1/auth/me should reflect it
    me = client.get("/v1/auth/me", cookies={"mp_session": cookie})
    assert me.json()["user"]["active_profile_id"] == p["id"]


def test_deactivate_profile(client):
    cookie = _register(client, "pdeact@example.com")
    p = _create_profile(client, cookie)
    client.post(f"/v1/profiles/{p['id']}/activate", cookies={"mp_session": cookie})
    r = client.post("/v1/profiles/deactivate", cookies={"mp_session": cookie})
    assert r.status_code == 200
    assert r.json()["active_profile_id"] is None


def test_delete_active_profile_clears_active(client):
    cookie = _register(client, "pdact@example.com")
    p = _create_profile(client, cookie)
    client.post(f"/v1/profiles/{p['id']}/activate", cookies={"mp_session": cookie})
    client.delete(f"/v1/profiles/{p['id']}", cookies={"mp_session": cookie})
    me = client.get("/v1/auth/me", cookies={"mp_session": cookie})
    assert me.json()["user"]["active_profile_id"] is None


# ---------------------------------------------------------------------------
# Default profile
# ---------------------------------------------------------------------------

def test_only_one_default_at_a_time(client):
    cookie = _register(client, "pdef@example.com")
    p1 = _create_profile(client, cookie, name="D1", is_default=True)
    p2 = _create_profile(client, cookie, name="D2", is_default=True)

    profiles = client.get("/v1/profiles", cookies={"mp_session": cookie}).json()
    defaults = [p for p in profiles if p["is_default"]]
    assert len(defaults) == 1
    assert defaults[0]["id"] == p2["id"]


def test_set_default_via_patch_clears_others(client):
    cookie = _register(client, "pdefp@example.com")
    p1 = _create_profile(client, cookie, name="E1", is_default=True)
    p2 = _create_profile(client, cookie, name="E2", is_default=False)

    client.patch(
        f"/v1/profiles/{p2['id']}",
        json={"is_default": True},
        cookies={"mp_session": cookie},
    )
    profiles = {p["id"]: p for p in client.get("/v1/profiles", cookies={"mp_session": cookie}).json()}
    assert profiles[p1["id"]]["is_default"] is False
    assert profiles[p2["id"]]["is_default"] is True


# ---------------------------------------------------------------------------
# Profile defaults applied to job creation
# ---------------------------------------------------------------------------

def test_active_profile_preset_applied_to_job(client):
    cookie = _register(client, "pjob@example.com")
    p = _create_profile(client, cookie, name="Job Profile", preset="480p")
    client.post(f"/v1/profiles/{p['id']}/activate", cookies={"mp_session": cookie})

    r = client.post(
        "/v1/jobs",
        json={"url": "https://example.com/video", "preset": "best"},
        cookies={"mp_session": cookie},
        headers={"origin": "http://127.0.0.1:8000"},
    )
    assert r.status_code == 201
    # preset was "best" (default) so profile overrides it to "480p"
    assert r.json()["preset"] == "480p"


def test_explicit_preset_overrides_profile(client):
    cookie = _register(client, "pjob2@example.com")
    p = _create_profile(client, cookie, name="JP2", preset="480p")
    client.post(f"/v1/profiles/{p['id']}/activate", cookies={"mp_session": cookie})

    r = client.post(
        "/v1/jobs",
        json={"url": "https://example.com/video", "preset": "1080p"},
        cookies={"mp_session": cookie},
        headers={"origin": "http://127.0.0.1:8000"},
    )
    assert r.status_code == 201
    # explicit preset must NOT be overridden
    assert r.json()["preset"] == "1080p"


def test_active_profile_bandwidth_applied_to_job(client):
    cookie = _register(client, "pjob3@example.com")
    p = _create_profile(client, cookie, name="JP3", bandwidth_limit_kbps=256.0)
    client.post(f"/v1/profiles/{p['id']}/activate", cookies={"mp_session": cookie})

    r = client.post(
        "/v1/jobs",
        json={"url": "https://example.com/video", "preset": "best"},
        cookies={"mp_session": cookie},
        headers={"origin": "http://127.0.0.1:8000"},
    )
    assert r.status_code == 201
    assert r.json()["bandwidth_limit_kbps"] == 256.0


def test_no_active_profile_no_defaults_applied(client):
    cookie = _register(client, "pjob4@example.com")
    r = client.post(
        "/v1/jobs",
        json={"url": "https://example.com/video", "preset": "best"},
        cookies={"mp_session": cookie},
        headers={"origin": "http://127.0.0.1:8000"},
    )
    assert r.status_code == 201
    assert r.json()["preset"] == "best"
    assert r.json()["bandwidth_limit_kbps"] == 0.0


def test_job_stores_profile_id(client):
    cookie = _register(client, "pjob5@example.com")
    p = _create_profile(client, cookie, name="JP5", preset="720p")
    client.post(f"/v1/profiles/{p['id']}/activate", cookies={"mp_session": cookie})

    r = client.post(
        "/v1/jobs",
        json={"url": "https://example.com/video", "preset": "best"},
        cookies={"mp_session": cookie},
        headers={"origin": "http://127.0.0.1:8000"},
    )
    assert r.status_code == 201
    assert r.json()["profile_id"] == p["id"]


def test_requires_auth(client):
    r = client.get("/v1/profiles")
    assert r.status_code == 401
