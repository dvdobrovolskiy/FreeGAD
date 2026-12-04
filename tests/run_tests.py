# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Tests that run outside FreeCAD: `python tests/run_tests.py` (any Python 3.11+).

FreeCAD is replaced by a stub module with just enough of the App API (documents, Console) for the
code under test; nothing here needs Qt. Covered:
  - the local MCP server (freegad/mcp.py): auth, transport rules, initialize / tools/list / tools/call,
    the document tools, memory shared through the same tool executors;
  - the OpenAI-compatible client (freegad/client.py) against a mock Chat Completions server: a streamed
    tool-call turn, DeepSeek / OpenRouter / LiteLLM usage fields, prompt_cache_key, parameter adaptation;
  - history repair and the Anthropic request body.
Config, memory and history go to a temporary APPDATA so the real %APPDATA%\\FreeGAD is never touched.
"""
import json
import os
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TMP = tempfile.mkdtemp(prefix="freegad-test-")
os.environ["APPDATA"] = TMP
os.environ["DM_DISABLE"] = "1"
os.environ.pop("ANTHROPIC_API_KEY", None)
os.environ.pop("OPENAI_API_KEY", None)


# ------------------------------------------------------------------ FreeCAD stub

class _Console:
    lines = []

    @classmethod
    def PrintMessage(cls, t):
        cls.lines.append(t)

    PrintWarning = PrintError = PrintLog = PrintMessage


class FakeDoc:
    def __init__(self, name):
        self.Name = name
        self.Label = name
        self.FileName = ""
        self.Objects = []
        self.Uid = "uid-" + name
        self.saved = []

    def save(self):
        self.saved.append(self.FileName)

    def saveAs(self, path):
        self.FileName = path
        self.saved.append(path)

    def recompute(self):
        return 0


class _App(types.ModuleType):
    ActiveDocument = None
    Console = _Console
    _docs = {}

    def listDocuments(self):
        return dict(self._docs)

    def getDocument(self, name):
        return self._docs.get(name)

    def newDocument(self, name="Unnamed"):
        base, n = name, 1
        while name in self._docs:
            n += 1
            name = "%s%03d" % (base, n)
        d = FakeDoc(name)
        self._docs[name] = d
        _App.ActiveDocument = d
        return d

    def setActiveDocument(self, name):
        _App.ActiveDocument = self._docs[name]

    def openDocument(self, path):
        d = self.newDocument(os.path.splitext(os.path.basename(path))[0])
        d.FileName = path
        return d

    def Version(self):
        return ["1", "0", "0", "stub"]


App = _App("FreeCAD")
sys.modules["FreeCAD"] = App

from freegad import client, config, mcp, memory, tools  # noqa: E402

PASSED = 0


def check(cond, what):
    global PASSED
    if not cond:
        raise AssertionError(what)
    PASSED += 1


# ------------------------------------------------------------------ MCP server

def rpc(url, token, method, params=None, id_=1, headers=None):
    body = {"jsonrpc": "2.0", "method": method}
    if id_ is not None:
        body["id"] = id_
    if params is not None:
        body["params"] = params
    return post(url, token, json.dumps(body).encode(), headers)


def post(url, token, data, headers=None, method="POST"):
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            txt = r.read().decode()
            return r.status, (json.loads(txt) if txt else None)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_mcp():
    cfg = config.Config.load()
    check(len(cfg.mcp_token) == 32, "a token is generated on first load")
    check(cfg.mcp is False and cfg.mcp_port == config.DEFAULT_MCP_PORT, "MCP off by default")

    confirmations = []

    def env_factory():
        doc = App.ActiveDocument
        return {"doc": doc, "user_mem": memory.Memory.load_user(),
                "doc_mem": memory.Memory.load_document(doc) if doc else None,
                "config": cfg, "confirm": lambda t, x: confirmations.append((t, x)) or True}

    mcp.init(None, env_factory)
    port = 17711
    check(mcp.start(port, cfg.mcp_token), "server starts: %s" % mcp.last_error())
    check(mcp.start(port, cfg.mcp_token), "second start is a no-op")
    url = "http://127.0.0.1:%d/mcp" % port
    tok = cfg.mcp_token

    # transport rules
    code, _ = post(url, None, b"{}")
    check(code == 401, "no token -> 401")
    code, _ = post(url, "wrong" * 8, b"{}")
    check(code == 401, "wrong token -> 401")
    code, _ = post(url, tok, b"{}", headers={"Origin": "http://evil"})
    check(code == 403, "Origin header -> 403")
    code, _ = post("http://127.0.0.1:%d/other" % port, tok, b"{}")
    check(code == 404, "other path -> 404")
    code, _ = post(url, tok, None, method="GET")
    check(code == 405, "GET -> 405")
    code, _ = post(url, tok, None, method="DELETE")
    check(code == 200, "DELETE -> 200")
    code, _ = post(url, tok, b"{\"jsonrpc\":\"2.0\",\"method\":\"notifications/initialized\"}")
    check(code == 202, "notification -> 202")
    code, r = post(url, tok, b"[]")
    check(code == 200 and r["error"]["code"] == -32600, "batch refused")
    code, r = post(url, tok, b"{not json")
    check(code == 200 and r["error"]["code"] == -32700, "parse error")
    code, r = rpc(url, tok, "nope")
    check(r["error"]["code"] == -32601, "unknown method")

    # chunked request body (a proxy might send one)
    import http.client
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.putrequest("POST", "/mcp")
    c.putheader("Authorization", "Bearer " + tok)
    c.putheader("Content-Type", "application/json")
    c.putheader("Transfer-Encoding", "chunked")
    c.endheaders()
    body = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}).encode()
    for piece in (body[:10], body[10:]):
        c.send(b"%x\r\n%s\r\n" % (len(piece), piece))
    c.send(b"0\r\n\r\n")
    resp = c.getresponse()
    check(resp.status == 200 and json.loads(resp.read())["result"] == {}, "chunked body decoded")

    # protocol
    _, r = rpc(url, tok, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
    check(r["result"]["protocolVersion"] == mcp.PROTOCOL_VERSION, "initialize")
    check(r["result"]["serverInfo"]["name"] == "FreeGAD", "serverInfo")
    _, r = rpc(url, tok, "tools/list")
    names = [t["name"] for t in r["result"]["tools"]]
    for n in ("run_python", "remember", "list_documents", "new_document", "open_document", "save_document"):
        check(n in names, "tool listed: " + n)
    ro = {t["name"]: t["annotations"]["readOnlyHint"] for t in r["result"]["tools"]}
    check(ro["get_object"] and not ro["run_python"], "read-only hints")
    check(all("inputSchema" in t for t in r["result"]["tools"]), "inputSchema present")

    # tools
    _, r = rpc(url, tok, "tools/call", {"name": "bogus", "arguments": {}})
    check(r["error"]["code"] == -32602, "unknown tool")
    _, r = rpc(url, tok, "tools/call", {"name": "get_context", "arguments": {}})
    check(r["result"].get("isError") and "no document" in r["result"]["content"][0]["text"], "no document -> error")
    _, r = rpc(url, tok, "tools/call", {"name": "new_document", "arguments": {"name": "Bracket"}})
    check(not r["result"].get("isError") and "Bracket" in r["result"]["content"][0]["text"], "new_document")
    check(App.ActiveDocument is not None and App.ActiveDocument.Name == "Bracket", "document is active")
    _, r = rpc(url, tok, "tools/call", {"name": "list_documents", "arguments": {}})
    check("Bracket" in r["result"]["content"][0]["text"], "list_documents sees it")
    _, r = rpc(url, tok, "tools/call", {"name": "open_document", "arguments": {"path": os.path.join(TMP, "missing.FCStd")}})
    check(r["result"].get("isError") and "not found" in r["result"]["content"][0]["text"], "open missing file")
    fcstd = os.path.join(TMP, "x.FCStd")
    open(fcstd, "wb").write(b"PK")
    _, r = rpc(url, tok, "tools/call", {"name": "open_document", "arguments": {"path": fcstd}})
    check("Opened" in r["result"]["content"][0]["text"] and App.ActiveDocument.Name == "x", "open_document")
    _, r = rpc(url, tok, "tools/call", {"name": "open_document", "arguments": {"path": fcstd}})
    check("already open" in r["result"]["content"][0]["text"], "re-open activates")
    _, r = rpc(url, tok, "tools/call", {"name": "save_document", "arguments": {}})
    check("Saved" in r["result"]["content"][0]["text"] and App.ActiveDocument.saved == [fcstd], "save in place")
    check(confirmations and confirmations[-1][0] == "Save the document", "save asked for confirmation")
    _, r = rpc(url, tok, "tools/call", {"name": "save_document", "arguments": {"path": os.path.join(TMP, "y.txt")}})
    check(r["result"].get("isError") and "must end" in r["result"]["content"][0]["text"], "bad extension refused")
    _, r = rpc(url, tok, "tools/call", {"name": "save_document", "arguments": {"path": os.path.join(TMP, "y.step")}})
    check(r["result"].get("isError") and "nothing to export" in r["result"]["content"][0]["text"], "empty export refused")

    _, r = rpc(url, tok, "tools/call", {"name": "remember", "arguments": {"scope": "user", "text": "prefers mm"}})
    check("Saved to user memory" in r["result"]["content"][0]["text"], "remember")
    check(memory.Memory.load_user().entries[0].text == "prefers mm", "note persisted via shared store")
    nid = memory.Memory.load_user().entries[0].id
    _, r = rpc(url, tok, "tools/call", {"name": "forget", "arguments": {"scope": "user", "id": nid}})
    check("Forgot" in r["result"]["content"][0]["text"] and not memory.Memory.load_user().entries, "forget")

    # chat busy gate
    mcp.chat_busy = True
    _, r = rpc(url, tok, "tools/call", {"name": "list_documents", "arguments": {}})
    check(r["result"].get("isError") and "chat" in r["result"]["content"][0]["text"], "refused while the chat runs")
    mcp.chat_busy = False
    check(not mcp.call_in_flight(), "nothing in flight afterwards")

    # restart on settings change, stop
    cfg.mcp, cfg.mcp_port = True, port + 1
    mcp.apply(cfg)
    check(mcp.port() == port + 1, "apply restarts on a new port")
    cfg.mcp = False
    mcp.apply(cfg)
    check(not mcp.running(), "apply stops when disabled")
    import socket
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    check(not mcp.start(taken.getsockname()[1], cfg.mcp_token) and "busy" in (mcp.last_error() or ""), "busy port fails cleanly")
    taken.close()
    check(any("MCP: new_document ok" in l for l in _Console.lines), "calls are logged")
    cmd = mcp.register_command(cfg)
    check(cmd.startswith("claude mcp add --transport http freegad http://127.0.0.1:%d/mcp" % (port + 1)) and tok in cmd,
          "registration command")


# ------------------------------------------------------------------ OpenAI-compatible client

class MockOpenAI(BaseHTTPRequestHandler):
    """Scripted Chat Completions server: each request pops the next scripted reply."""
    script = []
    requests = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n))
        self.requests.append((self.path, dict(self.headers), body))
        kind, payload = self.script.pop(0)
        if kind == "sse":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in payload:
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
        elif kind == "json":
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:   # ("error", (status, message))
            status, msg = payload
            data = json.dumps({"error": {"message": msg, "type": "invalid_request_error"}}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)


def test_openai_client():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockOpenAI)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d/v1" % srv.server_address[1]

    cfg = config.Config.load()
    cfg.provider = config.PROVIDER_OPENAI
    cfg.openai_key = "sk-test"
    cfg.openai_model = "deepseek-chat"
    cfg.openai_base_url = base
    cfg.effort = "medium"
    c = client.make_client(cfg)
    check(isinstance(c, client.OpenAIClient) and c.stream and not c.prompt_cache_key, "client for a custom server")

    system = [{"type": "text", "text": "persona"}, {"type": "text", "text": "snapshot", "cache_control": {"type": "ephemeral"}}]
    tool_schemas = tools.schemas()
    history = [{"role": "user", "content": "how many objects?"}]

    # 1) streamed reply with a tool call split over chunks, DeepSeek usage in the last chunk
    MockOpenAI.script = [("sse", [
        {"model": "deepseek-chat", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Let me "}}]},
        {"choices": [{"index": 0, "delta": {"content": "look."}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                                            "function": {"name": "list_documents", "arguments": ""}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 1200, "completion_tokens": 20,
                                  "prompt_cache_hit_tokens": 1000, "prompt_cache_miss_tokens": 200}},
    ])]
    resp = c.create_message(system, history, tool_schemas)
    check(resp["stop_reason"] == "tool_use", "streamed tool call -> tool_use")
    blocks = resp["content"]
    check(blocks[0] == {"type": "text", "text": "Let me look."}, "streamed text joined")
    check(blocks[1]["type"] == "tool_use" and blocks[1]["name"] == "list_documents" and blocks[1]["input"] == {}, "tool call assembled")
    u = resp["usage"]
    check(u["cache_read_input_tokens"] == 1000 and u["input_tokens"] == 200 and u["output_tokens"] == 20,
          "DeepSeek prompt_cache_hit_tokens counted as cache read: %r" % u)
    path, headers, body = MockOpenAI.requests[-1]
    check(path == "/v1/chat/completions" and headers["Authorization"] == "Bearer sk-test", "endpoint + auth")
    check(body["stream"] is True and body["stream_options"] == {"include_usage": True}, "stream requested")
    check(body["reasoning_effort"] == "medium" and body["max_tokens"] == cfg.max_tokens, "effort and max_tokens")
    check("prompt_cache_key" not in body and "usage" not in body, "no OpenAI/OpenRouter-only fields for a custom server")
    check(body["messages"][0] == {"role": "system", "content": "persona\n\nsnapshot"}, "system blocks merged, no cache marks")
    check(body["tools"][0]["type"] == "function" and "parameters" in body["tools"][0]["function"], "tools translated")

    # 2) the tool result goes back; a one-piece reply with OpenRouter-style usage and cost
    history.append({"role": "assistant", "content": blocks})
    history.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "1 document"}]})
    MockOpenAI.script = [("json", {
        "model": "deepseek-chat",
        "choices": [{"message": {"role": "assistant", "content": "One document."}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1300, "completion_tokens": 5,
                  "prompt_tokens_details": {"cached_tokens": 1200, "cache_write_tokens": 50}, "cost": 0.0012}})]
    resp = c.create_message(system, history, tool_schemas)
    check(resp["stop_reason"] == "end_turn" and resp["content"] == [{"type": "text", "text": "One document."}], "final answer")
    u = resp["usage"]
    check(u == {"input_tokens": 50, "output_tokens": 5, "cache_read_input_tokens": 1200,
                "cache_creation_input_tokens": 50, "cost_usd": 0.0012}, "OpenRouter usage + cost: %r" % u)
    body = MockOpenAI.requests[-1][2]
    roles = [m["role"] for m in body["messages"]]
    check(roles == ["system", "user", "assistant", "tool"], "history translated: %r" % roles)
    check(body["messages"][2]["tool_calls"][0]["id"] == "call_1" and body["messages"][3]["tool_call_id"] == "call_1", "tool ids kept")

    # 3) LiteLLM-style usage
    u = client._translate_usage({"prompt_tokens": 500, "completion_tokens": 7, "cache_read_input_tokens": 400,
                                 "cache_creation_input_tokens": 100})
    check(u["input_tokens"] == 0 and u["cache_read_input_tokens"] == 400 and u["cache_creation_input_tokens"] == 100, "LiteLLM usage")
    u = client._translate_usage({"prompt_tokens": "x"})
    check(u["input_tokens"] == 0 and u["output_tokens"] == 0, "garbage usage tolerated")

    # 4) parameter adaptation: a server that rejects reasoning_effort, then one that rejects streaming
    MockOpenAI.script = [("error", (400, "Unrecognized request argument: reasoning_effort")),
                         ("json", {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}})]
    resp = c.create_message(system, history[:1], tool_schemas)
    check(resp["content"][0]["text"] == "ok" and c.no_reasoning, "reasoning_effort dropped after 400")
    check("reasoning_effort" not in MockOpenAI.requests[-1][2], "retry without reasoning_effort")
    MockOpenAI.script = [("error", (400, "stream is not supported")),
                         ("json", {"choices": [{"message": {"content": "ok2"}, "finish_reason": "stop"}], "usage": {}})]
    resp = c.create_message(system, history[:1], tool_schemas)
    check(resp["content"][0]["text"] == "ok2" and not c.stream and "stream" not in MockOpenAI.requests[-1][2], "stream dropped after 400")

    # 5) a real error surfaces with the server's words
    MockOpenAI.script = [("error", (404, "model nope does not exist"))]
    try:
        c.create_message(system, history[:1], tool_schemas)
        check(False, "404 raises")
    except client.ApiError as e:
        check(e.status == 404 and "nope" in e.detail, "ApiError carries status and detail")

    # 6) OpenAI itself: prompt_cache_key per conversation, max_completion_tokens
    cfg.openai_base_url = config.DEFAULT_OPENAI_BASE_URL
    c2 = client.OpenAIClient(cfg)
    b = c2._body(system, history, tool_schemas)
    check(b["prompt_cache_key"] == client._cache_key(system) and b["prompt_cache_key"].startswith("freegad-"), "prompt_cache_key for OpenAI")
    check("max_completion_tokens" in b and "max_tokens" not in b, "OpenAI takes max_completion_tokens")
    system2 = system + [{"type": "text", "text": "# Memory\n- a note"}]
    check(client._cache_key(system2) == client._cache_key(system), "memory block does not change the cache key")
    check(c2._adapt("unknown parameter: 'prompt_cache_key'", False) and not c2.prompt_cache_key, "prompt_cache_key dropped after 400")

    # 7) OpenRouter + Anthropic model: cache_control marks and usage.include
    cfg.openai_base_url = "https://openrouter.ai/api/v1"
    cfg.openai_model = "anthropic/claude-sonnet-4.6"
    c3 = client.OpenAIClient(cfg)
    b = c3._body(system, history, tool_schemas)
    check(b["usage"] == {"include": True} and "prompt_cache_key" not in b, "OpenRouter asks for cost")
    check(b["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}, "system prompt marked for caching")
    last_user = [m for m in b["messages"] if m["role"] == "user"][-1]
    check(last_user["content"][-1]["cache_control"] == {"type": "ephemeral"}, "last user message marked")
    srv.shutdown()


# ------------------------------------------------------------------ history repair, Anthropic body

def test_history_and_claude():
    h = [{"role": "user", "content": "q"},
         {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "x", "input": {}}]},
         {"role": "user", "content": "next question"}]
    n = client.repair_history(h)
    check(n == 1 and h[2]["content"][0]["type"] == "tool_result" and h[2]["content"][0]["tool_use_id"] == "t1", "gap closed before a text question")
    check(h[2]["content"][1] == {"type": "text", "text": "next question"}, "question kept after the result")
    check(client.repair_history(h) == 0, "nothing left to repair")
    h = [{"role": "assistant", "content": [{"type": "tool_use", "id": "t2", "name": "x", "input": {}}]}]
    client.repair_history(h)
    check(len(h) == 2 and h[1]["role"] == "user" and h[1]["content"][0]["is_error"], "gap closed at the end")

    msgs = client._with_cache_breakpoint([{"role": "user", "content": "hi"}])
    check(msgs[0]["content"][-1]["cache_control"] == {"type": "ephemeral"}, "Anthropic tail breakpoint")

    cfg = config.Config.load()
    check(cfg.provider == config.PROVIDER_ANTHROPIC and cfg.model == config.DEFAULT_MODEL, "defaults")
    config.save_settings(mcp=True, mcp_port=7799, openai_prices={"deepseek-chat": config.ModelPrice(0.27, 1.1, 0.07)})
    cfg = config.Config.load()
    check(cfg.mcp and cfg.mcp_port == 7799, "mcp settings round-trip")
    p = cfg.price_for("vendor/deepseek-chat")
    check(p is not None and abs(p.cost(1000000, 0, 1000000, 0) - 0.34) < 1e-9, "user price lookup and cost")
    check(config.normalize_base_url("https://x.y/v1/chat/completions/") == "https://x.y/v1", "base URL normalised")


if __name__ == "__main__":
    for t in (test_mcp, test_openai_client, test_history_and_claude):
        t()
        print("ok  ", t.__name__)
    print("%d checks passed (temp dir %s)" % (PASSED, TMP))
