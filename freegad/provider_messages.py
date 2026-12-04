# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Dmitriy Dobrovolskiy dima@dobrovolskiy.com

"""Shared Chat Completions translation for the GAD provider adapters."""
import copy
import json
import uuid


def _map_effort(effort):
    """Anthropic effort levels -> OpenAI reasoning_effort (low / medium / high)."""
    return effort if effort in ("low", "medium") else "high"


def _image_part(block):
    src = (block or {}).get("source") or {}
    if src.get("type") == "url":
        url = src.get("url")
    else:
        url = "data:%s;base64,%s" % (src.get("media_type") or "image/png", src.get("data") or "")
    return {"type": "image_url", "image_url": {"url": url}}


def _document_part(block):
    """Anthropic `document` block (base64 PDF) -> OpenAI Chat Completions `file` part
    (accepted by OpenAI and OpenRouter; other servers may reject it)."""
    src = (block or {}).get("source") or {}
    mt = src.get("media_type") or "application/pdf"
    name = block.get("title") or "document.pdf"
    return {"type": "file", "file": {"filename": name,
                                     "file_data": "data:%s;base64,%s" % (mt, src.get("data") or "")}}


def _translate_message(m, out):
    role = m.get("role")
    content = m.get("content")
    if role == "user":
        if isinstance(content, str):
            out.append({"role": "user", "content": content})
            return
        parts = []          # text/image parts that follow the tool results
        for block in content or []:
            t = block.get("type")
            if t == "tool_result":
                text, images = "", []
                rc = block.get("content")
                if isinstance(rc, str):
                    text = rc
                else:
                    for rb in rc or []:
                        if rb.get("type") == "text":
                            text += rb.get("text") or ""
                        elif rb.get("type") == "image":
                            images.append(_image_part(rb))
                if images:
                    text += " [image attached in the next message]"
                out.append({"role": "tool", "tool_call_id": block.get("tool_use_id"), "content": text})
                parts.extend(images)
            elif t == "text":
                parts.append({"type": "text", "text": block.get("text") or ""})
            elif t == "image":
                parts.append(_image_part(block))
            elif t == "document":
                parts.append(_document_part(block))
        if len(parts) == 1 and parts[0].get("type") == "text":
            out.append({"role": "user", "content": parts[0]["text"]})
        elif parts:
            out.append({"role": "user", "content": parts})
    elif role == "assistant":
        text, calls = "", []
        for block in content or []:
            t = block.get("type")
            if t == "text":
                text += block.get("text") or ""
            elif t == "tool_use":
                call = {"id": block.get("id"), "type": "function",
                              "function": {"name": block.get("name"),
                                           "arguments": json.dumps(block.get("input") or {})}}
                if "x_extra_content" in block:
                    call["extra_content"] = copy.deepcopy(block["x_extra_content"])
                calls.append(call)
            # thinking / fallback blocks have no OpenAI equivalent and are dropped
        msg = {"role": "assistant", "content": text if (text or not calls) else None}
        if calls:
            msg["tool_calls"] = calls
        out.append(msg)


def _translate_response(resp):
    choice = ((resp.get("choices") or [{}])[0]) or {}
    msg = choice.get("message") or {}
    content = []

    text = msg.get("content")
    if isinstance(text, list):
        text = "".join(p.get("text") or "" for p in text if p.get("type") == "text")
    refusal = msg.get("refusal")
    if refusal:
        text = (text or "") + refusal
    if text:
        content.append({"type": "text", "text": text})

    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        args = fn.get("arguments")
        try:
            inp = json.loads(args) if args and args.strip() else {}
            if not isinstance(inp, dict):
                inp = {}
        except Exception:
            inp = {"_unparsed_arguments": args}
        use = {"type": "tool_use", "id": tc.get("id") or "call_" + uuid.uuid4().hex[:12],
                        "name": fn.get("name"), "input": inp}
        if tc.get("extra_content") is not None:
            use["x_extra_content"] = copy.deepcopy(tc["extra_content"])
        content.append(use)

    finish = choice.get("finish_reason")
    stop = {"tool_calls": "tool_use", "length": "max_tokens", "content_filter": "refusal"}.get(finish)
    if stop is None:
        stop = "refusal" if refusal else "end_turn"

    out = {"content": content, "stop_reason": stop, "model": resp.get("model"),
           "usage": _translate_usage(resp.get("usage"))}
    if stop == "refusal":
        out["stop_details"] = {"type": "refusal", "explanation": refusal or "content filter"}
    return out


def _num(o, *keys):
    """First numeric value under any of `keys` in dict `o` (0 when absent or not a number)."""
    if not isinstance(o, dict):
        return 0
    for k in keys:
        v = o.get(k)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                continue
    return 0


def _translate_usage(u):
    """Chat Completions usage -> Anthropic-shaped counts. Servers report the prompt cache differently:
    OpenAI / OpenRouter / Groq in prompt_tokens_details.cached_tokens (OpenRouter adds cache_write_tokens),
    DeepSeek as prompt_cache_hit_tokens / prompt_cache_miss_tokens at the top level, LiteLLM and other
    Anthropic proxies as cache_read_input_tokens / cache_creation_input_tokens. prompt_tokens includes the
    cached part everywhere, so the uncached input is what is left after taking it out."""
    u = u if isinstance(u, dict) else {}
    details = u.get("prompt_tokens_details") or {}
    prompt = _num(u, "prompt_tokens", "input_tokens")
    cached = _num(details, "cached_tokens") or _num(u, "prompt_cache_hit_tokens", "cache_read_input_tokens")
    written = _num(details, "cache_write_tokens", "cache_creation_tokens") or _num(u, "cache_creation_input_tokens")
    usage = {"input_tokens": max(0, prompt - cached - written),
             "output_tokens": _num(u, "completion_tokens", "output_tokens"),
             "cache_read_input_tokens": cached, "cache_creation_input_tokens": written}
    if u.get("cost") is not None:          # OpenRouter reports the real charge
        try:
            usage["cost_usd"] = float(u["cost"])
        except (TypeError, ValueError):
            pass
    return usage


def anthropic_messages(messages):
    """Strip compatible-provider tool metadata from outbound Anthropic messages."""
    result = []
    for msg in messages:
        blocks = msg.get("content")
        if isinstance(blocks, list) and any(isinstance(b, dict) and "x_extra_content" in b for b in blocks):
            blocks = [{k: v for k, v in b.items() if k != "x_extra_content"}
                      if isinstance(b, dict) else b for b in blocks]
            msg = dict(msg, content=blocks)
        result.append(msg)
    return result
