# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""%APPDATA%\\FreeGAD\\config.json

    provider          "anthropic" (default) or "openai" (any OpenAI-compatible API: OpenAI, OpenRouter, ...)
    apiKeyEnc         Anthropic key      | model         Anthropic model
    openaiApiKeyEnc   OpenAI-compat key  | openaiModel   OpenAI-compat model | openaiBaseUrl
    openaiPrices      { "<model id>": { "in": USD per 1M input tokens, "out": per 1M output, "cached": per 1M cached input } }
                      user-entered list prices for OpenAI-compatible models the addon does not know, so the
                      footer of each answer can show the money spent (OpenRouter reports the real cost instead)
    maxTokens, effort, fallbacks (Anthropic only), autoApprove, telemetry, installId, telemetryUrl
    stream            OpenAI-compatible replies are read as a stream (default true; false = one blocking reply)
    scriptTimeout     seconds a run_python script may take (0 = no limit) | memoryGuard  abort scripts
                      that eat most of the RAM (true/false)
    mcp               local MCP server for Claude Code on/off (default off) | mcpPort (7711) | mcpToken  bearer
                      token, generated on first load (see mcp.py)

Keys are stored DPAPI-encrypted for the current Windows user, never in plain text. A plain-text
"apiKey" (or the installer's apikey.pending file) is migrated to the encrypted field on first read.
If nothing is configured, ANTHROPIC_API_KEY / OPENAI_API_KEY from the environment are used.
"""
import json
import os

from . import dpapi

PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_OPENAI = "openai"

DEFAULT_MODEL = "claude-opus-5"
DEFAULT_OPENAI_MODEL = "gpt-5"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MAX_TOKENS = 16000
DEFAULT_EFFORT = "high"
DEFAULT_SCRIPT_TIMEOUT = 120      # seconds; 0 = unlimited
DEFAULT_MEMORY_GUARD = True
DEFAULT_MCP_PORT = 7712

EFFORTS = ["low", "medium", "high", "xhigh", "max"]
KNOWN_MODELS = ["claude-opus-5", "claude-fable-5", "claude-sonnet-5", "claude-opus-4-8"]
KNOWN_OPENAI_MODELS = ["gpt-5", "gpt-5-mini", "gpt-4.1", "o3",
                       "anthropic/claude-opus-4.8", "openai/gpt-5", "google/gemini-2.5-pro"]   # OpenRouter-style ids
KNOWN_BASE_URLS = [DEFAULT_OPENAI_BASE_URL, "https://openrouter.ai/api/v1"]


def normalize_provider(p):
    return PROVIDER_OPENAI if str(p or "").strip().lower() == PROVIDER_OPENAI else PROVIDER_ANTHROPIC


def normalize_base_url(url):
    """The API root as the client needs it: no trailing slash, and without the endpoint path that people
    paste along with it (".../v1/chat/completions" would otherwise be requested as
    ".../chat/completions/chat/completions")."""
    url = str(url or "").strip().rstrip("/")
    endpoint = "/chat/completions"
    if url.lower().endswith(endpoint):
        url = url[:-len(endpoint)].rstrip("/")
    return url


def is_custom_base_url(url):
    """True when the base URL was deliberately pointed at some server: not empty, not the stock OpenAI one and
    not Anthropic's. The Anthropic endpoint is fixed, so such a URL can only mean OpenAI-compatible."""
    url = str(url or "").strip().rstrip("/")
    return bool(url) and url.lower() != DEFAULT_OPENAI_BASE_URL.lower() and "anthropic.com" not in url.lower()


def looks_like_anthropic_key(key):
    """Anthropic keys always start with "sk-ant-"; anything else belongs to another API."""
    return str(key or "").strip().startswith("sk-ant-")


class ModelPrice:
    """USD per 1M tokens, entered by the user for one OpenAI-compatible model id."""

    def __init__(self, inp=0.0, out=0.0, cached=0.0):
        self.inp, self.out, self.cached = inp, out, cached     # cached = prompt-cache hits; 0 = same as inp

    def cost(self, inp, out, cache_read, cache_write):
        cached = self.cached if self.cached > 0 else self.inp
        # OpenAI-compatible APIs charge no premium for writing the cache: written tokens cost the input price
        return (inp * self.inp + out * self.out + cache_read * cached + cache_write * self.inp) / 1e6

    def to_json(self):
        return {"in": self.inp, "out": self.out, "cached": self.cached}

    @staticmethod
    def from_json(o):
        if not isinstance(o, dict):
            return None

        def num(k):
            try:
                return max(0.0, float(o.get(k) or 0))
            except Exception:
                return 0.0
        p = ModelPrice(num("in"), num("out"), num("cached"))
        return p if p.inp > 0 or p.out > 0 else None


def _read_prices(o):
    d = {}
    if isinstance(o, dict):
        for k, v in o.items():
            p = ModelPrice.from_json(v)
            if p and str(k).strip():
                d[str(k).strip().lower()] = p
    return d


def app_dir():
    base = os.environ.get("APPDATA") or os.path.expanduser("~/.config")
    return os.path.join(base, "FreeGAD")


def file_path():
    return os.path.join(app_dir(), "config.json")


def ensure_dirs():
    """Create %APPDATA%/FreeGAD, memory/ and memory/documents/ so every store is ready on first run."""
    for d in (app_dir(), os.path.join(app_dir(), "memory"), os.path.join(app_dir(), "memory", "documents")):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass


def _read_json():
    try:
        with open(file_path(), "r", encoding="utf-8") as f:
            o = json.load(f)
        return o if isinstance(o, dict) else None
    except Exception:
        return None


def _template():
    return {
        "provider": PROVIDER_ANTHROPIC,
        "apiKeyEnc": "",
        "model": DEFAULT_MODEL,
        "openaiApiKeyEnc": "",
        "openaiModel": DEFAULT_OPENAI_MODEL,
        "openaiBaseUrl": DEFAULT_OPENAI_BASE_URL,
        "maxTokens": DEFAULT_MAX_TOKENS,
        "effort": DEFAULT_EFFORT,
        "fallbacks": True,
        "autoApprove": False,
        "stream": True,
        "scriptTimeout": DEFAULT_SCRIPT_TIMEOUT,
        "memoryGuard": DEFAULT_MEMORY_GUARD,
        "telemetry": True,
        "installId": "",
        "telemetryUrl": "",
        "mcp": False,
        "mcpPort": DEFAULT_MCP_PORT,
    }


def new_mcp_token():
    """A fresh bearer token for the local MCP server (32 hex chars; the only secret a client needs)."""
    import secrets
    return secrets.token_hex(16)


def pending_key_path():
    return os.path.join(app_dir(), "apikey.pending")


def _take_pending_key():
    """The installer drops the key in a plain file - either a bare Anthropic key (old format) or JSON
    {"provider": .., "apiKey": .., "baseUrl": ..}. Returns (provider, key, base_url) once, then deletes it."""
    p = pending_key_path()
    try:
        if not os.path.exists(p):
            return None
        with open(p, "r", encoding="utf-8") as f:
            text = f.read().strip()
        try:
            os.remove(p)
        except Exception:
            pass
    except Exception:
        return None
    if not text:
        return None
    if text.startswith("{"):
        try:
            j = json.loads(text)
        except Exception:
            return None
        key = str(j.get("apiKey") or "").strip()
        if not key:
            return None
        return normalize_provider(j.get("provider")), key, str(j.get("baseUrl") or "").strip() or None
    return PROVIDER_ANTHROPIC, text, None


def _write(o):
    os.makedirs(app_dir(), exist_ok=True)
    tmp = file_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(o, f, indent=2)
    os.replace(tmp, file_path())


def _decrypt(enc):
    """(key, source) for a stored blob; (None, None) if empty or written by another Windows user."""
    enc = (enc or "").strip()
    if not enc:
        return None, None
    try:
        key = dpapi.unprotect(enc)
        return (key, "config") if key else (None, None)
    except Exception:
        return None, None


class Config:
    def __init__(self):
        self.provider = PROVIDER_ANTHROPIC
        self.anthropic_key = None
        self.anthropic_key_source = None      # "config", "env" or None
        self.openai_key = None
        self.openai_key_source = None
        self.anthropic_model = DEFAULT_MODEL
        self.openai_model = DEFAULT_OPENAI_MODEL
        self.openai_base_url = DEFAULT_OPENAI_BASE_URL
        self.max_tokens = DEFAULT_MAX_TOKENS
        self.effort = DEFAULT_EFFORT
        self.fallbacks = True
        self.auto_approve = False
        self.stream = True                    # OpenAI-compatible: streamed replies survive proxies that cut silent connections
        self.script_timeout = DEFAULT_SCRIPT_TIMEOUT
        self.memory_guard = DEFAULT_MEMORY_GUARD
        self.telemetry = True
        self.install_id = ""
        self.telemetry_url = ""
        self.openai_prices = {}               # lower-case model id -> ModelPrice
        self.mcp = False                      # local MCP server so Claude Code can drive FreeCAD (see mcp.py)
        self.mcp_port = DEFAULT_MCP_PORT
        self.mcp_token = ""                   # bearer token the client must send; generated on first load

    def price_for(self, model):
        """The user-entered price for a model id (case-insensitive; an OpenRouter "vendor/" prefix may be
        omitted in the table), or None."""
        model = str(model or "").strip().lower()
        if not model or not self.openai_prices:
            return None
        p = self.openai_prices.get(model)
        if p is None and "/" in model:
            p = self.openai_prices.get(model.split("/", 1)[1])
        return p

    # ---- views of the ACTIVE provider (what the rest of the addon uses)
    @property
    def is_openai(self):
        return self.provider == PROVIDER_OPENAI

    @property
    def provider_label(self):
        return "OpenAI-compatible" if self.is_openai else "Anthropic"

    @property
    def env_var_name(self):
        return "OPENAI_API_KEY" if self.is_openai else "ANTHROPIC_API_KEY"

    @property
    def api_key(self):
        return self.openai_key if self.is_openai else self.anthropic_key

    @property
    def api_key_source(self):
        return self.openai_key_source if self.is_openai else self.anthropic_key_source

    @property
    def model(self):
        return self.openai_model if self.is_openai else self.anthropic_model

    @property
    def has_api_key(self):
        return bool(self.api_key and self.api_key.strip())

    def key_for(self, provider):
        """(key, source) of one provider, regardless of which is active."""
        if normalize_provider(provider) == PROVIDER_OPENAI:
            return self.openai_key, self.openai_key_source
        return self.anthropic_key, self.anthropic_key_source

    @staticmethod
    def load():
        c = Config()
        ensure_dirs()
        o = _read_json()
        if o is None:
            o = _template()
            try:
                _write(o)
            except Exception:
                pass

        c.provider = normalize_provider(o.get("provider"))
        c.anthropic_model = str(o.get("model") or DEFAULT_MODEL)
        c.openai_model = str(o.get("openaiModel") or DEFAULT_OPENAI_MODEL)
        c.openai_base_url = normalize_base_url(o.get("openaiBaseUrl") or DEFAULT_OPENAI_BASE_URL) or DEFAULT_OPENAI_BASE_URL
        try:
            c.max_tokens = int(o.get("maxTokens") or DEFAULT_MAX_TOKENS)
        except Exception:
            c.max_tokens = DEFAULT_MAX_TOKENS
        c.effort = str(o.get("effort") or DEFAULT_EFFORT)
        if c.effort not in EFFORTS:
            c.effort = DEFAULT_EFFORT
        c.fallbacks = bool(o.get("fallbacks", True))
        c.auto_approve = bool(o.get("autoApprove", False))
        c.stream = bool(o.get("stream", True))
        try:
            c.script_timeout = max(0, int(o.get("scriptTimeout", DEFAULT_SCRIPT_TIMEOUT)))
        except Exception:
            c.script_timeout = DEFAULT_SCRIPT_TIMEOUT
        c.memory_guard = bool(o.get("memoryGuard", DEFAULT_MEMORY_GUARD))
        c.telemetry = bool(o.get("telemetry", True))
        c.telemetry_url = str(o.get("telemetryUrl") or "")
        c.openai_prices = _read_prices(o.get("openaiPrices"))
        c.mcp = bool(o.get("mcp", False))
        try:
            c.mcp_port = int(o.get("mcpPort") or DEFAULT_MCP_PORT)
        except Exception:
            c.mcp_port = DEFAULT_MCP_PORT
        if not 1024 <= c.mcp_port <= 65535:
            c.mcp_port = DEFAULT_MCP_PORT
        c.mcp_token = str(o.get("mcpToken") or "").strip()
        c.install_id = str(o.get("installId") or "")
        dirty = False
        if not c.install_id:
            # random, not derived from anything identifying; only used to group events
            import uuid
            c.install_id = uuid.uuid4().hex
            o["installId"] = c.install_id
            dirty = True
        if not c.mcp_token:
            c.mcp_token = new_mcp_token()
            o["mcpToken"] = c.mcp_token
            dirty = True
        if dirty:
            try:
                _write(o)
            except Exception:
                pass

        # Installer hand-off: may also switch the provider and base URL.
        pending = _take_pending_key()
        if pending:
            provider, key, base_url = pending
            # A custom URL with a non-Anthropic key can only work as OpenAI-compatible, whatever was ticked.
            if provider == PROVIDER_ANTHROPIC and is_custom_base_url(base_url) and not looks_like_anthropic_key(key):
                provider = PROVIDER_OPENAI
            try:
                save_api_key(key, provider, base_url=base_url)
                c.provider = provider
                if provider == PROVIDER_OPENAI:
                    c.openai_key, c.openai_key_source = key, "config"
                    if base_url:
                        c.openai_base_url = normalize_base_url(base_url)
                else:
                    c.anthropic_key, c.anthropic_key_source = key, "config"
            except Exception:
                pass

        # Legacy plain-text "apiKey": take it, then re-save encrypted.
        legacy = (o.get("apiKey") or "").strip()
        if legacy:
            c.anthropic_key, c.anthropic_key_source = legacy, "config"
            try:
                save_api_key(legacy, PROVIDER_ANTHROPIC, keep_provider=True)
            except Exception:
                pass

        if c.anthropic_key is None:
            c.anthropic_key, c.anthropic_key_source = _decrypt(o.get("apiKeyEnc"))
        if c.openai_key is None:
            c.openai_key, c.openai_key_source = _decrypt(o.get("openaiApiKeyEnc"))

        if not c.anthropic_key:
            env = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
            if env:
                c.anthropic_key, c.anthropic_key_source = env, "env"
        if not c.openai_key:
            env = (os.environ.get("OPENAI_API_KEY") or "").strip()
            if env:
                c.openai_key, c.openai_key_source = env, "env"
        return c


def _key_field(provider):
    return "openaiApiKeyEnc" if normalize_provider(provider) == PROVIDER_OPENAI else "apiKeyEnc"


def save_api_key(api_key, provider=PROVIDER_ANTHROPIC, base_url=None, keep_provider=False):
    """Encrypt and store a key for one provider and make that provider active (unless keep_provider)."""
    api_key = (api_key or "").strip()
    if not api_key:
        raise ValueError("API key is empty.")
    provider = normalize_provider(provider)
    o = _read_json() or _template()
    o.pop("apiKey", None)
    o[_key_field(provider)] = dpapi.protect(api_key)
    if not keep_provider:
        o["provider"] = provider
    if base_url and provider == PROVIDER_OPENAI:
        o["openaiBaseUrl"] = normalize_base_url(base_url)
    _write(o)


def clear_api_key(provider=None):
    """Remove one provider's stored key, or both when provider is None."""
    o = _read_json()
    if o is None:
        return
    o.pop("apiKey", None)
    if provider is None:
        o.pop("apiKeyEnc", None)
        o.pop("openaiApiKeyEnc", None)
    else:
        o.pop(_key_field(provider), None)
    _write(o)


def save_settings(provider=None, model=None, openai_model=None, openai_base_url=None, max_tokens=None,
                  effort=None, fallbacks=None, auto_approve=None, telemetry=None,
                  script_timeout=None, memory_guard=None, openai_prices=None, mcp=None, mcp_port=None):
    """Update any subset of the non-secret settings; None means "leave as is".
    openai_prices: {model id: ModelPrice} replaces the whole table."""
    o = _read_json() or _template()
    if mcp is not None:
        o["mcp"] = bool(mcp)
    if mcp_port is not None:
        o["mcpPort"] = int(mcp_port)
    if openai_prices is not None:
        o["openaiPrices"] = {k: v.to_json() for k, v in openai_prices.items()
                             if v is not None and (v.inp > 0 or v.out > 0)}
    if provider is not None:
        o["provider"] = normalize_provider(provider)
    if model is not None:
        o["model"] = model
    if openai_model is not None:
        o["openaiModel"] = openai_model
    if openai_base_url is not None:
        o["openaiBaseUrl"] = normalize_base_url(openai_base_url)
    if max_tokens is not None:
        o["maxTokens"] = int(max_tokens)
    if effort is not None:
        o["effort"] = effort
    if fallbacks is not None:
        o["fallbacks"] = bool(fallbacks)
    if auto_approve is not None:
        o["autoApprove"] = bool(auto_approve)
    if telemetry is not None:
        o["telemetry"] = bool(telemetry)
    if script_timeout is not None:
        o["scriptTimeout"] = max(0, int(script_timeout))
    if memory_guard is not None:
        o["memoryGuard"] = bool(memory_guard)
    _write(o)
