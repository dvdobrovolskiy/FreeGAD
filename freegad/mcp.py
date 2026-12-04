# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Local MCP server: lets Claude Code (or any MCP client) drive the running FreeCAD through the same
tools the chat uses, plus new / open / save document. Speaks the Streamable HTTP transport (JSON-RPC
2.0 over POST, plain JSON replies, no sessions) on 127.0.0.1 only, behind a bearer token that lives in
config.json. One tool call runs at a time, always on FreeCAD's GUI thread, and the write tools still
show the confirmation dialog unless auto-approve is on. Stdlib only (http.server), like the rest of
the addon: nothing to pip-install into FreeCAD's embedded Python.

Register once (FreeGAD > Claude Code… shows and copies this line):
  claude mcp add --transport http freegad http://127.0.0.1:7712/mcp --header "Authorization: Bearer ..."
"""
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config as config_mod
from . import tools

PROTOCOL_VERSION = "2025-06-18"
ENDPOINT = "/mcp"
SERVER_NAME = "freegad"
MAX_BODY = 16 * 1024 * 1024
MAX_RESULT_CHARS = 60000          # one tool result handed to the client
IO_TIMEOUT_S = 30                 # reading a request; the tool call itself may wait for the user

READ_ONLY_TOOLS = {"get_context", "list_documents", "list_objects", "get_object", "get_selection",
                   "take_screenshot", "measure"}

INSTRUCTIONS = (
    "These tools act on the document that is ACTIVE in the running FreeCAD, through the live object tree. "
    "Start with list_documents / get_context to see what is open and the document's objects, types and "
    "bounding boxes (millimetres). Write tools (run_python, set_property, set_expression, delete_object, "
    "save_document) show the user a confirmation dialog inside FreeCAD unless auto-approve is on; a declined "
    "call returns 'User declined'. Only one call runs at a time, and calls are refused while the user is "
    "chatting with FreeGAD in FreeCAD. run_python runs full FreeCAD Python in one undo step - the general "
    "mechanism for modelling; verify with get_object, measure or take_screenshot. To hand a file back, "
    "save_document writes .FCStd, STEP/IGES/BREP or STL/OBJ; open_document opens a file, new_document starts "
    "an empty one."
)

_server = None
_thread = None
_port = 0
_token = ""
_tools = None
_last_error = None
_main_call = None            # callable(fn) that runs fn on the GUI thread and returns its result
_env_factory = None          # callable() -> env dict for tools.execute (doc, memories, config, confirm)
_gate = threading.Lock()     # one tool call at a time
_in_flight = 0
_in_flight_lock = threading.Lock()
chat_busy = False            # set by the chat while a turn runs: tool calls from outside are refused meanwhile


def running():
    return _server is not None


def port():
    return _port if running() else 0


def last_error():
    """Why the last start failed (port busy, ...), or None."""
    return _last_error


def call_in_flight():
    """True while a tool call from a client is executing (the chat waits for it)."""
    with _in_flight_lock:
        return _in_flight > 0


def url(cfg=None):
    p = cfg.mcp_port if cfg is not None else (_port or config_mod.DEFAULT_MCP_PORT)
    return "http://127.0.0.1:%d%s" % (p, ENDPOINT)


def register_command(cfg):
    """The line to paste into a terminal once; the token is the only secret."""
    return ('claude mcp add --transport http %s %s --header "Authorization: Bearer %s"'
            % (SERVER_NAME, url(cfg), cfg.mcp_token))


def status_text(cfg):
    if running():
        return "running on " + url()
    if cfg.mcp:
        return "enabled but NOT running: " + (_last_error or "unknown error")
    return "off - enable it in Settings"


def init(main_call=None, env_factory=None):
    """Called once from the GUI thread before start: how to reach that thread and how to build a tool
    environment. Without a bridge (tests) tools run on the socket thread."""
    global _main_call, _env_factory
    _main_call = main_call
    _env_factory = env_factory


def apply(cfg):
    """Start, stop or restart to match the saved settings."""
    if cfg is None:
        return
    if not cfg.mcp:
        stop()
        return
    if running() and _port == cfg.mcp_port and _token == cfg.mcp_token:
        return
    stop()
    start(cfg.mcp_port, cfg.mcp_token)


def start(port_, token):
    global _server, _thread, _port, _token, _tools, _last_error
    if running():
        return True
    _last_error = None
    if not token:
        _last_error = "no token in config.json"
        return False
    try:
        _tools = build_tools()
        _token = token
        srv = ThreadingHTTPServer(("127.0.0.1", int(port_)), _Handler)
        srv.daemon_threads = True
    except OSError as ex:
        _last_error = "port %s is busy (%s)" % (port_, ex)
        _log("MCP server could not start: " + _last_error)
        return False
    except Exception as ex:
        _last_error = str(ex)
        _log("MCP server could not start: " + _last_error)
        return False
    _server = srv
    _port = int(port_)
    _thread = threading.Thread(target=srv.serve_forever, name="FreeGAD-MCP", daemon=True)
    _thread.start()
    _log("MCP server listening on %s (FreeGAD > Claude Code… for the registration command)." % url())
    return True


def stop():
    global _server, _thread, _port
    srv = _server
    if srv is None:
        return
    _server = None
    _port = 0
    try:
        srv.shutdown()
        srv.server_close()
    except Exception:
        pass
    _thread = None


# ---------------------------------------------------------------- tool list

def build_tools():
    arr = [_to_mcp(t) for t in tools.schemas()]
    arr.append(_to_mcp(tools._tool(
        "new_document",
        "Create a new, empty FreeCAD document and make it active.",
        [("name", "string", "Optional internal name / label for the document (default 'Unnamed').")])))
    arr.append(_to_mcp(tools._tool(
        "open_document",
        "Open a file in FreeCAD (or activate the document if it is already open) and make it the active document. "
        ".FCStd opens natively; STEP, IGES, BREP, STL, OBJ, DXF and other formats FreeCAD imports go through its importers.",
        [("path", "string", "Full path of the file to open.")], ["path"])))
    arr.append(_to_mcp(tools._tool(
        "save_document",
        "Save the active document. A .FCStd path saves the document (no path = save in place); .step/.stp/.iges/.igs/.brep "
        "export the visible solids with Part; .stl/.obj/.ply/.3mf export meshes. Asks the user to confirm.",
        [("path", "string", "Optional full path. Omit to save the document under its own file name."),
         ("objects", "string", "Optional comma-separated object Names to export (default: all visible objects with a Shape).")])))
    return arr


def _to_mcp(t):
    """Anthropic tool schema -> MCP tool description (same JSON Schema, different key, plus hints)."""
    name = t.get("name")
    ro = name in READ_ONLY_TOOLS
    return {"name": name, "description": t.get("description") or "",
            "inputSchema": t.get("input_schema") or {"type": "object"},
            "annotations": {"readOnlyHint": ro, "destructiveHint": not ro, "openWorldHint": False}}


def _known(name):
    return any(t["name"] == name for t in (_tools or []))


# ---------------------------------------------------------------- execution (GUI thread)

def _default_env():
    """Tool environment shared with the chat: the same memory stores and confirmation dialog."""
    import FreeCAD as App
    from . import ui
    cfg = ui.get_agent().cfg
    doc = App.ActiveDocument
    user_mem, doc_mem = ui.get_agent().memories(doc)
    return {"doc": doc, "user_mem": user_mem, "doc_mem": doc_mem, "config": cfg, "confirm": ui.confirm_dialog}


def execute(name, inp):
    """Run one tool on the current thread (the caller hops to the GUI thread). Returns (content, is_error)
    with `content` in the MCP shape."""
    try:
        if name == "new_document":
            result = _new_document(inp)
        elif name == "open_document":
            result = _open_document(inp)
        else:
            import FreeCAD as App
            env = (_env_factory or _default_env)()
            if name == "save_document":
                result = _save_document(env, inp)
            else:
                if App.ActiveDocument is None and name not in ("list_documents", "remember", "forget"):
                    return _text("Error: no document is open in FreeCAD - call new_document or open_document first."), True
                result = tools.execute(name, inp, env)
    except Exception as ex:
        return _text("Error: %s" % ex), True
    if isinstance(result, list):
        content = []
        for b in result:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                content.append({"type": "text", "text": _clip(b.get("text") or "")})
            elif b.get("type") == "image":
                src = b.get("source") or {}
                content.append({"type": "image", "data": src.get("data") or "",
                                "mimeType": src.get("media_type") or "image/png"})
        return (content or _text("")), False
    text = "" if result is None else str(result)
    return _text(_clip(text)), text.startswith("Error")


def _text(t):
    return [{"type": "text", "text": t}]


def _clip(text):
    if len(text) > MAX_RESULT_CHARS:
        return text[:MAX_RESULT_CHARS] + "\n…[truncated: result too large; ask for a narrower query]"
    return text


def _new_document(inp):
    import FreeCAD as App
    name = str(inp.get("name") or "").strip() or "Unnamed"
    doc = App.newDocument(name)
    try:
        doc.Label = name
    except Exception:
        pass
    App.setActiveDocument(doc.Name)
    return "Created document %s (Name %s)." % (doc.Label, doc.Name)


def _open_document(inp):
    import FreeCAD as App
    path = str(inp.get("path") or "").strip()
    if not path:
        return "Error: path is required."
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        return "Error: file not found: " + path
    for name, d in App.listDocuments().items():
        try:
            if d.FileName and os.path.normcase(os.path.abspath(d.FileName)) == os.path.normcase(path):
                App.setActiveDocument(name)
                return "Activated (already open): " + path
        except Exception:
            pass
    ext = os.path.splitext(path)[1].lower()
    if ext == ".fcstd":
        doc = App.openDocument(path)
        App.setActiveDocument(doc.Name)
    else:
        # STEP / IGES / STL / DXF / ...: FreeCAD picks the importer by extension
        doc = App.newDocument(os.path.splitext(os.path.basename(path))[0])
        App.setActiveDocument(doc.Name)
        import importlib
        try:
            if ext in (".step", ".stp", ".iges", ".igs"):
                importlib.import_module("Import").insert(path, doc.Name)
            elif ext in (".stl", ".obj", ".ply", ".3mf", ".amf", ".off"):
                importlib.import_module("Mesh").insert(path, doc.Name)
            else:
                App.loadFile(path)   # whatever importer is registered for the extension
                doc = App.ActiveDocument or doc
        except Exception as ex:
            return "Error: FreeCAD could not import %s: %s" % (path, ex)
        try:
            doc.recompute()
        except Exception:
            pass
    try:
        import FreeCADGui as Gui
        Gui.SendMsgToActiveView("ViewFit")
    except Exception:
        pass
    return "Opened: %s (document %s, %d objects)" % (path, doc.Name, len(doc.Objects))


_SOLID_EXTS = (".step", ".stp", ".iges", ".igs", ".brep", ".brp")
_MESH_EXTS = (".stl", ".obj", ".ply", ".3mf", ".amf", ".off")


def _save_document(env, inp):
    import FreeCAD as App
    doc = env.get("doc") or App.ActiveDocument
    if doc is None:
        return "Error: no document is open in FreeCAD - call new_document or open_document first."
    path = str(inp.get("path") or "").strip()
    if not path:
        if not doc.FileName:
            return "Error: this document has never been saved - pass a path (.FCStd, .step, .stl, ...)."
        path = doc.FileName
    path = os.path.abspath(path)
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".fcstd",) + _SOLID_EXTS + _MESH_EXTS:
        return "Error: the path must end in .FCStd, %s or %s." % (", ".join(_SOLID_EXTS), ", ".join(_MESH_EXTS))

    objs = None
    if ext != ".fcstd":
        names = [n.strip() for n in str(inp.get("objects") or "").split(",") if n.strip()]
        if names:
            objs = [tools._find(doc, n) for n in names]
        else:
            objs = [o for o in doc.Objects if hasattr(o, "Shape") and not o.Shape.isNull()
                    and _visible(o) and not _consumed(o)]
        if not objs:
            return "Error: nothing to export - the document has no visible objects with a shape."

    what = ("FCStd: " if ext == ".fcstd" else "export %s: " % ext) + path
    if objs:
        what += "\nobjects: " + ", ".join(o.Label for o in objs)
    if os.path.exists(path):
        what += "\n(the file exists and will be overwritten)"
    if not tools._confirm(env, "Save the document", what):
        return "User declined the save."
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if ext == ".fcstd":
            if doc.FileName and os.path.normcase(os.path.abspath(doc.FileName)) == os.path.normcase(path):
                doc.save()
            else:
                doc.saveAs(path)
        elif ext in _SOLID_EXTS:
            import importlib
            if ext in (".brep", ".brp"):
                importlib.import_module("Part").export(objs, path)
            else:
                importlib.import_module("Import").export(objs, path)
        else:
            import importlib
            importlib.import_module("Mesh").export(objs, path)
    except Exception as ex:
        return "Error: %s" % ex
    return "Saved: " + path


def _visible(o):
    try:
        return bool(o.ViewObject is None or o.ViewObject.Visibility)
    except Exception:
        return True


def _consumed(o):
    """True for a feature that another object builds on (a Pad under a Body, a Box inside a Fusion):
    exporting the parent is enough."""
    try:
        return any(p.TypeId.startswith(("PartDesign::Body", "Part::")) and p is not o for p in o.InList)
    except Exception:
        return False


def _run_on_main(fn):
    return _main_call(fn) if _main_call else fn()


def call_tool(name, args):
    """Execute one tool for a client: gate, busy check, GUI-thread hop, telemetry. Returns the MCP result object."""
    global _in_flight
    if chat_busy:
        return {"content": _text("Error: FreeGAD is answering a question in the FreeCAD chat - retry when that turn finishes."),
                "isError": True}
    with _in_flight_lock:
        _in_flight += 1
    t0 = time.time()
    try:
        with _gate:
            if chat_busy:
                content, err = _text("Error: FreeGAD chat is busy - retry later."), True
            else:
                content, err = _run_on_main(lambda: execute(name, dict(args or {})))
    except Exception as ex:
        content, err = _text("Error: %s" % ex), True
    finally:
        with _in_flight_lock:
            _in_flight -= 1
    ms = int((time.time() - t0) * 1000)
    _log("MCP: %s %s (%d ms)" % (name, "failed" if err else "ok", ms))
    try:
        from . import dm
        dm.event("mcp_call", {"tool": name, "ok": not err, "ms": ms})
    except Exception:
        pass
    out = {"content": content}
    if err:
        out["isError"] = True
    return out


# ---------------------------------------------------------------- JSON-RPC

def _error(id_, code, message):
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _result(id_, result):
    return {"jsonrpc": "2.0", "id": id_, "result": result}


def dispatch(msg):
    """One JSON-RPC request (not a notification) -> response object."""
    id_ = msg.get("id")
    method = msg.get("method")
    prm = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if method == "initialize":
        from . import __version__
        return _result(id_, {"protocolVersion": PROTOCOL_VERSION,
                             "capabilities": {"tools": {"listChanged": False}},
                             "serverInfo": {"name": "FreeGAD", "version": __version__},
                             "instructions": INSTRUCTIONS})
    if method == "ping":
        return _result(id_, {})
    if method == "tools/list":
        return _result(id_, {"tools": _tools or build_tools()})
    if method == "tools/call":
        name = prm.get("name")
        if not isinstance(name, str) or not _known(name):
            return _error(id_, -32602, "unknown tool: %s" % name)
        args = prm.get("arguments") if isinstance(prm.get("arguments"), dict) else {}
        return _result(id_, call_tool(name, args))
    return _error(id_, -32601, "method not found: %s" % method)


def _authorized(header):
    if not header or not _token:
        return False
    prefix = "bearer "
    if not header[:len(prefix)].lower() == prefix:
        return False
    return hmac.compare_digest(header[len(prefix):].strip().encode("utf-8"), _token.encode("utf-8"))


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = IO_TIMEOUT_S
    server_version = "FreeGAD-MCP"
    sys_version = ""

    def log_message(self, fmt, *args):      # no access log on stderr
        pass

    def _reply(self, code, body="", ctype="text/plain", extra=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        if data:
            self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)
        self.close_connection = True

    def _gatekeep(self):
        """Common checks; True when the request may proceed."""
        path = self.path.split("?")[0].rstrip("/")
        if path != ENDPOINT:
            self._reply(404, "FreeGAD MCP server: the endpoint is " + ENDPOINT)
            return False
        # A browser page cannot reach this server: loopback plus a token, and no cross-origin requests at all.
        if self.headers.get("Origin") is not None:
            self._reply(403, "cross-origin requests are not accepted")
            return False
        if not _authorized(self.headers.get("Authorization")):
            self._reply(401, "missing or wrong bearer token (see FreeGAD > Claude Code… in FreeCAD)",
                        extra={"WWW-Authenticate": "Bearer"})
            return False
        return True

    def do_GET(self):
        if self._gatekeep():
            self._reply(405, "no server-initiated stream", extra={"Allow": "POST, DELETE"})

    def do_DELETE(self):
        if self._gatekeep():
            self._reply(200, "")                  # no sessions: nothing to end

    def do_POST(self):
        if not self._gatekeep():
            return
        body = self._read_body()
        if body is None:
            self._reply(400, "bad request")
            return
        try:
            node = json.loads(body.decode("utf-8"))
        except Exception as ex:
            self._reply(200, json.dumps(_error(None, -32700, "parse error: %s" % ex)), "application/json")
            return
        if not isinstance(node, dict):
            self._reply(200, json.dumps(_error(None, -32600,
                                               "batches are not supported" if isinstance(node, list) else "invalid request")),
                        "application/json")
            return
        if node.get("id") is None or node.get("method") is None:
            self._reply(202, "")                  # notifications and client responses get no body
            return
        try:
            resp = dispatch(node)
        except Exception as ex:
            resp = _error(node.get("id"), -32603, "internal error: %s" % ex)
        self._reply(200, json.dumps(resp, ensure_ascii=False), "application/json")

    def _read_body(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return self._read_chunked()
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if n < 0 or n > MAX_BODY:
            return None
        return self.rfile.read(n) if n else b""

    def _read_chunked(self):
        """Minimal chunked decoder (Node's fetch sends Content-Length, but a proxy might not)."""
        out = bytearray()
        while True:
            line = self.rfile.readline(1024)
            if not line:
                return None
            size = line.split(b";", 1)[0].strip()
            try:
                n = int(size, 16)
            except ValueError:
                return None
            if n == 0:
                while True:                        # trailers until the blank line
                    t = self.rfile.readline(1024)
                    if not t or t in (b"\r\n", b"\n"):
                        break
                return bytes(out)
            out += self.rfile.read(n)
            self.rfile.readline(1024)              # CRLF after the chunk
            if len(out) > MAX_BODY:
                return None


def _log(text):
    try:
        import FreeCAD as App
        App.Console.PrintMessage("FreeGAD " + text + "\n")
    except Exception:
        pass
