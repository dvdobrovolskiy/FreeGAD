# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Minimal raw-HTTP LLM clients (stdlib only).

FreeCAD ships its own embedded Python, where installing SDKs is unreliable, so - like AutoGAD -
the addon talks to the APIs directly with urllib.

The agent speaks the Anthropic Messages shape everywhere (system blocks, tool_use / tool_result
blocks, usage.input_tokens ...). ClaudeClient sends that as-is; OpenAIClient translates it to the
OpenAI Chat Completions shape (OpenAI, OpenRouter, any compatible server) and the response back,
so the agent loop is provider-agnostic. make_client(cfg) picks the one the config selects.
"""
import json
import re
import urllib.error
import urllib.request

from .provider_messages import (_map_effort, _translate_message, _translate_response,
                                _translate_usage, anthropic_messages)
from . import config as config_mod

API_URL = "https://api.anthropic.com/v1/messages"
MODELS_URL = "https://api.anthropic.com/v1/models"
API_VERSION = "2023-06-01"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# A socket timeout, so it limits silence, not the whole request: a streamed reply may run for as long
# as it keeps coming, and a reply sent in one piece has this long to start.
TIMEOUT_S = 600


def _error_message(body):
    """The server's own words out of an error body ({"error": {"message": ..}}, also wrapped in a list)."""
    try:
        j = json.loads(body)
        if isinstance(j, list) and j:
            j = j[0]
        err = j.get("error")
        return (err.get("message") if isinstance(err, dict) else err) or body
    except Exception:
        return body


def _error_status(error, fallback):
    """HTTP-like code inside an error object ({"error": {"code": 429, ..}}), else `fallback`."""
    try:
        code = int(error.get("code"))
        if 400 <= code <= 599:
            return code
    except Exception:
        pass
    return fallback


class ApiError(Exception):
    """The API answered, but not with a usable reply: an HTTP error, or a 2xx whose body is not an API
    answer (`not_api`: a web page, an empty stream). str() keeps the classic "<api> API <status>: <server
    text>" form that telemetry groups by; errors.describe() turns it into something the user can act on."""

    def __init__(self, status, body, api="", not_api=False, detail=None):
        self.status = status
        self.body = body
        self.api = api
        self.not_api = not_api
        self.detail = _error_message(body) if detail is None else detail
        super().__init__("%sAPI %s: %s" % (api + " " if api else "", status, self.detail))


def _open(url, headers, body, api, timeout=TIMEOUT_S):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    req.add_header("Content-Type", "application/json")
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        try:
            txt = e.read().decode("utf-8", "replace")
        except Exception:
            txt = str(e)
        raise ApiError(e.code, txt, api) from None


def _parse_reply(text, status, api):
    """A 2xx body that is one JSON reply - or is not: a web page behind a wrong base URL, an error
    wrapped in 200, an event stream sent under another content type."""
    text = text or ""
    if text.lstrip().startswith("data:"):
        reply = _StreamReply(api)
        for line in text.splitlines():
            if not reply.feed(line):
                break
        return reply.to_reply()
    try:
        o = json.loads(text)
    except Exception:
        o = None
    if not isinstance(o, dict):
        head = re.sub(r"\s+", " ", text).strip()
        raise ApiError(status, text, api, not_api=True,
                       detail="the reply is not JSON: " + (head[:120] + "…" if len(head) > 120 else head))
    if o.get("error") and not o.get("choices") and "content" not in o:
        raise ApiError(_error_status(o["error"], status), text, api)
    return o


def _post(url, headers, body, api=""):
    with _open(url, headers, body, api) as resp:
        return _parse_reply(resp.read().decode("utf-8", "replace"), resp.status, api)


def _post_stream(url, headers, body, api=""):
    """Server-sent events -> one reply object. Every line read, keep-alive comments included, restarts
    the socket timeout, so a slow model is fine and only a silent connection is dropped."""
    with _open(url, headers, body, api) as resp:
        if "event-stream" not in (resp.headers.get("Content-Type") or "").lower():
            # a server that ignores "stream" and answers in one piece
            return _parse_reply(resp.read().decode("utf-8", "replace"), resp.status, api)
        reply = _StreamReply(api)
        for raw in resp:
            if not reply.feed(raw.decode("utf-8", "replace").rstrip("\r\n")):
                break
        return reply.to_reply()


class _StreamReply:
    """Folds Chat Completions stream chunks back into the shape of a reply that came in one piece."""

    def __init__(self, api):
        self.api = api
        self.text, self.refusal = [], []
        self.calls = []            # {"id", "name", "args": [pieces]}
        self.by_index = {}
        self.model = self.finish = self.usage = None
        self.any = False

    def feed(self, line):
        """One line of the stream. False once the server said it is done."""
        # blank separators, ": keep-alive" comments and "event:" lines carry nothing
        if not line.startswith("data:"):
            return True
        data = line[5:].strip()
        if not data:
            return True
        if data == "[DONE]":
            return False
        try:
            chunk = json.loads(data)
        except Exception:
            return True
        if not isinstance(chunk, dict):
            return True
        if chunk.get("error"):
            raise ApiError(_error_status(chunk["error"], 500), data, self.api)

        self.model = self.model or chunk.get("model")
        if isinstance(chunk.get("usage"), dict):
            self.usage = chunk["usage"]
        elif self.usage is None and isinstance((chunk.get("x_groq") or {}).get("usage"), dict):
            self.usage = chunk["x_groq"]["usage"]

        choice = (chunk.get("choices") or [None])[0]
        if not isinstance(choice, dict):
            return True
        if choice.get("finish_reason"):
            self.finish = choice["finish_reason"]
            self.any = True
        delta = choice.get("delta") or choice.get("message")
        if not isinstance(delta, dict):
            return True

        content = delta.get("content")
        if isinstance(content, list):
            content = "".join(p.get("text") or "" for p in content if isinstance(p, dict) and p.get("type") == "text")
        if content and isinstance(content, str):
            self.text.append(content)
            self.any = True
        if delta.get("refusal"):
            self.refusal.append(str(delta["refusal"]))
            self.any = True

        for tc in delta.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            tid, index = tc.get("id"), tc.get("index")
            # Pieces of one call share an index and only the first carries the id. Servers that send whole
            # calls may omit the index or repeat it, so a different id always starts a new call.
            if isinstance(index, int):
                call = self.by_index.get(index)
            else:
                call = self.calls[-1] if self.calls else None
            if call is None or (tid and call["id"] and call["id"] != tid):
                call = {"id": None, "name": None, "args": []}
                self.calls.append(call)
                if isinstance(index, int):
                    self.by_index[index] = call
            if tc.get("extra_content") is not None:
                call["extra_content"] = tc["extra_content"]
            if tid:
                call["id"] = tid
            if fn.get("name"):
                call["name"] = fn["name"]
            args = fn.get("arguments")
            if isinstance(args, str):
                call["args"].append(args)
            elif args is not None:
                call["args"].append(json.dumps(args))
            self.any = True
        return True

    def to_reply(self):
        if not self.any:
            raise ApiError(200, "", self.api, detail="the server closed the stream without an answer")
        msg = {"content": "".join(self.text)}
        if self.refusal:
            msg["refusal"] = "".join(self.refusal)
        if self.calls:
            msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                  "function": {"name": c["name"], "arguments": "".join(c["args"])}}
                                 for c in self.calls]
            for call, source in zip(msg["tool_calls"], self.calls):
                if "extra_content" in source:
                    call["extra_content"] = source["extra_content"]
        reply = {"model": self.model,
                 "choices": [{"message": msg,
                              "finish_reason": self.finish or ("tool_calls" if self.calls else "stop")}]}
        if self.usage is not None:
            reply["usage"] = self.usage
        return reply


def repair_history(history):
    """Both APIs reject a conversation in which a tool call has no result right after it, and they keep
    rejecting it on every later question. A turn that broke off between the call and its result (a failed
    request, an exception) leaves exactly that behind, so the gap is closed with a result saying so.
    Edits `history` in place; returns the number of assistant turns repaired."""
    repaired = 0
    i = 0
    while i < len(history):
        msg = history[i]
        i += 1
        if msg.get("role") != "assistant" or not isinstance(msg.get("content"), list):
            continue
        missing = [b.get("id") for b in msg["content"] if b.get("type") == "tool_use" and b.get("id")]
        if not missing:
            continue
        nxt = history[i] if i < len(history) else None
        follows = nxt is not None and nxt.get("role") == "user"
        answers = nxt.get("content") if follows else None
        if isinstance(answers, list):
            done = {b.get("tool_use_id") for b in answers if b.get("type") == "tool_result"}
            missing = [t for t in missing if t not in done]
        if not missing:
            continue
        if follows and not isinstance(answers, list):
            # a plain-text question follows: it becomes a block so the results can stand in front of it
            answers = [{"type": "text", "text": answers or ""}]
            nxt["content"] = answers
        elif not follows:
            answers = []
            history.insert(i, {"role": "user", "content": answers})
        answers[0:0] = [{"type": "tool_result", "tool_use_id": t, "is_error": True,
                         "content": "Error: the turn was interrupted before this result was recorded; the tool may "
                                    "or may not have run. Check the document before repeating the action."}
                        for t in missing]
        repaired += 1
    return repaired


def _with_cache_breakpoint(messages):
    """Copy of `messages` with cache_control on the last block of the last message.

    The system prompt carries one breakpoint (document snapshot); this adds a second on the
    conversation tail, so each tool-use iteration re-reads the growing history from cache
    (10% of the input price) instead of paying full price for it again."""
    if not messages:
        return messages
    out = list(messages)
    last = dict(out[-1])
    content = last.get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    elif isinstance(content, list):
        content = [dict(b) for b in content]
    else:
        return messages
    if content:
        content[-1] = dict(content[-1])
        content[-1]["cache_control"] = {"type": "ephemeral"}
    last["content"] = content
    out[-1] = last
    return out


# ------------------------------------------------------------------ Anthropic

class ClaudeClient:
    def __init__(self, cfg):
        self.cfg = cfg

    def _headers(self):
        h = {"x-api-key": self.cfg.api_key, "anthropic-version": API_VERSION}
        if self.cfg.fallbacks:
            h["anthropic-beta"] = FALLBACK_BETA
        return h

    def create_message(self, system, messages, tools):
        body = {
            "model": self.cfg.model,
            "max_tokens": self.cfg.max_tokens,
            "system": system,
            "messages": _with_cache_breakpoint(anthropic_messages(messages)),
            "tools": tools,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self.cfg.effort},
        }
        if self.cfg.fallbacks:
            # Server-side refusal fallback: if a safety classifier declines the request,
            # Anthropic re-runs it on the recommended substitute model instead of refusing.
            body["fallbacks"] = "default"
        return _post(API_URL, self._headers(), body, "Claude")


# ------------------------------------------------------------------ OpenAI-compatible

# Anthropic models cache nothing unless told where the reusable prefix ends, and through OpenRouter that
# takes a cache_control mark on a text part. Two marks: the system prompt (instructions + document snapshot)
# and the latest user message, so every tool iteration of a turn re-reads the earlier conversation at the
# cached price instead of paying for it in full each time.
def _cached_text(text):
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]


def _cache_key(system):
    """Stable id of a conversation's reusable prefix: the first two system blocks (persona + document
    snapshot). The later blocks (memory notes, history excerpt) change between turns and are left out."""
    import hashlib
    head = "\n".join((b.get("text") or "") for b in system[:2])
    return "freegad-" + hashlib.sha1(head.encode("utf-8")).hexdigest()[:16]


def _mark_last_user_message(msgs):
    for m in reversed(msgs):
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if isinstance(content, str):
            m["content"] = _cached_text(content)
        elif isinstance(content, list):
            for i in range(len(content) - 1, -1, -1):
                if content[i].get("type") == "text":
                    content[i] = dict(content[i], cache_control={"type": "ephemeral"})
                    break
        return


class OpenAIClient:
    def __init__(self, cfg):
        self.cfg = cfg
        base = config_mod.normalize_base_url(cfg.openai_base_url or config_mod.DEFAULT_OPENAI_BASE_URL)
        self.url = base + "/chat/completions"
        self.openrouter = "openrouter.ai" in base.lower()
        self.api = "OpenRouter" if self.openrouter else "OpenAI-compatible"      # name used in error messages
        self.no_reasoning = False                          # server rejected reasoning_effort
        self.use_max_tokens = "api.openai.com" not in base.lower()   # vs max_completion_tokens
        # OpenAI routes requests with the same prompt_cache_key to the same cache; one key per conversation
        # (persona + document snapshot) keeps the tool iterations of a turn hitting it. Other servers get none.
        self.prompt_cache_key = "api.openai.com" in base.lower()
        self.stream = bool(getattr(cfg, "stream", True))   # read the reply as server-sent events; off once a server refused that
        # Anthropic models behind OpenRouter cache only what is marked for it
        self.cache_control = self.openrouter and str(cfg.model or "").lower().startswith("anthropic/")

    def _body(self, system, messages, tools, stream=False):
        msgs = []
        sys_text = "\n\n".join(b.get("text") for b in system if b.get("text"))
        if sys_text:
            msgs.append({"role": "system", "content": _cached_text(sys_text) if self.cache_control else sys_text})
        for m in messages:
            _translate_message(m, msgs)
        if self.cache_control:
            _mark_last_user_message(msgs)
        body = {"model": self.cfg.model, "messages": msgs,
                ("max_tokens" if self.use_max_tokens else "max_completion_tokens"): self.cfg.max_tokens}
        if tools:
            body["tools"] = [{"type": "function",
                              "function": {"name": t.get("name"), "description": t.get("description") or "",
                                           "parameters": t.get("input_schema") or {"type": "object"}}}
                             for t in tools]
        if not self.no_reasoning:
            body["reasoning_effort"] = _map_effort(self.cfg.effort)
        if self.prompt_cache_key and sys_text:
            body["prompt_cache_key"] = _cache_key(system)
        if self.openrouter:
            body["usage"] = {"include": True}        # returns usage.cost in USD
        if stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}     # token counts in the last chunk
        return body

    def _adapt(self, low, streamed):
        """A 400 that names a parameter this server does not take: stop sending it. True = worth another try."""
        if streamed and re.search(r"\bstream", low):
            self.stream = False
            return True
        if self.prompt_cache_key and "prompt_cache_key" in low:
            self.prompt_cache_key = False
            return True
        if self.cache_control and "cache_control" in low:
            self.cache_control = False
            return True
        # "reasoning_effort is not supported" (OpenAI style), "does not support thinking" (Ollama)
        if not self.no_reasoning and ("reasoning" in low or "thinking" in low):
            self.no_reasoning = True
            return True
        if "max_tokens" in low or "max_completion_tokens" in low:
            self.use_max_tokens = not self.use_max_tokens
            return True
        return False

    def create_message(self, system, messages, tools):
        headers = {"Authorization": "Bearer " + (self.cfg.api_key or "")}
        if self.openrouter:
            headers["X-Title"] = "FreeGAD"
            # OpenRouter app attribution: lists FreeGAD on openrouter.ai rankings / model "Apps" tabs
            headers["HTTP-Referer"] = "https://dobrovolskiy.com/work/freegad"
        attempt = 0
        while True:
            stream = self.stream
            body = self._body(system, messages, tools, stream)
            try:
                post = _post_stream if stream else _post
                return _translate_response(post(self.url, headers, body, self.api))
            except ApiError as e:
                # Compatible servers differ in which parameters they accept; adapt and retry once each.
                if e.status == 400 and attempt < 4 and self._adapt(str(e.detail).lower(), stream):
                    attempt += 1
                    continue
                raise


def make_client(cfg):
    return OpenAIClient(cfg) if cfg.is_openai else ClaudeClient(cfg)


def verify_api_key(api_key, provider=config_mod.PROVIDER_ANTHROPIC, base_url=None, timeout=20):
    """Cheap key check: GET /models. Returns (ok, message)."""
    openai = config_mod.normalize_provider(provider) == config_mod.PROVIDER_OPENAI
    root = config_mod.normalize_base_url(base_url or config_mod.DEFAULT_OPENAI_BASE_URL)
    if openai:
        url = root + "/models"
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", "Bearer " + api_key)
    else:
        url = MODELS_URL + "?limit=1"
        req = urllib.request.Request(url, method="GET")
        req.add_header("x-api-key", api_key)
        req.add_header("anthropic-version", API_VERSION)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return True, "API key accepted."
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            from . import errors
            mismatch = errors.plain(errors.key_mismatch(provider, api_key, root)) if e.code == 401 else None
            return False, "API key rejected (HTTP %d)." % e.code + ("\n" + mismatch if mismatch else "")
        if openai and e.code in (404, 405):
            return False, ("Could not verify the key - %s does not exist. The base URL is probably not the API "
                           "address (it usually ends with /v1)." % url)
        return False, "Unexpected HTTP %d while verifying the key." % e.code
    except Exception as ex:
        return False, "Could not reach the API: %s" % ex
