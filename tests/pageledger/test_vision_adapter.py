"""The vision adapter against a fake OpenAI-compatible endpoint on this machine."""

from __future__ import annotations

import io
import json
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from pageledger import vision
from pageledger.adapters import AdapterFailure, PageLedgerDiagnostic, load_adapter
from pageledger.cli import main
from pageledger.image_evidence import validate_input_evidence
from pageledger.processing import process

READING = {
    "model": "served-model",
    "choices": [{"message": {"content": "page text"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
}


class Endpoint(BaseHTTPRequestHandler):
    """Answers every POST with the class's configured reply and records the request."""

    reply: dict | bytes = READING
    status = 200
    delay = 0.0
    requests: list[tuple[dict, dict]] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).requests.append((dict(self.headers), json.loads(body)))
        time.sleep(type(self).delay)
        if type(self).status == 302:
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/elsewhere")
            self.end_headers()
            return
        reply = type(self).reply
        data = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def endpoint():
    Endpoint.reply, Endpoint.status, Endpoint.delay, Endpoint.requests = READING, 200, 0.0, []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()
    thread.join()


@pytest.fixture
def pdf(tmp_path):
    """A one-page PDF that the adapter renders, so its tests need Poppler too."""
    pypdf = pytest.importorskip("pypdf")
    if shutil.which("pdftoppm") is None:
        pytest.skip("needs Poppler's pdftoppm")
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=612, height=792)
    path = tmp_path / "page.pdf"
    writer.write(path)
    return path


def _read(pdf, endpoint, **options):
    adapter = load_adapter("vision", {"base_url": endpoint, "model": "requested", **options})
    return adapter.extract(
        pdf, page_id="doc_0001_page_0001", page_number=1, action="transcribe_text", prompt="Read."
    )


def _failure(pdf, endpoint, **options):
    with pytest.raises(AdapterFailure) as caught:
        _read(pdf, endpoint, **options)
    return caught.value


def test_reads_a_page_and_records_what_produced_the_text(pdf, endpoint):
    result = _read(pdf, endpoint, max_image_side=512)

    assert result.content == "page text"
    assert result.model.startswith("requested (served as served-model); pdftoppm")
    assert result.model.endswith("; scale-to=512")
    assert result.usage["tokens"] == 7 and result.usage["pages"] == 1
    _headers, sent = Endpoint.requests[0]
    assert sent["model"] == "requested" and sent["max_tokens"] == 8192
    text, image = sent["messages"][0]["content"]
    assert text == {"type": "text", "text": "Read."}
    assert image["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "reasoning_effort" not in sent


def test_reasoning_effort_is_sent_when_configured(pdf, endpoint):
    _read(pdf, endpoint, reasoning_effort="none")

    _headers, sent = Endpoint.requests[0]
    assert sent["reasoning_effort"] == "none"


def test_reasoning_effort_must_be_a_known_level():
    with pytest.raises(ValueError, match="reasoning_effort must be one of"):
        load_adapter(
            "vision",
            {"base_url": "http://127.0.0.1:8080/v1", "model": "m", "reasoning_effort": "off"},
        )


def test_image_stage_evidence_records_the_exact_jpeg_and_served_model(pdf, endpoint, tmp_path):
    run = tmp_path / "run"
    run.mkdir()

    result = _read(pdf, endpoint, evidence_dir=str(run / "evidence"))

    evidence = result.input_evidence
    validate_input_evidence(evidence, root=run, page_number=1)
    assert result.model == evidence["model"] == "served-model"
    assert evidence["requested_model"] == "requested"
    assert "-scale-to" in evidence["renderer"]["parameters"]["arguments"]
    assert (run / evidence["artifact"]).is_file()


@pytest.mark.parametrize(
    ("finish", "content", "code"),
    [
        ("length", "cut off", "MODEL_OUTPUT_TRUNCATED"),
        ("MAX_TOKENS", "cut off", "MODEL_OUTPUT_TRUNCATED"),
        ("SAFETY", "", "MODEL_CONTENT_FILTERED"),
        ("content_filter", "", "MODEL_CONTENT_FILTERED"),
        ("recitation", "", "MODEL_RECITATION"),
        ("tool_calls", "text", "MODEL_INVALID_RESPONSE"),
        ("stop", "  ", "MODEL_EMPTY_RESPONSE"),
    ],
)
def test_finish_states_become_typed_failures(pdf, endpoint, finish, content, code):
    Endpoint.reply = {"choices": [{"message": {"content": content}, "finish_reason": finish}]}

    failure = _failure(pdf, endpoint)

    assert failure.code == code
    assert failure.partial_result.content == content


@pytest.mark.parametrize(
    ("status", "reply", "code"),
    [
        (401, READING, "MODEL_AUTH"),
        (403, READING, "MODEL_AUTH"),
        (429, READING, "MODEL_RATE_LIMIT"),
        (402, READING, "MODEL_QUOTA"),
        (500, READING, "MODEL_HTTP_ERROR"),
        (302, READING, "MODEL_HTTP_ERROR"),
        (200, b"not json", "MODEL_INVALID_RESPONSE"),
        (200, b" " * (vision.MAX_RESPONSE_BYTES + 1), "MODEL_INVALID_RESPONSE"),
    ],
    ids=["401", "403", "429", "402", "500", "redirect", "not-json", "oversized"],
)
def test_endpoint_failures_become_typed_failures(pdf, endpoint, status, reply, code):
    Endpoint.status, Endpoint.reply = status, reply

    failure = _failure(pdf, endpoint)

    assert failure.code == code
    assert failure.http_status == (None if status == 200 else status)
    # Only a rate limit is waited out and asked again; an exhausted quota (402) is not.
    assert len(Endpoint.requests) == (3 if status == 429 else 1)


def test_a_slow_endpoint_times_out(pdf, endpoint):
    Endpoint.delay = 2

    assert _failure(pdf, endpoint, timeout_seconds=0.5).code == "MODEL_TIMEOUT"


def test_an_unreachable_endpoint_is_a_network_error(pdf):
    assert _failure(pdf, "http://127.0.0.1:9/v1").code == "MODEL_NETWORK_ERROR"


def test_the_key_is_sent_but_never_recorded(pdf, endpoint, monkeypatch):
    monkeypatch.setenv("VISION_KEY", "private-key-sentinel")

    result = _read(pdf, endpoint, env_key="VISION_KEY")
    Endpoint.status = 500
    failure = _failure(pdf, endpoint, env_key="VISION_KEY")

    assert Endpoint.requests[0][0]["Authorization"] == "Bearer private-key-sentinel"
    for record in (repr(result), str(failure), repr(failure.partial_result)):
        assert "private-key-sentinel" not in record


def test_a_named_key_that_is_not_set_is_model_unavailable(pdf, endpoint, monkeypatch):
    monkeypatch.delenv("VISION_KEY", raising=False)

    assert _failure(pdf, endpoint, env_key="VISION_KEY").code == "MODEL_UNAVAILABLE"
    assert Endpoint.requests == []


@pytest.mark.parametrize(
    "base_url",
    ["http://example.org/v1", "https://example.org/v1", "http://10.0.0.2:8080/v1"],
)
def test_other_machines_need_https_and_allow_remote(base_url):
    with pytest.raises(ValueError, match="allow_remote"):
        vision.VisionAdapter(base_url=base_url, model="m")


def test_endpoints_on_this_machine_and_allowed_remote_ones():
    for base_url in ("http://localhost:8080/v1", "http://127.0.0.1/v1", "http://[::1]:8080/v1"):
        assert "remote" not in vision.VisionAdapter(base_url=base_url, model="m").capabilities
    remote = vision.VisionAdapter(base_url="https://example.org/v1", model="m", allow_remote=True)
    assert remote.capabilities == ("ocr", "page_image", "generative", "page_tiles", "remote")


def test_a_page_that_cannot_fit_the_request_is_a_render_error(pdf, endpoint, monkeypatch):
    monkeypatch.setattr(vision, "_JPEG_BUDGET", 100)

    assert _failure(pdf, endpoint).code == "IMAGE_RENDER_ERROR"
    assert Endpoint.requests == []


def test_a_missing_renderer_stops_before_any_page(monkeypatch):
    monkeypatch.setattr("pageledger.adapters.shutil.which", lambda name: None)
    adapter = vision.VisionAdapter(base_url="http://127.0.0.1:9/v1", model="m")

    with pytest.raises(PageLedgerDiagnostic) as caught:
        adapter.preflight([])
    assert caught.value.code == "missing_binary"


def test_run_reads_pages_with_the_vision_adapter(pdf, endpoint, tmp_path):
    config = tmp_path / "config.yml"
    options = {"base_url": endpoint, "model": "requested"}
    config.write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "run": {"adapter": "vision", "adapter_options": options},
                "taxonomy": {"page_types": {"prose": {"default_action": "transcribe_text"}}},
            }
        )
    )
    out = tmp_path / "out"

    assert main(["run", str(pdf), "--config", str(config), "--out", str(out)]) == 0
    assert (out / "raw" / "doc_0001_page_0001.txt").read_text() == "page text"
    audit = json.loads((out / "audit.json").read_text())
    assert "unconfirmed_model_output" in {item["reason"] for item in audit["review_queue"]}
    assert main(["verify-run", str(out)]) == 0


def test_a_failed_page_names_its_failure_code(pdf, endpoint, tmp_path, capsys):
    Endpoint.status, Endpoint.reply = 429, b"{}"
    config = tmp_path / "config.yml"
    run = {"adapter": "vision", "adapter_options": {"base_url": endpoint, "model": "m"}}
    taxonomy = {"page_types": {"prose": {"default_action": "transcribe_text"}}}
    config.write_text(yaml.safe_dump({"schema_version": "0.1", "run": run, "taxonomy": taxonomy}))

    out = tmp_path / "run"
    assert main(["run", str(pdf), "--config", str(config), "--out", str(out)]) == 1

    assert "AdapterFailure: MODEL_RATE_LIMIT (HTTP 429)" in capsys.readouterr().err
    assert "AdapterFailure: MODEL_RATE_LIMIT (HTTP 429)" in (out / "run.log").read_text()


def test_a_dry_run_plans_every_page_of_a_pdf(tmp_path):
    pypdf = pytest.importorskip("pypdf")
    writer = pypdf.PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=612, height=792)
    source = tmp_path / "book.pdf"
    writer.write(source)
    config = tmp_path / "config.yml"
    run = {
        "adapter": "vision",
        "adapter_options": {"base_url": "http://127.0.0.1:9/v1", "model": "m"},
    }
    taxonomy = {"page_types": {"prose": {"default_action": "transcribe_text"}}}
    config.write_text(yaml.safe_dump({"schema_version": "0.1", "run": run, "taxonomy": taxonomy}))

    out = tmp_path / "run"
    arguments = ["run", str(source), "--config", str(config), "--pages", "2-3", "--dry-run"]
    assert main([*arguments, "--out", str(out)]) == 0

    routes = yaml.safe_load((out / "route-map.yml").read_text())
    assert [page["page_number"] for page in routes["documents"][0]["pages"]] == [2, 3]


def test_a_document_job_can_use_a_local_vision_model_for_ocr(pdf, endpoint, tmp_path):
    config = tmp_path / "config.yml"
    stages = {
        "local_text": {"adapter": "pdf_text"},
        "local_ocr": {
            "adapter": "vision",
            "adapter_options": {"base_url": endpoint, "model": "requested"},
        },
    }
    config.write_text(yaml.safe_dump({"schema_version": "0.1", "processing": stages}))

    result = process(source=pdf, config_path=config, out_dir=tmp_path / "job")

    assert result["status"] == "completed"
    page = json.loads((tmp_path / "job" / "document.json").read_text())["pages"][0]
    assert page["selected_output"]["text"] == "page text"


def test_a_document_job_can_send_empty_pages_to_a_vision_model(pdf, endpoint, tmp_path):
    config = tmp_path / "config.yml"
    processing = {
        "local_text": {"adapter": "pdf_text"},
        "local_ocr": {"adapter": "pdf_text"},
        "image": {
            "adapter": "vision",
            "adapter_options": {"base_url": endpoint, "model": "requested"},
        },
        "limits": {"max_image_pages": 1},
    }
    config.write_text(yaml.safe_dump({"schema_version": "0.1", "processing": processing}))

    result = process(source=pdf, config_path=config, out_dir=tmp_path / "job")

    assert result["status"] == "completed"
    page = json.loads((tmp_path / "job" / "document.json").read_text())["pages"][0]
    assert page["selected_output"]["attempt_id"].startswith("image-")
    assert page["disposition"] == "unconfirmed_model_output"
    assert any((tmp_path / "job" / "attempts").glob("image-*/evidence/*"))


@pytest.mark.parametrize("header, expected", [("7", 7.0), (None, 1.0), ("bad", 1.0)])
def test_rate_limit_retry_honors_retry_after_and_recovers(monkeypatch, header, expected):
    import io
    import urllib.error
    from email.message import Message

    headers = Message()
    if header is not None:
        headers["Retry-After"] = header
    replies = [
        urllib.error.HTTPError("http://localhost", 429, "rate limit", headers, None),
        io.BytesIO(json.dumps(READING).encode()),
    ]
    calls, sleeps = [], []

    class Opener:
        def open(self, request, timeout):
            calls.append(timeout)
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

    monkeypatch.setattr(vision.urllib.request, "build_opener", lambda *args: Opener())
    monkeypatch.setattr(vision.time, "sleep", sleeps.append)
    result = vision.VisionAdapter(base_url="http://localhost/v1", model="m")._post(b"{}")
    assert result == READING and len(calls) == 2 and sleeps == [expected]


def test_long_retry_after_is_retained_without_retrying_early(monkeypatch):
    import urllib.error
    from email.message import Message

    headers = Message()
    headers["Retry-After"] = "Thu, 15 Oct 2026 16:00:00 GMT"
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(timeout)
            raise urllib.error.HTTPError("http://localhost", 429, "rate limit", headers, None)

    monkeypatch.setattr(vision.urllib.request, "build_opener", lambda *args: Opener())
    monkeypatch.setattr(vision.time, "time", lambda: 1792076400.0)  # 15:00 UTC
    monkeypatch.setattr(vision.time, "sleep", lambda seconds: pytest.fail("must not sleep"))
    with pytest.raises(AdapterFailure) as caught:
        vision.VisionAdapter(base_url="http://localhost/v1", model="m")._post(b"{}")
    assert caught.value.code == "MODEL_RATE_LIMIT"
    assert caught.value.http_status == 429 and len(calls) == 1


def _post_with(monkeypatch, response, **options):
    class Opener:
        def open(self, request, timeout):
            return response

    monkeypatch.setattr(vision.urllib.request, "build_opener", lambda *args: Opener())
    adapter = vision.VisionAdapter(base_url="http://localhost/v1", model="m", **options)
    return adapter._post(b"{}")


def test_a_response_that_trickles_in_times_out_at_the_deadline(monkeypatch):
    class Drip(io.BytesIO):
        def read1(self, amount=-1):
            time.sleep(0.05)
            return super().read1(1)

    started = time.monotonic()
    with pytest.raises(AdapterFailure) as caught:
        _post_with(monkeypatch, Drip(b" " * 10_000), timeout_seconds=0.3)
    assert caught.value.code == "MODEL_TIMEOUT"
    assert time.monotonic() - started < 2


def test_a_deeply_nested_response_is_an_invalid_response(monkeypatch):
    body = b"[" * 200_000 + b"]" * 200_000
    with pytest.raises(AdapterFailure) as caught:
        _post_with(monkeypatch, io.BytesIO(body))
    assert caught.value.code == "MODEL_INVALID_RESPONSE"


def test_a_usage_number_too_large_for_a_float_counts_as_not_reported(pdf, endpoint):
    Endpoint.reply = {**READING, "usage": {"total_tokens": 10**400, "cost_usd": 10**400}}
    result = _read(pdf, endpoint)
    assert result.content == "page text"
    assert result.usage["tokens"] is None and result.usage["cost_usd"] is None


def test_a_prompt_too_long_to_send_is_refused_before_the_page_is_sent(pdf, endpoint):
    adapter = load_adapter("vision", {"base_url": endpoint, "model": "requested"})
    with pytest.raises(ValueError, match="prompt is too long"):
        adapter.extract(
            pdf, page_id="p1", page_number=1, action="transcribe_text", prompt="x" * 70_000
        )
    assert Endpoint.requests == []
