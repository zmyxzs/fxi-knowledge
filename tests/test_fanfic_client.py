"""fxi_kb_client 的离线测试：用本地桩服务器验证参数、鉴权与重试。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fxi_kb_client import (  # noqa: E402
    FanficKBClient, KBAuthError, KBConnectionError, KBError,
)


class _Stub:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.fail_times = 0
        self.status = 200
        self.status_by_path: dict[str, int] = {}

    def handler(self):
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # noqa: D401 - silence test server
                return

            def _record(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8") if length else ""
                stub.requests.append({
                    "method": method,
                    "path": urlparse(self.path).path,
                    "query": {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()},
                    "headers": dict(self.headers),
                    "body": json.loads(raw) if raw else None,
                })

            def _respond(self) -> None:
                path_status = stub.status_by_path.get(stub.requests[-1]["path"])
                if path_status is not None:
                    self.send_response(path_status)
                    self.end_headers()
                    self.wfile.write(b'{"error":"already exists"}')
                    return
                if stub.fail_times > 0:
                    stub.fail_times -= 1
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b'{"error":"no_healthy_account"}')
                    return
                if stub.status != 200:
                    self.send_response(stub.status)
                    self.end_headers()
                    self.wfile.write(b'{"error":"bad"}')
                    return
                body = json.dumps({"ok": True, "echo": stub.requests[-1]["path"]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._record("GET")
                self._respond()

            def do_POST(self) -> None:
                self._record("POST")
                self._respond()

        return Handler


@pytest.fixture()
def stub():
    state = _Stub()
    server = ThreadingHTTPServer(("127.0.0.1", 0), state.handler())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield state, base
    server.shutdown()
    server.server_close()


def test_read_call_encodes_chinese_and_returns_json(stub) -> None:
    state, base = stub
    client = FanficKBClient(base, api_key="k")
    assert client.entity("斗罗大陆", "唐三", at_chapter=500)["ok"] is True
    request = state.requests[-1]
    assert request["method"] == "GET"
    assert request["path"] == "/api/entity"
    assert request["query"] == {"work": "斗罗大陆", "name": "唐三", "at_chapter": "500", "limit": "20"}
    assert "X-API-Key" not in request["headers"]


def test_write_call_sends_api_key_and_body(stub) -> None:
    state, base = stub
    client = FanficKBClient(base, api_key="secret")
    client.fanfic_commit("同人", 3, "第3章", "正文内容")
    request = state.requests[-1]
    assert request["method"] == "POST"
    assert request["path"] == "/api/fanfic_commit"
    # urllib 会把头部规范成 X-Api-Key；真实服务端用大小写不敏感的 get 读取
    sent = {key.lower(): value for key, value in request["headers"].items()}
    assert sent["x-api-key"] == "secret"
    assert request["body"] == {
        "work": "同人", "chapter_index": 3, "title": "第3章", "content": "正文内容",
    }


def test_write_without_key_raises_auth_error(stub) -> None:
    _, base = stub
    client = FanficKBClient(base, api_key="")
    with pytest.raises(KBAuthError):
        client.create_work("无密钥")


def test_retry_on_503_then_success(stub) -> None:
    state, base = stub
    state.fail_times = 2
    client = FanficKBClient(base, api_key="k", retries=2, backoff=0.01)
    assert client.timeline_map("斗罗大陆", q="冰火两仪眼")["ok"] is True
    assert len(state.requests) == 3


def test_retry_exhausted_raises(stub) -> None:
    state, base = stub
    state.fail_times = 5
    client = FanficKBClient(base, api_key="k", retries=1, backoff=0.01)
    with pytest.raises(KBError):
        client.knowledge("斗罗大陆")


def test_connection_error_is_wrapped() -> None:
    client = FanficKBClient("http://127.0.0.1:9", retries=0, timeout=0.5)
    with pytest.raises(KBConnectionError):
        client.health()


def test_deconstruct_flags_and_timeout(stub) -> None:
    state, base = stub
    client = FanficKBClient(base, api_key="k")
    client.deconstruct("斗罗大陆", from_chapter=1, to_chapter=10, include_network=True)
    query = state.requests[-1]["query"]
    assert query["include_network"] == "1"
    assert query["mask_entities"] == "1"
    assert query["to_chapter"] == "10"


def test_create_fanfic_is_idempotent_when_work_exists(stub) -> None:
    state, base = stub
    client = FanficKBClient(base, api_key="k")
    state.status_by_path = {"/api/works": 400}  # 服务端对已存在作品返回 400
    result = client.create_fanfic(
        "同人", parent_work_id="斗罗大陆", divergence_chapter=25,
    )
    assert result["created"] is False
    assert state.requests[-1]["path"] == "/api/work_profile"
    assert state.requests[-1]["body"]["divergence_chapter"] == 25


def test_find_divergence_and_prompt_helpers(stub) -> None:
    state, base = stub
    client = FanficKBClient(base, api_key="k")
    # 桩服务器统一返回 {"ok": true}，helper 应对空字段容错
    assert client.find_divergence("斗罗大陆", "冰火两仪眼") == []
    assert client.fanfic_prompt("同人", 1) == ""
    assert state.requests[-2]["path"] == "/api/timeline_map"
    assert state.requests[-1]["path"] == "/api/fanfic_pack"
    assert state.requests[-1]["query"]["chapter"] == "1"
