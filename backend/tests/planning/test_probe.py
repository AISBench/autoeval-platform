import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from autoeval_planner.probe import run_probe


class _Handler(BaseHTTPRequestHandler):
    reject_stream = False
    omit_usage = False
    first_chunk_delay = 0.0
    requests: list[dict] = []  # noqa: RUF012

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).requests.append({"path": self.path, "headers": dict(self.headers), "body": body})

        if self.reject_stream and body.get("stream"):
            self._json(400, {"error": {"message": "stream is not supported"}})
            return

        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if self.first_chunk_delay:
                time.sleep(self.first_chunk_delay)
            chunks = [
                {"choices": [{"delta": {"role": "assistant"}}]},
                {"choices": [{"delta": {"content": "hello"}}]},
                {"choices": [{"delta": {"content": " world"}}]},
            ]
            if not self.omit_usage:
                chunks.append(
                    {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
                )
            for chunk in chunks:
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        payload = {"choices": [{"message": {"content": "hello world"}}]}
        if not self.omit_usage:
            payload["usage"] = {"prompt_tokens": 10, "completion_tokens": 2}
        self._json(200, payload)

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args) -> None:
        pass


@pytest.fixture
def fake_server():
    _Handler.reject_stream = False
    _Handler.omit_usage = False
    _Handler.first_chunk_delay = 0.0
    _Handler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _probe(url: str, **kwargs):
    params = {
        "base_url": url,
        "model": "test-model",
        "api_key": "sk-test",
        "concurrency_levels": [1],
        "requests_per_level": 1,
        "prompt_tokens": 16,
        "max_tokens": 8,
        "timeout": 10,
        "retries": 0,
    }
    params.update(kwargs)
    return run_probe(**params)


def test_stream_probe_uses_usage(fake_server):
    profile = _probe(fake_server)

    assert len(profile.levels) == 1
    level = profile.levels[0]
    assert level.decode_tps > 0
    assert level.ttft_sec is not None
    assert level.usage_estimated is False
    assert profile.request["stream"] is True
    assert _Handler.requests[0]["headers"]["Authorization"] == "Bearer sk-test"
    assert _Handler.requests[0]["body"]["stream_options"] == {"include_usage": True}


def test_non_stream_probe_has_no_ttft(fake_server):
    profile = _probe(fake_server, stream=False)

    level = profile.levels[0]
    assert level.ttft_sec is None
    assert level.decode_tps > 0
    assert "stream_options" not in _Handler.requests[0]["body"]
    assert profile.request["stream"] is False


def test_stream_rejected_falls_back_to_non_stream(fake_server):
    _Handler.reject_stream = True

    profile = _probe(fake_server, stream=True)

    assert profile.request["stream"] is False
    assert profile.levels[0].decode_tps > 0
    assert len(_Handler.requests) == 2
    assert _Handler.requests[0]["body"]["stream"] is True
    assert "stream" not in _Handler.requests[1]["body"]


def test_custom_auth_header_and_body_overrides(fake_server):
    profile = _probe(
        fake_server,
        api_key_header="api-key",
        api_key_scheme="",
        headers={"X-Test": "1"},
        body_overrides={"temperature": 0.7, "stream_options": None},
    )

    request = _Handler.requests[0]
    normalized = {key.lower(): value for key, value in request["headers"].items()}
    assert normalized["api-key"] == "sk-test"
    assert normalized["x-test"] == "1"
    assert request["body"]["temperature"] == 0.7
    assert "stream_options" not in request["body"]
    assert profile.request["api_key_header"] == "api-key"
    assert profile.request["headers"] == ["X-Test"]


def test_missing_usage_marks_estimated_tokens(fake_server):
    _Handler.omit_usage = True

    profile = _probe(fake_server)

    level = profile.levels[0]
    assert level.usage_estimated is True
    assert level.decode_tps > 0
    assert "usage" in (profile.notes or "")


def test_endpoint_override(fake_server):
    profile = _probe(fake_server, endpoint=fake_server + "/custom/chat/completions")

    assert _Handler.requests[0]["path"] == "/v1/custom/chat/completions"
    assert profile.request["endpoint"].endswith("/custom/chat/completions")


def test_probe_prefill_survives_round_trip_and_scaled(fake_server):
    from autoeval_planner.throughput import ThroughputProfile

    _Handler.first_chunk_delay = 0.05
    profile = _probe(fake_server)
    assert profile.peak_prefill_tps is not None
    loaded = ThroughputProfile.from_dict(profile.to_dict())
    assert loaded.peak_prefill_tps == pytest.approx(profile.peak_prefill_tps, rel=1e-3)
    assert loaded.scaled(1).peak_prefill_tps == pytest.approx(profile.peak_prefill_tps, rel=1e-3)


def _fake_probe_results(monkeypatch):
    from autoeval_planner import probe

    events = []
    measured = []

    def run_level(**kwargs):
        concurrency = kwargs["concurrency"]
        measured.append(concurrency)
        failed = concurrency >= 16
        return [
            probe.ProbeResult(
                ok=not failed,
                status=500 if failed else 200,
                ttft_sec=None if failed else 0.1,
                duration_sec=0.2,
                output_tokens=8,
                error="boom" if failed else None,
            )
            for _ in range(kwargs["total"])
        ]

    monkeypatch.setattr(probe, "_run_level", run_level)
    return events, measured


def test_adaptive_probe_binary_searches_healthy_boundary_and_reports_progress(monkeypatch):
    events, measured = _fake_probe_results(monkeypatch)

    def progress(stage, concurrency, completed, total):
        events.append((stage, concurrency, completed, total))

    profile = run_probe(
        base_url="http://127.0.0.1:9/v1",
        model="mock",
        api_key=None,
        concurrency_levels=[8],
        adaptive=True,
        max_concurrency=32,
        progress=progress,
        requests_per_level=1,
        prompt_tokens=8,
        max_tokens=8,
        retries=0,
    )

    assert [level.concurrency for level in profile.levels] == [1, 2, 4, 8, 12, 14, 15]
    assert measured == [1, 2, 4, 8, 16, 12, 14, 15]
    probing = [event for event in events if event[0] == "probing"]
    completed = [event for event in events if event[0] == "level_completed"]
    assert [event[1] for event in probing] == [1, 2, 4, 8, 16, 12, 14, 15]
    assert [event[1] for event in completed] == [1, 2, 4, 8, 16, 12, 14, 15]
    assert all(event[3] >= event[2] for event in completed)
    assert any(event[2] > 0 and event[3] > 6 for event in completed)


def test_fixed_probe_only_measures_requested_levels(monkeypatch):
    _events, measured = _fake_probe_results(monkeypatch)

    profile = run_probe(
        base_url="http://127.0.0.1:9/v1",
        model="mock",
        api_key=None,
        concurrency_levels=[2, 8],
        adaptive=False,
        max_concurrency=32,
        requests_per_level=1,
        prompt_tokens=8,
        max_tokens=8,
        retries=0,
    )

    assert measured == [2, 8]
    assert [level.concurrency for level in profile.levels] == [2, 8]


def test_probe_request_budget_covers_fixed_and_adaptive_worst_case():
    from autoeval_planner.probe import probe_request_budget

    assert probe_request_budget([1, 2, 4, 8], requests_per_level=2) == 2 * (2 + 2 + 4 + 8)
    assert probe_request_budget([8], requests_per_level=2) == 16
    adaptive_budget = probe_request_budget(
        [8], adaptive=True, max_concurrency=32, requests_per_level=2
    )
    # 初始 2 的幂档位 1/2/4/8/16/32 全部测量为 64 次（不含回退），
    # 加二分中点（如 24/28/30）和每档非流式回退的最坏路径为 292 次。
    assert adaptive_budget >= 64
    assert adaptive_budget >= 2 * (2 + 2 + 4 + 8 + 16 + 32)
    assert adaptive_budget == 292
    assert probe_request_budget([], requests_per_level=2) == 0


def test_probe_rejects_max_concurrency_above_protocol_limit():
    from autoeval_planner.errors import ProbeError

    with pytest.raises(ProbeError, match="最大并发"):
        run_probe(
            base_url="http://127.0.0.1:9/v1",
            model="mock",
            api_key=None,
            concurrency_levels=[8],
            max_concurrency=1025,
            requests_per_level=1,
            prompt_tokens=8,
            max_tokens=8,
            retries=0,
        )
