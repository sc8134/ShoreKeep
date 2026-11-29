"""Phase 3: post-download actions, scheduled bandwidth, webhooks."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _register(client, email="p3@example.com", pw="password123"):
    r = client.post("/v1/auth/register", json={"email": email, "password": pw})
    assert r.status_code == 201, r.text
    return r.cookies.get("mp_session")


# ===========================================================================
# Post-download actions
# ===========================================================================

class TestPostAction:

    def test_valid_actions_accepted(self, client, tmp_path):
        for i, action in enumerate(("none", "open_folder", "extract_audio")):
            cookie = _register(client, f"pa1_{i}@example.com")
            r = client.post(
                "/v1/jobs",
                json={"url": "https://example.com/v", "preset": "best", "post_action": action},
                cookies={"mp_session": cookie},
                headers={"origin": "http://127.0.0.1:8000"},
            )
            assert r.status_code == 201, f"action={action}: {r.text}"

    def test_invalid_action_rejected(self, client):
        cookie = _register(client, "pa2@example.com")
        r = client.post(
            "/v1/jobs",
            json={"url": "https://example.com/v", "preset": "best", "post_action": "fly"},
            cookies={"mp_session": cookie},
            headers={"origin": "http://127.0.0.1:8000"},
        )
        assert r.status_code == 400

    def test_move_requires_dest(self, client):
        cookie = _register(client, "pa3@example.com")
        r = client.post(
            "/v1/jobs",
            json={"url": "https://example.com/v", "preset": "best", "post_action": "move"},
            cookies={"mp_session": cookie},
            headers={"origin": "http://127.0.0.1:8000"},
        )
        assert r.status_code == 400

    def test_move_with_dest_accepted(self, client, tmp_path):
        cookie = _register(client, "pa4@example.com")
        r = client.post(
            "/v1/jobs",
            json={
                "url": "https://example.com/v", "preset": "best",
                "post_action": "move", "post_action_dest": str(tmp_path),
            },
            cookies={"mp_session": cookie},
            headers={"origin": "http://127.0.0.1:8000"},
        )
        assert r.status_code == 201
        data = r.json()
        assert data["post_action"] == "move"
        assert data["post_action_dest"] == str(tmp_path)

    def test_post_action_move_moves_file(self, tmp_path):
        from backend.automation import run_post_action
        src = tmp_path / "video.mp4"
        src.write_bytes(b"fake-video")
        dest_folder = tmp_path / "dest"

        new_path = run_post_action("move", str(src), str(dest_folder), "test-job")
        assert new_path is not None
        assert not src.exists()
        from pathlib import Path
        assert Path(new_path).exists()
        assert Path(new_path).parent == dest_folder

    def test_post_action_move_deduplicates(self, tmp_path):
        from backend.automation import run_post_action
        dest_folder = tmp_path / "dest"
        dest_folder.mkdir()
        (dest_folder / "video.mp4").write_bytes(b"existing")

        src = tmp_path / "video.mp4"
        src.write_bytes(b"new-video")
        new_path = run_post_action("move", str(src), str(dest_folder), "test-job")
        from pathlib import Path
        assert Path(new_path).name != "video.mp4"  # deduplicated
        assert Path(new_path).exists()

    def test_post_action_none_returns_none(self, tmp_path):
        from backend.automation import run_post_action
        src = tmp_path / "video.mp4"
        src.write_bytes(b"data")
        result = run_post_action("none", str(src), None, "test-job")
        assert result is None
        assert src.exists()  # file untouched

    def test_post_action_missing_file_returns_none(self, tmp_path):
        from backend.automation import run_post_action
        result = run_post_action("move", str(tmp_path / "missing.mp4"), str(tmp_path / "dest"), "j")
        assert result is None


# ===========================================================================
# Scheduled bandwidth
# ===========================================================================

class TestScheduledBandwidth:

    def test_list_empty(self, client):
        cookie = _register(client, "sb1@example.com")
        r = client.get("/v1/schedule/bandwidth", cookies={"mp_session": cookie})
        assert r.status_code == 200
        assert r.json() == []

    def test_create_slot(self, client):
        cookie = _register(client, "sb2@example.com")
        r = client.post(
            "/v1/schedule/bandwidth",
            json={"label": "Night", "start_hour": 22, "end_hour": 6, "limit_kbps": 128.0},
            cookies={"mp_session": cookie},
        )
        assert r.status_code == 201
        data = r.json()
        assert data["start_hour"] == 22
        assert data["end_hour"] == 6
        assert data["limit_kbps"] == 128.0

    def test_requires_auth(self, client):
        r = client.get("/v1/schedule/bandwidth")
        assert r.status_code == 401

    def test_update_slot(self, client):
        cookie = _register(client, "sb3@example.com")
        r = client.post(
            "/v1/schedule/bandwidth",
            json={"start_hour": 9, "end_hour": 17, "limit_kbps": 512.0},
            cookies={"mp_session": cookie},
        )
        sid = r.json()["id"]
        r2 = client.patch(
            f"/v1/schedule/bandwidth/{sid}",
            json={"limit_kbps": 256.0, "enabled": False},
            cookies={"mp_session": cookie},
        )
        assert r2.status_code == 200
        assert r2.json()["limit_kbps"] == 256.0
        assert r2.json()["enabled"] is False

    def test_delete_slot(self, client):
        cookie = _register(client, "sb4@example.com")
        r = client.post(
            "/v1/schedule/bandwidth",
            json={"start_hour": 0, "end_hour": 1, "limit_kbps": 64.0},
            cookies={"mp_session": cookie},
        )
        sid = r.json()["id"]
        r2 = client.delete(f"/v1/schedule/bandwidth/{sid}", cookies={"mp_session": cookie})
        assert r2.status_code == 204

    def test_cannot_access_other_users_slot(self, client):
        ca = _register(client, "sb5a@example.com")
        cb = _register(client, "sb5b@example.com")
        r = client.post(
            "/v1/schedule/bandwidth",
            json={"start_hour": 0, "end_hour": 1, "limit_kbps": 64.0},
            cookies={"mp_session": ca},
        )
        sid = r.json()["id"]
        r2 = client.delete(f"/v1/schedule/bandwidth/{sid}", cookies={"mp_session": cb})
        assert r2.status_code == 404

    def test_scheduled_limit_now_active(self):
        from backend.automation import scheduled_limit_kbps_now
        from datetime import datetime, timezone
        # Pass all 24 hours as covered — limit should always apply.
        slots = [{"start_hour": 0, "end_hour": 23, "limit_kbps": 256.0, "enabled": True}]
        result = scheduled_limit_kbps_now(slots)
        # hour 0-22 is covered; hour 23 is not (end exclusive), so result
        # depends on current UTC hour.
        hour = datetime.now(timezone.utc).hour
        if 0 <= hour < 23:
            assert result == 256.0
        else:
            assert result is None

    def test_scheduled_limit_disabled_slot_ignored(self):
        from backend.automation import scheduled_limit_kbps_now
        slots = [{"start_hour": 0, "end_hour": 23, "limit_kbps": 256.0, "enabled": False}]
        result = scheduled_limit_kbps_now(slots)
        assert result is None

    def test_most_restrictive_wins(self):
        from backend.automation import scheduled_limit_kbps_now
        slots = [
            {"start_hour": 0, "end_hour": 23, "limit_kbps": 1024.0, "enabled": True},
            {"start_hour": 0, "end_hour": 23, "limit_kbps": 256.0, "enabled": True},
        ]
        from datetime import datetime, timezone
        hour = datetime.now(timezone.utc).hour
        result = scheduled_limit_kbps_now(slots)
        if 0 <= hour < 23:
            assert result == 256.0


# ===========================================================================
# Webhook configuration
# ===========================================================================

class TestWebhook:

    def test_no_webhook_returns_null(self, client):
        cookie = _register(client, "wh1@example.com")
        r = client.get("/v1/webhook", cookies={"mp_session": cookie})
        assert r.status_code == 200
        assert r.json() is None

    def test_set_webhook(self, client):
        cookie = _register(client, "wh2@example.com")
        r = client.put(
            "/v1/webhook",
            json={"url": "https://example.com/hook", "on_done": True, "on_failed": False},
            cookies={"mp_session": cookie},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["url"] == "https://example.com/hook"
        assert data["on_done"] is True
        assert data["has_secret"] is False

    def test_set_webhook_with_secret(self, client):
        cookie = _register(client, "wh3@example.com")
        r = client.put(
            "/v1/webhook",
            json={"url": "https://example.com/hook", "secret": "mysecret"},
            cookies={"mp_session": cookie},
        )
        assert r.status_code == 200
        assert r.json()["has_secret"] is True
        # secret must NOT be returned in plaintext
        assert "mysecret" not in r.text

    def test_update_webhook(self, client):
        cookie = _register(client, "wh4@example.com")
        client.put("/v1/webhook", json={"url": "https://example.com/h"}, cookies={"mp_session": cookie})
        r = client.patch(
            "/v1/webhook",
            json={"on_failed": True, "enabled": False},
            cookies={"mp_session": cookie},
        )
        assert r.status_code == 200
        assert r.json()["on_failed"] is True
        assert r.json()["enabled"] is False

    def test_clear_secret(self, client):
        cookie = _register(client, "wh5@example.com")
        client.put("/v1/webhook", json={"url": "https://example.com/h", "secret": "s"}, cookies={"mp_session": cookie})
        r = client.patch("/v1/webhook", json={"clear_secret": True}, cookies={"mp_session": cookie})
        assert r.status_code == 200
        assert r.json()["has_secret"] is False

    def test_delete_webhook(self, client):
        cookie = _register(client, "wh6@example.com")
        client.put("/v1/webhook", json={"url": "https://example.com/h"}, cookies={"mp_session": cookie})
        r = client.delete("/v1/webhook", cookies={"mp_session": cookie})
        assert r.status_code == 204
        r2 = client.get("/v1/webhook", cookies={"mp_session": cookie})
        assert r2.json() is None

    def test_webhook_private_url_rejected(self, client):
        cookie = _register(client, "wh7@example.com")
        r = client.put(
            "/v1/webhook",
            json={"url": "http://localhost/hook"},
            cookies={"mp_session": cookie},
        )
        assert r.status_code == 400

    def test_delete_nonexistent_returns_404(self, client):
        cookie = _register(client, "wh8@example.com")
        r = client.delete("/v1/webhook", cookies={"mp_session": cookie})
        assert r.status_code == 404

    def test_requires_auth(self, client):
        r = client.get("/v1/webhook")
        assert r.status_code == 401

    def test_idempotent_set_overwrites(self, client):
        cookie = _register(client, "wh9@example.com")
        client.put("/v1/webhook", json={"url": "https://example.com/a"}, cookies={"mp_session": cookie})
        client.put("/v1/webhook", json={"url": "https://example.com/b"}, cookies={"mp_session": cookie})
        r = client.get("/v1/webhook", cookies={"mp_session": cookie})
        assert r.json()["url"] == "https://example.com/b"

    def test_webhook_fire_delivers_payload(self):
        """Integration: fire_webhook POSTs the correct JSON to a local server."""
        received = {}
        ready = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                received["body"] = json.loads(body)
                received["sig"] = self.headers.get("X-Shorekeep-Signature")
                self.send_response(200)
                self.end_headers()
                ready.set()
            def log_message(self, *a): pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.handle_request)
        t.daemon = True
        t.start()

        from backend.automation import build_webhook_payload, fire_webhook
        payload = build_webhook_payload("job123", "done", {"title": "Test", "preset": "720p"})
        ok = fire_webhook(f"http://127.0.0.1:{port}/hook", "secret123", payload)

        ready.wait(timeout=3)
        assert ok is True
        assert received["body"]["event"] == "job.done"
        assert received["body"]["job_id"] == "job123"
        assert received["sig"] is not None
        assert received["sig"].startswith("sha256=")

    def test_webhook_signature_correct(self):
        import hashlib
        import hmac as _hmac
        from backend.automation import build_webhook_payload, fire_webhook

        received_sig = {}
        ready = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                received_sig["body"] = body
                received_sig["sig"] = self.headers.get("X-Shorekeep-Signature", "")
                self.send_response(200)
                self.end_headers()
                ready.set()
            def log_message(self, *a): pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        t = threading.Thread(target=server.handle_request)
        t.daemon = True
        t.start()

        payload = build_webhook_payload("j1", "done", {})
        fire_webhook(f"http://127.0.0.1:{port}/h", "testsecret", payload)
        ready.wait(timeout=3)

        body = received_sig["body"]
        expected = "sha256=" + _hmac.HMAC(b"testsecret", body, hashlib.sha256).hexdigest()
        assert received_sig["sig"] == expected
