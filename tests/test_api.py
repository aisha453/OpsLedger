"""FastAPI endpoint smoke tests (no external LLM calls)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_api_health_state_and_reset():
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 200

        state = client.get("/api/state")
        assert state.status_code == 200
        body = state.json()
        assert len(body["orders"]) >= 28
        assert len(body["refunds"]) >= 1

        reset_res = client.post("/api/reset", json={"session_id": "test"})
        assert reset_res.status_code == 200
