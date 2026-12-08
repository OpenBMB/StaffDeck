"""Exercise personal twin through a packaged process with a loopback model fixture."""

import base64
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TENANT = "tenant_demo"
MARKER = "STAFFDECK-PACKAGE-TEST-915"
PERSONA = "先写风险，再写行动"


class ModelFixture(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.send_json({"object": "list", "data": [{"id": "package-fixture", "object": "model"}]})

    def send_json(self, value):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(value, ensure_ascii=False).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = body.get("messages", [])
        prompt = json.dumps(messages, ensure_ascii=False)
        tools = {item.get("function", {}).get("name") for item in body.get("tools", [])}
        search = "mcp__staffdeck__knowledge_search"
        evidence = [m for m in messages if m.get("role") == "tool"]
        reply = {"role": "assistant", "content": "QA fixture ready."}
        finish = "stop"
        if "TurnPlanner" in prompt and "output_contract" in prompt:
            reply["content"] = json.dumps({
                "decision": "answer_only", "confidence": 0.99,
                "user_intent": "查询资料里的交接暗号",
                "reason": "普通资料问答",
                "task_frames": [{
                    "kind": "conversation", "decision": "answer_only",
                    "user_intent": "查询交接暗号", "requirements": ["引用资料来源"],
                }],
                "task_updates": [],
            }, ensure_ascii=False)
        elif body.get("response_format") or "只返回 JSON object" in prompt:
            reply["content"] = '{"ok":true}'
        elif search in tools and "交接暗号" in prompt:
            if not evidence:
                finish = "tool_calls"
                reply = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": "qa-knowledge", "type": "function",
                    "function": {"name": search, "arguments": '{"query":"交接暗号"}'},
                }]}
            elif MARKER in json.dumps(evidence, ensure_ascii=False) and PERSONA in prompt:
                reply["content"] = f"风险：请核对权限。行动：交接暗号是 {MARKER} [1]。"
            else:
                reply["content"] = "QA evidence or persona was missing."
        usage = {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40}
        frame = {"id": "qa-completion", "model": "package-fixture", "created": 1}
        if not body.get("stream"):
            self.send_json({**frame, "object": "chat.completion", "usage": usage,
                "choices": [{"index": 0, "message": reply, "finish_reason": finish}]})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for delta, status in ((reply, None), ({}, finish)):
            chunk = {**frame, "object": "chat.completion.chunk",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": status}]}
            if status:
                chunk["usage"] = usage
            self.wfile.write(("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")


def exercise_features(base):
    """Create the twin as an ordinary user, ingest material and verify cited chat."""

    def api(path, *, token=None, body=None, allowed=(200,)):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(
            base + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers=headers,
        )
        try:
            response = urllib.request.urlopen(request, timeout=100)
        except urllib.error.HTTPError as exc:
            if exc.code in allowed:
                exc.close()
                return {}
            raise RuntimeError(f"{path.split('?')[0]} returned HTTP {exc.code}") from exc
        with response:
            if response.status not in allowed:
                raise RuntimeError(f"{path.split('?')[0]} returned HTTP {response.status}")
            return json.load(response)

    def login(username, password):
        return api("/api/auth/login", body={
            "tenant_id": TENANT, "username": username, "password": password,
        })

    password = "Local-QA-only-8561"
    admin = login("admin", "admin")
    if admin.get("password_change_required"):
        api("/api/auth/temporary-password/confirm", body={
            "token": admin["password_change_token"], "new_password": password,
        })
        admin = login("admin", password)
    print("Installed package: admin sign-in verified", flush=True)
    for username in ("package-qa-owner", "package-qa-peer"):
        api("/api/auth/users", token=admin["token"], body={
            "tenant_id": TENANT, "username": username, "password": password, "role": "member",
        })
    owner = login("package-qa-owner", password)["token"]
    peer = login("package-qa-peer", password)["token"]

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelFixture) as model:
        thread = threading.Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            api("/api/enterprise/model-configs?verify_before_save=true", token=admin["token"], body={
                "tenant_id": TENANT, "name": "Package fixture",
                "base_url": f"http://127.0.0.1:{model.server_port}/v1", "model": "package-fixture",
                "provider": "openai_compatible", "api_key": "fixture-only",
                "is_default": True, "enabled": True,
            })
            twin = api("/api/enterprise/agents", token=owner, body={
                "tenant_id": TENANT, "name": "Package QA personal twin",
                "description": PERSONA, "personal_twin": True,
            })["id"]
            twin_path = f"/api/enterprise/agents/{twin}?tenant_id={TENANT}"
            api(twin_path, token=owner)
            for other in (peer, admin["token"]):
                api(twin_path, token=other, allowed=(403, 404))
            material = f"# 交接规则\n\n交接暗号为 {MARKER}。".encode()
            job = api(f"/api/enterprise/knowledge/documents?agent_id={twin}", token=owner, body={
                "tenant_id": TENANT, "filename": "package-fixture.md", "title": "交接规则",
                "content_base64": base64.b64encode(material).decode(), "capability_scope": "general",
            })
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                state = api(
                    f"/api/enterprise/knowledge/jobs/{job['id']}?tenant_id={TENANT}&agent_id={twin}",
                    token=owner,
                ).get("status")
                if state == "succeeded":
                    break
                if state in {"failed", "cancelled"}:
                    raise RuntimeError(f"Markdown ingest ended in {state}")
                time.sleep(0.4)
            else:
                raise RuntimeError("Markdown ingest did not finish")
            response = api("/api/chat/turn", token=owner, body={
                "tenant_id": TENANT, "agent_id": twin, "channel": "web",
                "client_turn_id": "package-qa-knowledge", "message": "请从资料查找交接暗号。",
            })
            assert response.get("runtime_error_code") is None, response.get("runtime_error_code")
            assert MARKER in response["reply"] and "[1]" in response["reply"], response["reply"]
            status = api("/api/chat/computer-use", token=owner)
            assert status["available"] is True and status["approval"] is None, status
            print("Installed package: twin privacy, source ingest, persona, cited Harness v3 chat, "
                  "and default Computer Use availability verified", flush=True)
        finally:
            model.shutdown()
            thread.join()
