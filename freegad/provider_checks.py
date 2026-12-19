# SPDX-License-Identifier: AGPL-3.0-or-later
"""Non-generating setup checks and bounded, content-free provider diagnostics."""
import contextlib
import contextvars
import datetime
import email.utils
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def endpoint_problem(root):
    try:
        u = urllib.parse.urlsplit(root)
        _ = u.port
        if not u.hostname or u.scheme not in ("http", "https") or u.username is not None or u.query or u.fragment:
            raise ValueError()
    except (ValueError, TypeError):
        return "Enter an HTTP(S) API root without credentials, query or fragment."
    if u.path.rstrip("/").lower().endswith(("/models", "/responses", "/messages", "/completions")):
        return "Use the API root. The plugin appends /chat/completions."
    path = {"api.openai.com": "/v1", "openrouter.ai": "/api/v1"}.get(u.hostname)
    if path and u.path.rstrip("/") != path:
        return "Use https://" + u.hostname + path + " as the API root."
    return None


def verify(key, provider, root, model=None, timeout=15, workspace=None, workspace_hint=None):
    if not key or not key.isascii() or not key.isprintable():
        return False, "Enter a valid API key."
    if provider not in ("anthropic", "openai"):
        return False, "Select a supported provider."
    anthropic = provider == "anthropic"
    root = "https://api.anthropic.com/v1" if anthropic else root.rstrip("/")
    problem = endpoint_problem(root)
    if problem:
        return False, problem
    host = urllib.parse.urlsplit(root).hostname
    if key.startswith("sk-ant-") != anthropic:
        return False, "Select the provider that issued this key. Anthropic keys start with sk-ant-."
    if key.startswith("sk-or-") and host != "openrouter.ai":
        return False, "Set the OpenRouter root to https://openrouter.ai/api/v1."
    if model is not None and (not model.strip() or len(model) > 256 or not model.isprintable()):
        return False, "Enter a valid model ID."
    single = anthropic and model is not None
    url = root + "/models" + ("/" + urllib.parse.quote(model, safe="") if single else "")
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01"} if anthropic else {"Authorization": "Bearer " + key}
    if anthropic and workspace:
        headers["anthropic-workspace-id"] = workspace
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as response:
            data = json.loads(response.read(8 * 1024 * 1024))
    except urllib.error.HTTPError as ex:
        with ex:
            if anthropic and workspace_hint and ex.code in (400, 404) and b"workspace" in ex.read(8192).lower():
                return False, workspace_hint if not workspace else "Check the Anthropic workspace ID and key."
        if ex.code == 404 and single:
            return False, "Model unavailable (404). Verify the Anthropic model ID and access."
        return False, {401: "Authentication failed (401). Check the provider and key.",
                       403: "Catalog access denied (403). Check project permissions.",
                       404: "Model unverified. Check the API root or support for GET /models.",
                       405: "Model unverified. This service may not support GET /models.",
                       429: "Model lookup rate limited (429). Try again later."}.get(
                       ex.code, "Cannot verify the model (HTTP %d)." % ex.code)
    except (ValueError, UnicodeError):
        return False, "Invalid catalog response. Check the API root."
    except Exception as exc:
        return False, "Cannot reach the model endpoint (%s)." % type(exc).__name__
    rows = [data] if single else data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        return False, "Missing or empty provider catalog. Model unverified."
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            continue
        if single or model is None or row["id"] == model:
            supported = row.get("supported_parameters")
            if isinstance(supported, list) and supported and "tools" not in supported:
                return False, "Choose a model that advertises tool calling."
            return True, "Model listed. Generation access and credit were not tested."
    if host == "openrouter.ai" and model and "/" not in model:
        return False, "Use a provider-prefixed OpenRouter model ID, e.g. openai/gpt-5."
    return False, "Model not listed. Check its exact ID, provider and access. Some servers hide aliases."


def chat_reply(data, error_type):
    choices = data.get("choices") if isinstance(data, dict) else None
    if not (isinstance(choices, list) and choices and isinstance(choices[0], dict)
            and isinstance(choices[0].get("message"), dict)):
        raise error_type(200, "Missing Chat Completions message")
    return data


def retry_wait(status, body, after=None):
    """Call only for HTTP rejections, never after accepting a response stream."""
    if status not in (429, 503, 529) or any(t in str(body).lower() for t in
            ("insufficient_quota", "insufficient quota", "billing", "credit", "balance", "daily limit")):
        return None
    if after is None:
        return 1.0
    try:
        delay = float(after)
    except (ValueError, TypeError):
        try:
            delay = (email.utils.parsedate_to_datetime(after) - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0., delay) if math.isfinite(delay) and delay <= 5 else None


_active = contextvars.ContextVar("gad_request", default=None)


def retrying():
    state = _active.get()
    if state is not None:
        state["retries"] += 1


def begin(cfg, metrics):
    try:
        host = urllib.parse.urlsplit(getattr(cfg, "openai_base_url", "")).hostname
    except ValueError:
        host = None
    kind = "anthropic" if getattr(cfg, "provider", None) == "anthropic" else {
        "api.openai.com": "openai", "openrouter.ai": "openrouter", "localhost": "local",
        "127.0.0.1": "local", "::1": "local", None: "invalid"}.get(host, "custom")
    metrics.diagnostics = {"endpoint_kind": kind, "phase": "response", "retries": 0}


def category(exc):
    status = getattr(exc, "status", None)
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError):
        return "network"
    text = str(getattr(exc, "body", "")).lower()
    if "quota" in text or "credit" in text or "billing" in text:
        return "quota"
    if status == 404 and "model" in text:
        return "model_unavailable"
    if status == 400 and "context" in text:
        return "context"
    if status == 400 and any(k in text for k in ("tool_choice", "function calling", "tools are not supported")):
        return "tools_unsupported"
    return {200: "invalid_response", 400: "request", 401: "authentication", 402: "quota",
            403: "permission", 404: "route_or_model", 405: "route_or_model", 429: "rate_limit"}.get(
        status, "upstream" if isinstance(status, int) and status >= 500 else "exception")


@contextlib.contextmanager
def request(metrics):
    state = metrics.diagnostics
    state["phase"] = "provider"
    token = _active.set(state)
    start = time.monotonic()
    try:
        yield
    except Exception as exc:
        state.update(issue=category(exc), failed_api_ms=round((time.monotonic() - start) * 1000))
        raise
    else:
        state["phase"] = "response"
    finally:
        _active.reset(token)


def reply(metrics, response):
    metrics.stop_reason = response.get("stop_reason")
    metrics.final_text = any(isinstance(b, dict) and b.get("type") == "text" and
                             str(b.get("text") or "").strip() for b in response.get("content") or [])


def outcome(metrics, error, stopped=False):
    if not error and not stopped and any(t.get("ok") is False for t in metrics.tools):
        done = getattr(metrics, "stop_reason", None) == "end_turn" and getattr(metrics, "final_text", False)
        metrics.diagnostics["tool_outcome"] = "completed" if done else "unresolved"
        return "ToolFailure"
    return error
