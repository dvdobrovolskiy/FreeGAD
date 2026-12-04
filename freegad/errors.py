# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Turns a failed request into something the user can act on: what is wrong and which button fixes it,
followed by the server's own words.

Covers the failures seen most in the field - a model name the service does not have, a base URL that is
not an API, a key that belongs to another service, no credits, rate limits, a conversation larger than the
model's context, timeouts, a local server that is not ready. Anything else is shown as it came.
"""
import http.client
import re
import socket
import ssl
import urllib.error
from urllib.parse import urlparse

from . import config as config_mod
from .client import ApiError


def describe(cfg, ex):
    """Markdown for the chat: the explanation plus the raw reply, or just the raw message when nothing is
    known about it."""
    raw = str(ex) if ex is not None else ""
    try:
        hint = _hint(cfg, ex)
    except Exception:
        hint = None
    if not hint:
        return raw
    return hint + "\n\n> " + _one_line(raw, 400)


def key_mismatch(provider, key, base_url):
    """A key that visibly belongs to another service than the one it is sent to (most keys carry a prefix).
    None when nothing can be told. Markdown; see plain() for dialogs."""
    key = (key or "").strip()
    if not key:
        return None
    if config_mod.normalize_provider(provider) != config_mod.PROVIDER_OPENAI:
        if config_mod.looks_like_anthropic_key(key):
            return None
        return ("The saved key is not an Anthropic key (those start with `sk-ant-`). Open **Settings** and either paste an "
                "Anthropic key, or choose *OpenAI-compatible* and enter the base URL of the service this key belongs to.")

    host = _host(base_url)
    if config_mod.looks_like_anthropic_key(key):
        return ("This is an Anthropic key, but requests go to `%s`. Open **Settings** and switch the provider "
                "to Anthropic." % host)
    or_key, or_host = key.startswith("sk-or-"), host.endswith("openrouter.ai")
    if or_key and not or_host:
        return ("The saved key is an OpenRouter key (`sk-or-…`), but requests go to `%s`. Open **Settings** and set the "
                "base URL to `https://openrouter.ai/api/v1` (model ids there look like `openai/gpt-5`)." % host)
    if or_host and not or_key:
        return ("Requests go to OpenRouter, but the saved key is not an OpenRouter key (those start with `sk-or-`). "
                "Open **Settings** and paste an OpenRouter key, or enter the base URL of the service your key "
                "belongs to.")
    if key.startswith("gsk_") and "groq" not in host:
        return ("The saved key is a Groq key (`gsk_…`), but requests go to `%s`. Open **Settings** and set the "
                "base URL to `https://api.groq.com/openai/v1`." % host)
    if key.startswith("AIza") and "googleapis" not in host:
        return ("The saved key is a Google AI key (`AIza…`), but requests go to `%s`. Open **Settings** and set the "
                "base URL to `https://generativelanguage.googleapis.com/v1beta/openai`." % host)
    return None


def plain(markdown):
    """Markdown hint -> plain text for labels and message boxes."""
    return None if markdown is None else markdown.replace("**", "").replace("`", "").replace("*", "")


# ------------------------------------------------------------------ classification

def _has(low, *words):
    return any(w in low for w in words)


def _network_hint(ex, openai, base_url, host, local):
    reason = getattr(ex, "reason", None) if isinstance(ex, urllib.error.URLError) else ex
    if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
        return ("No answer from `%s` for 10 minutes, so the request was dropped. " % host) + (
            "The local model is too slow for this request: use a smaller model, a shorter conversation (**Reset**) "
            "or a lower **Effort**." if local else "Try again; a lower **Effort** makes the model answer sooner.")
    if isinstance(reason, ssl.SSLError):
        return ("The secure connection to `%s` could not be verified. A proxy or antivirus that inspects HTTPS "
                "traffic is the usual cause - ask your administrator, or try another network." % host)
    if isinstance(reason, ConnectionRefusedError) or (local and isinstance(reason, OSError)):
        return ("Nothing answers at `%s`. " % base_url) + (
            "Start the local server (LM Studio: *Developer → Start server*; Ollama: `ollama serve`) and load a model."
            if local else "Check the base URL in **Settings**.")
    if isinstance(reason, socket.gaierror):
        return ("Cannot find the server `%s`. Check the internet connection (VPN, proxy, DNS)" % host) + (
            " and the base URL in **Settings**." if openai else ".")
    if isinstance(reason, (OSError, http.client.HTTPException)):
        return "The connection to `%s` failed or broke off. Check the internet connection and try again." % host
    return None


def _hint(cfg, ex):
    if ex is None or cfg is None:
        return None
    openai = cfg.is_openai
    base_url = cfg.openai_base_url if openai else "https://api.anthropic.com"
    host, model = _host(base_url), cfg.model or ""
    local = host in ("localhost", "127.0.0.1", "::1") or host.startswith("192.168.")

    if not isinstance(ex, ApiError):
        # network failures only: any other OSError (a file, a permission) is not about the connection
        if isinstance(ex, (urllib.error.URLError, TimeoutError, socket.timeout, socket.gaierror, ConnectionError,
                           ssl.SSLError, http.client.HTTPException)):
            return _network_hint(ex, openai, base_url, host, local)
        return None

    st = ex.status
    d = str(ex.detail or "").strip()
    low = d.lower()
    html = low.startswith("<") or "<html" in low or "<!doctype" in low

    # -- the address is not an API at all
    if ex.not_api or (st in (404, 405) and (html or not d or _has(low, "page not found", "invalid url"))):
        if not openai:
            return None
        tip = "" if base_url.lower().endswith("/v1") or host.endswith("googleapis.com") \
            else " Most services need the address to end with `/v1`."
        what = "a web page" if html else '"method not allowed"' if st == 405 else '"not found"'
        return ("The base URL `%s` is not an OpenAI-compatible API: it answered with %s.%s Open **Settings** and enter "
                "the API address of your service, for example `https://api.openai.com/v1`, "
                "`https://openrouter.ai/api/v1`, `http://localhost:1234/v1` (LM Studio) or "
                "`http://localhost:11434/v1` (Ollama)." % (base_url, what, tip))

    # -- the conversation is out of step (should not happen any more; old conversations can still carry it)
    if "no tool output found" in low or ("tool_use" in low and "tool_result" in low):
        return "The conversation got out of step with the server. Click **Reset** to start a new one."

    # -- keys
    if st == 401 or _has(low, "missing authentication", "invalid x-api-key", "incorrect api key"):
        return key_mismatch(cfg.provider, cfg.api_key, base_url) or (
            "The API key was rejected by `%s`. Open **Settings** and paste a valid key for this service" % host
            + (" (or fix the base URL if it is not the one the key belongs to)." if openai else "."))
    if "not scoped to a workspace" in low:
        return ("This Anthropic key is not tied to a workspace, so the API refuses it. Create an ordinary API key inside "
                "a workspace at https://console.anthropic.com/settings/keys and enter it in **Settings**.")
    if "country, region, or territory" in low:
        return ("`%s` does not serve your region. Use a VPN, or a service that is available to you "
                "(for example OpenRouter: base URL `https://openrouter.ai/api/v1`, its own key)." % host)

    # -- money
    if st == 402 or _has(low, "credits", "credit balance", "insufficient balance", "insufficient_quota",
                         "exceeded your current quota", "billing"):
        s = ("The account behind this key has no credits left at `%s`. Top it up there, or use another key or "
             "service (**Settings**)." % host)
        if "fewer max_tokens" in low:
            s += (" The balance may still cover a shorter answer: lower **Max tokens** in **Settings** (now %s)."
                  % cfg.max_tokens)
        return s

    # -- attachments
    if "failed to download file" in low or (st == 400 and "file" in low and _has(low, "unsupported", "not supported")):
        return ("`%s` does not accept PDF attachments for this model. Attach the pages as images instead, or use a "
                "service that reads PDFs (OpenAI, OpenRouter, Anthropic). If the PDF is already in the conversation, "
                "click **Reset** first." % host)

    # -- a local server that is not ready
    if _has(low, "model unloaded", "no models loaded"):
        return ("The local server has no model loaded%s. Load the model again in LM Studio; switch off auto-unload "
                "if it keeps happening." % (" (it was unloaded while the request ran)" if "unloaded" in low else ""))
    if _has(low, "does not support tools", "tool use is not supported", "function calling is not"):
        return ("Model `%s` cannot call tools, and FreeGAD needs tools to read and change the document. "
                "Pick a model with tool (function calling) support in **Settings**." % model)

    # -- too much text for the model
    if _has(low, "context size", "context length", "context_length", "context window", "accepts at most",
            "maximum context", "prompt is too long", "too many tokens"):
        return ("The conversation no longer fits into the context window of `%s`. Click **Reset** to start a new "
                "conversation, or choose a model with a larger context in **Settings**." % model) + (
            " A local server also needs a context length of at least 16k set when the model is loaded - "
            "FreeGAD's own instructions take several thousand tokens." if local else "")
    if st == 413 or ("request too large" in low and "tokens per minute" in low):
        return ("This request is larger than the tokens-per-minute limit of your plan at `%s` (FreeGAD's instructions "
                "alone take several thousand tokens). Use a model or plan with a higher limit; **Reset** shortens "
                "the conversation." % host)

    # -- the model name
    about_model = "model" in low or "模型" in low
    retired = _has(low, "decommissioned", "no longer available")
    if (not openai and st == 404) or "decommissioned" in low or (
            st in (400, 403, 404) and about_model and _has(
                low, "not exist", "not found", "not available", "not supported", "no longer available",
                "have access", "valid model", "unknown model", "无权", "不支持")):
        s = ("Model `%s` has been retired by `%s`." if retired else
             "Model `%s` is not available at `%s` with this key.") % (model, host)
        s += " Open **Settings** and enter a model id exactly as this service spells it"
        if not openai:
            return s + ", for example `%s`." % config_mod.DEFAULT_MODEL
        if host.endswith("openrouter.ai"):
            return s + (" - OpenRouter ids include the vendor, e.g. `openai/gpt-5` or `anthropic/claude-opus-4.8` "
                        "(https://openrouter.ai/models).")
        if host == "api.openai.com" and "/" in model:
            return s + " - on api.openai.com ids have no vendor prefix: `gpt-5`, not `openai/gpt-5`."
        return s + " (the service lists its models at `%s/models`)." % base_url

    # -- limits and outages
    if st == 429:
        return ("Rate limit reached at `%s`. Wait a minute and try again. Free plans allow very few requests, "
                "and one FreeGAD question takes several." % host)
    if st in (524, 504, 408):
        return ("`%s` (or a proxy in front of it) gave up waiting for the model. Try again; a lower **Effort** makes "
                "the model answer sooner." % host)
    if isinstance(st, int) and st >= 500:
        return ("`%s` is overloaded or has an internal problem (HTTP %d). Try again in a minute, or choose another "
                "model in **Settings**." % (host, st))
    return None


def _host(url):
    try:
        return (urlparse((url or "").strip()).hostname or (url or "").strip()).lower()
    except Exception:
        return (url or "").strip()


def _one_line(s, limit):
    s = re.sub(r"\s+", " ", s or "").strip()
    return s[:limit] + "…" if len(s) > limit else s
