import json
import unittest
from dataclasses import dataclass
from unittest.mock import Mock, patch

from app.owner_agents import generate
from app.owner_tasks import Grant


@dataclass
class _Resp:
    status_code: int
    headers: dict[str, str]
    chunks: list[bytes]

    def aiter_bytes(self):
        async def _gen():
            for c in self.chunks:
                yield c

        return _gen()


class _CM:
    def __init__(self, resp):
        self.resp = resp

    async def __aenter__(self):
        return self.resp

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Identity:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    def agent_session(self, payload, org, timeout):
        self.calls.append((payload, org, timeout))
        return _CM(self.resp)


def _sse(kind, **fields):
    data = {"type": "agent.session." + kind, **fields}
    return b"data: " + json.dumps(data).encode() + b"\n\n"


def _answer(text="ok"):
    return _sse(
        "turn.output_text.done",
        session_id="s1",
        turn_id="t1",
        text=text,
        item_id="m1",
        content_index=0,
    )


def _done(sid="s1"):
    return _sse(
        "turn.completed", session_id=sid, turn_id="t1", turn={"id": "t1", "status": "completed"}
    )


class GenerateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.grant = Grant("org-test", 0, 9999999999, 50000, False)

    async def test_body_and_single_post(self):
        resp = _Resp(
            200,
            {"content-type": "text/event-stream", "content-encoding": "identity"},
            [
                _sse("created", session={"id": "s1"}),
                _answer(),
                _done(),
            ],
        )
        identity = _Identity(resp)
        with patch("app.owner_agents.transcription_workload_identity", return_value=identity):
            out = await generate("hello", self.grant)
        self.assertEqual(out, {"answer": "ok", "model": "gpt-6.2-sol"})
        self.assertEqual(len(identity.calls), 1)
        payload, org, timeout = identity.calls[0]
        self.assertEqual(org, "org-test")
        self.assertEqual(timeout, 60.0)
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["input"], "hello")
        self.assertEqual(payload["agent"]["tools"], [])
        self.assertEqual(payload["agent"]["model"], "gpt-6.2-sol")
        self.assertEqual(payload["environment"], {"type": "none"})
        self.assertEqual(payload["spend_control"], {"limit": 5})
        self.assertEqual(payload["expires_after"], {"anchor": "last_active_at", "minutes": 15})

    async def test_fragmentation(self):
        resp = _Resp(
            200,
            {"content-type": "text/event-stream", "content-encoding": "identity"},
            [
                _answer("hello")[:35],
                _answer("hello")[35:] + _done().replace(b"\n", b"\r\n"),
            ],
        )
        identity = _Identity(resp)
        with patch("app.owner_agents.transcription_workload_identity", return_value=identity):
            out = await generate("hello", self.grant)
        self.assertEqual(out["answer"], "hello")

    async def test_refuse_without_valid_completion(self):
        resp = _Resp(
            200,
            {"content-type": "text/event-stream", "content-encoding": "identity"},
            [_answer()],
        )
        identity = _Identity(resp)
        with patch("app.owner_agents.transcription_workload_identity", return_value=identity):
            self.assertEqual(await generate("hello", self.grant), {"error": "stream_truncated"})

    async def test_mismatched_ids(self):
        resp = _Resp(
            200,
            {"content-type": "text/event-stream", "content-encoding": "identity"},
            [
                _answer(),
                _done("s2"),
            ],
        )
        identity = _Identity(resp)
        with patch("app.owner_agents.transcription_workload_identity", return_value=identity):
            self.assertEqual(await generate("hello", self.grant), {"error": "mismatched_session"})

    async def test_error_leak_and_limits(self):
        resp = _Resp(
            200,
            {"content-type": "text/event-stream", "content-encoding": "identity"},
            [b'data: {"type":"error","message":"boom"}\n\n'],
        )
        identity = _Identity(resp)
        with patch("app.owner_agents.transcription_workload_identity", return_value=identity):
            self.assertEqual(await generate("hello", self.grant), {"error": "request_failed"})

        big = "x" * 9000
        with patch("app.owner_agents.transcription_workload_identity", return_value=Mock()):
            self.assertEqual(await generate(big, self.grant), {"error": "invalid_task"})

    async def test_fail_closed(self):
        for body in [
            [_sse("idle")],
            [_answer(), _sse("turn.failed"), _done()],
            [_answer(), _answer(), _done()],
            [_answer("x" * 16385), _done()],
            [b"x" * 262145],
            [b"data: not-json\n\n"],
            [b"event: another\n" + _answer(), _done()],
            [
                _answer(),
                _sse(
                    "turn.completed",
                    session_id="s1",
                    turn_id="bad",
                    turn={"id": "bad", "status": "completed"},
                ),
            ],
        ]:
            identity = _Identity(_Resp(200, {"content-type": "text/event-stream"}, body))
            with patch("app.owner_agents.transcription_workload_identity", return_value=identity):
                self.assertIn("error", await generate("ok", self.grant))
                self.assertEqual(len(identity.calls), 1)


def test_agent_policy_and_installation():
    from pathlib import Path

    from app import owner_agents as agents

    root = Path(__file__).parents[1]
    lock = json.loads((root / "model-access.lock").read_text())["owner_agents"]
    assert lock["version"] in (root / lock["policy"]).read_text()
    assert lock["model"] == agents.MODEL and lock["prefix"] == agents.PREFIX
    assert lock["timeout_seconds"] == agents.REQUEST_TIMEOUT
    assert lock["max_input_bytes"] == agents.MAX_TASK_BYTES
    assert lock["max_response_bytes"] == agents.MAX_RESPONSE_BYTES
    assert lock["max_answer_bytes"] == agents.MAX_ANSWER_BYTES
    assert lock["paid_microusd"] == lock["automatic_retry_count"] == 0
    assert lock["feature_default"] is False and not lock["tools"]
    with patch.dict("os.environ", {}, clear=True):
        assert not agents.installed()
    with patch.dict("os.environ", agents._TARGET, clear=True):
        assert agents.installed()
        with patch.dict("os.environ", RAILWAY_SERVICE_ID="unregistered"):
            assert not agents.installed()
