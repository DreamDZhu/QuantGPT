"""Tests for wq_brain_client.py and routes/wq_brain.py."""

import os
from unittest.mock import MagicMock, patch

import pytest

from quantgpt.wq_brain_client import WQBrainClient, configured_accounts, get_client, is_configured

pytestmark = pytest.mark.asyncio


class TestIsConfigured:
    def test_not_configured_when_empty(self):
        with patch.dict(os.environ, {"WQ_BRAIN_EMAIL": "", "WQ_BRAIN_PASSWORD": ""}, clear=False):
            assert is_configured() is False

    def test_not_configured_when_missing(self):
        env = os.environ.copy()
        env.pop("WQ_BRAIN_EMAIL", None)
        env.pop("WQ_BRAIN_PASSWORD", None)
        with patch.dict(os.environ, env, clear=True):
            assert is_configured() is False

    def test_configured_when_both_set(self):
        with patch.dict(os.environ, {"WQ_BRAIN_EMAIL": "a@b.com", "WQ_BRAIN_PASSWORD": "pw"}, clear=False):
            assert is_configured() is True

    def test_configured_specific_account(self):
        with patch.dict(os.environ, {
            "WQ_BRAIN_EMAIL": "a@b.com", "WQ_BRAIN_PASSWORD": "pw",
            "WQ_BRAIN_ALT_EMAIL": "", "WQ_BRAIN_ALT_PASSWORD": "",
        }, clear=False):
            assert is_configured("primary") is True
            assert is_configured("alt") is False

    def test_configured_alt_account(self):
        with patch.dict(os.environ, {
            "WQ_BRAIN_EMAIL": "", "WQ_BRAIN_PASSWORD": "",
            "WQ_BRAIN_ALT_EMAIL": "alt@b.com", "WQ_BRAIN_ALT_PASSWORD": "pw2",
        }, clear=False):
            assert is_configured("primary") is False
            assert is_configured("alt") is True
            assert is_configured() is True

    def test_configured_accounts(self):
        with patch.dict(os.environ, {
            "WQ_BRAIN_EMAIL": "a@b.com", "WQ_BRAIN_PASSWORD": "pw",
            "WQ_BRAIN_ALT_EMAIL": "alt@b.com", "WQ_BRAIN_ALT_PASSWORD": "pw2",
        }, clear=False):
            accts = configured_accounts()
            assert "primary" in accts
            assert "alt" in accts

    def test_get_client_primary(self):
        with patch.dict(os.environ, {
            "WQ_BRAIN_EMAIL": "main@b.com", "WQ_BRAIN_PASSWORD": "pw1",
            "WQ_BRAIN_ALT_EMAIL": "alt@b.com", "WQ_BRAIN_ALT_PASSWORD": "pw2",
        }, clear=False):
            c = get_client("primary")
            assert c.email == "main@b.com"
            c2 = get_client("alt")
            assert c2.email == "alt@b.com"


class TestWQBrainClient:
    def test_init_from_params(self):
        c = WQBrainClient(email="test@test.com", password="pass")
        assert c.email == "test@test.com"
        assert c.password == "pass"

    def test_init_from_env(self):
        with patch.dict(os.environ, {"WQ_BRAIN_EMAIL": "env@test.com", "WQ_BRAIN_PASSWORD": "envpw"}):
            c = WQBrainClient()
            assert c.email == "env@test.com"
            assert c.password == "envpw"

    def test_close_without_session(self):
        c = WQBrainClient(email="a", password="b")
        c.close()

    def test_authenticate_success(self):
        c = WQBrainClient(email="a@b.com", password="pw")
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"permissions": ["SUBMIT"]}
        mock_session.post.return_value = mock_resp
        c._session = mock_session
        assert c.authenticate() is True

    def test_authenticate_failure(self):
        c = WQBrainClient(email="a@b.com", password="wrong")
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_session.post.return_value = mock_resp
        c._session = mock_session
        assert c.authenticate() is False

    def test_authenticate_biometric(self):
        c = WQBrainClient(email="a@b.com", password="pw")
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"inquiry": "biometric_required"}
        mock_session.post.return_value = mock_resp
        c._session = mock_session
        assert c.authenticate() is False


class TestWQBrainStatusEndpoint:
    async def test_status_returns_config(self, client):
        resp = await client.get("/api/v1/wq-brain/status")
        assert resp.status_code == 200
        data = resp.json()
        assert "configured" in data
        assert "thresholds" in data
        assert data["thresholds"]["sharpe"] == 1.25


class TestWQBrainSubmitEndpoint:
    async def test_submit_returns_503_when_not_configured(self, client):
        with patch.dict(os.environ, {"WQ_BRAIN_EMAIL": "", "WQ_BRAIN_PASSWORD": ""}, clear=False):
            resp = await client.post("/api/v1/wq-brain/submit", json={
                "expression": "rank(close)",
                "tag": "test-agent",
            })
            assert resp.status_code == 503

    async def test_submit_creates_task(self, client):
        with (
            patch.dict(os.environ, {"WQ_BRAIN_EMAIL": "a@b.com", "WQ_BRAIN_PASSWORD": "pw"}, clear=False),
            patch("quantgpt.routes.wq_brain._run_wq_brain_task"),
        ):
            resp = await client.post("/api/v1/wq-brain/submit", json={
                "expression": "rank(close)",
                "tag": "test-agent",
            })
            assert resp.status_code == 202
            data = resp.json()
            assert "task_id" in data
            assert data["status"] == "pending"


class TestSubmittedAlphasEndpoint:
    async def test_list_returns_empty(self, client):
        resp = await client.get("/api/v1/wq-brain/submitted-alphas")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0
        assert data["alphas"] == []


class TestSubmitAlphaEndpoint:
    async def test_submit_alpha_task_not_found(self, client):
        with patch.dict(os.environ, {"WQ_BRAIN_EMAIL": "a@b.com", "WQ_BRAIN_PASSWORD": "pw"}, clear=False):
            resp = await client.post("/api/v1/wq-brain/nonexistent/submit-alpha")
            assert resp.status_code == 404

async def test_research_wq_simulation_requires_manual_submission_and_deduplicates(client, db_session, monkeypatch):
    import threading
    from quantgpt.auth import _DEV_USER_ID
    from quantgpt.models import Task, User
    from quantgpt.routes import wq_brain

    db_session.add(User(id=_DEV_USER_ID, email="dev@localhost"))
    db_session.add(Task(id="wq-research", user_id=_DEV_USER_ID, status="completed",
                        task_type="backtest", expression="rank(close)",
                        result={"interpretation": {"rating": "A"}, "wq_brain": {"submittable": False}}))
    await db_session.commit()
    queued = []
    fired = threading.Event()

    def simulate(task_id, request, _owner):
        queued.append((task_id, request.expression, request.region, request.universe, request.auto_submit))
        fired.set()

    monkeypatch.setattr(wq_brain, "is_configured", lambda _account: True)
    monkeypatch.setattr(wq_brain, "_run_wq_brain_task", simulate)
    monkeypatch.setattr(wq_brain, "check_rate_limit", lambda _ip: True)
    url = "/api/v1/wq-brain/research/wq-research"
    preview = await client.get(url)
    assert preview.status_code == 200
    assert preview.json()["eligible"] is True
    assert not queued
    first = await client.post(url, json={"auto_submit": True})
    assert first.status_code == 202, first.text
    assert fired.wait(timeout=3)
    simulation_id = first.json()["task_id"]
    second = await client.post(url)
    assert second.status_code == 202
    assert second.json()["task_id"] == simulation_id
    assert len(queued) == 1 and queued[0] == (simulation_id, "rank(close)", "USA", "TOP3000", False)
    wq_brain.tasks.pop(simulation_id)
    assert (await client.get(url)).json()["task_id"] == simulation_id


async def test_research_wq_refuses_local_only_expression_before_submission(client, db_session, monkeypatch):
    from quantgpt.auth import _DEV_USER_ID
    from quantgpt.models import Task
    from quantgpt.routes import wq_brain

    db_session.add(Task(id="wq-local", user_id=_DEV_USER_ID, status="completed",
                        task_type="backtest", expression="rsi(close, 14)",
                        result={"interpretation": {"rating": "A"}}))
    await db_session.commit()
    monkeypatch.setattr(wq_brain, "is_configured", lambda _account: True)
    url = "/api/v1/wq-brain/research/wq-local"
    preview = await client.get(url)
    assert preview.status_code == 200
    assert preview.json()["eligible"] is False
    assert preview.json()["reason"]
    assert (await client.post(url)).status_code == 422

@pytest.mark.parametrize(("source", "expected"), [
    ("rank(some_unknown_field)", None),
    ("unknown_op(rank(close))", None),
    ("rank(rd_ratio)", None),
    ("rank(unknown_op(close))", None),
    ("delta(close, 5)", "ts_delta(close, 5)"),
])
async def test_research_wq_uses_a_portable_subset_and_translates_alias(client, db_session, monkeypatch, source, expected):
    from quantgpt.auth import _DEV_USER_ID
    from quantgpt.models import Task
    from quantgpt.routes import wq_brain

    db_session.add(Task(id="wq-portable", user_id=_DEV_USER_ID, status="completed",
                        task_type="backtest", expression=source,
                        result={"interpretation": {"rating": "A"}}))
    await db_session.commit()
    monkeypatch.setattr(wq_brain, "is_configured", lambda _account: True)
    body = (await client.get("/api/v1/wq-brain/research/wq-portable")).json()
    assert body["eligible"] is (expected is not None)
    if expected is not None:
        assert body["expression"] == expected
