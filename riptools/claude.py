"""Shared model calls: Claude via the Claude Code CLI (your Claude plan, no API key) or a local
OpenAI-compatible server such as LM Studio.

Content is either a plain string or a list of blocks:
    {"type": "text", "text": "..."}
    {"type": "image", "media_type": "image/png", "data": "<base64>"}   (see image_block)
"""

import base64
import json
import re
import subprocess
import urllib.error
import urllib.request

TIMEOUT = 600
LOCAL_URL = "http://localhost:1234/v1"  # LM Studio default
LIMIT_RE = re.compile(r"usage limit|rate limit|limit reached|resets? at", re.I)


class UsageLimitError(Exception):
    pass


def image_block(png_bytes, media_type="image/png"):
    return {"type": "image", "media_type": media_type, "data": base64.b64encode(png_bytes).decode()}


def _base_cmd(system, model):
    return ["claude", "-p", "--model", model, "--tools", "", "--strict-mcp-config",
            "--no-session-persistence", "--system-prompt", system]


def _check_limit(proc, blob):
    if proc.returncode != 0 and LIMIT_RE.search(blob):
        raise UsageLimitError(blob.strip()[-400:])


def _check_result(envelope):
    result = envelope.get("result", "")
    if envelope.get("is_error"):
        if re.search(r"usage limit|limit reached|resets? at", str(result), re.I):
            raise UsageLimitError(str(result))
        raise RuntimeError(f"claude error: {str(result)[-400:]}")
    return result


def ask_claude(system, content, model, timeout=TIMEOUT):
    """Run one prompt through `claude -p` and return the reply text.

    `claude` runs in its own session (no controlling terminal): otherwise it can open the
    terminal directly and leave it in raw mode, which breaks later prompts (Enter stops working)."""
    if isinstance(content, str):
        proc = subprocess.run(_base_cmd(system, model) + ["--output-format", "json"],
                              input=content, capture_output=True, text=True, timeout=timeout,
                              start_new_session=True)
        blob = (proc.stdout or "") + (proc.stderr or "")
        _check_limit(proc, blob)
        try:
            envelope = json.loads(proc.stdout)
        except json.JSONDecodeError:
            raise RuntimeError(f"claude exited {proc.returncode}: {blob.strip()[-400:]}")
        return _check_result(envelope)

    # Blocks (images): one user message as stream-json.
    blocks = []
    for b in content:
        if b["type"] == "image":
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": b["media_type"],
                                                        "data": b["data"]}})
        else:
            blocks.append({"type": "text", "text": b["text"]})
    msg = {"type": "user", "message": {"role": "user", "content": blocks}}
    cmd = _base_cmd(system, model) + ["--input-format", "stream-json",
                                      "--output-format", "stream-json", "--verbose"]
    proc = subprocess.run(cmd, input=json.dumps(msg) + "\n", capture_output=True, text=True,
                          timeout=timeout, start_new_session=True)
    blob = (proc.stdout or "") + (proc.stderr or "")
    _check_limit(proc, blob)
    for line in reversed((proc.stdout or "").splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "result":
            return _check_result(event)
    raise RuntimeError(f"claude exited {proc.returncode} without a result: {blob.strip()[-400:]}")


def local_models(url):
    with urllib.request.urlopen(f"{url}/models", timeout=10) as r:
        return [m["id"] for m in json.load(r)["data"]]


def pick_local_model(url, model=None):
    """Return a model id from the local server, or raise RuntimeError with a helpful message."""
    try:
        models = local_models(url)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"can't reach local server at {url} ({e}).\n"
                           "Start it in LM Studio (Developer tab) or run: lms server start")
    if not models:
        raise RuntimeError(f"local server at {url} lists no models; load one in LM Studio")
    return model or next((m for m in models if "embed" not in m.lower()), models[0])


def ask_local(system, content, model, url, timeout=TIMEOUT):
    """OpenAI-compatible chat endpoint (LM Studio, Ollama, llama.cpp server, ...)."""
    if isinstance(content, str):
        user = content
    else:
        user = []
        for b in content:
            if b["type"] == "image":
                user.append({"type": "image_url",
                             "image_url": {"url": f"data:{b['media_type']};base64,{b['data']}"}})
            else:
                user.append({"type": "text", "text": b["text"]})
    body = {
        "model": model,
        "temperature": 0,
        "chat_template_kwargs": {"enable_thinking": False},  # Qwen-style models; ignored by others
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    req = urllib.request.Request(f"{url}/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"local server HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")
    return data["choices"][0]["message"]["content"] or ""


def extract_json(reply):
    """The first {...} object in a model reply (tolerates <think> blocks and ``` fences)."""
    reply = re.sub(r"<think>.*?</think>", "", reply, flags=re.S)  # reasoning models
    m = re.search(r"\{.*\}", reply, re.S)
    if not m:
        raise RuntimeError(f"no JSON in reply: {reply[:200]!r}")
    obj = json.loads(m.group(0))
    if not isinstance(obj, dict):
        raise RuntimeError("reply JSON is not an object")
    return obj
