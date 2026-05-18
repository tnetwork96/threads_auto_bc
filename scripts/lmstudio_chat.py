#!/usr/bin/env python3
"""
Hỏi LM Studio qua API tương thích OpenAI (mặc định http://localhost:1234/v1).

Biến môi trường:
  LMSTUDIO_URL     — ví dụ http://localhost:1234
  LMSTUDIO_MODEL   — id model (nếu bỏ trống sẽ lấy model đầu tiên từ /v1/models)
  LMSTUDIO_API_KEY — Bearer token nếu server bật xác thực

Chạy:
  python scripts/lmstudio_chat.py -p "Docker là gì?"
  python scripts/lmstudio_chat.py -i
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def _base_url() -> str:
    return os.environ.get("LMSTUDIO_URL", "http://localhost:1234").rstrip("/")


def _request(method: str, path: str, body: dict | None = None, timeout: float = 600.0) -> dict:
    url = _base_url() + path
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("LMSTUDIO_API_KEY") or os.environ.get("LM_API_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise SystemExit(f"HTTP {e.code} {method} {path}: {err_body or e.reason}") from e
    except urllib.error.URLError as e:
        raise SystemExit(f"Cannot reach {_base_url()}: {e.reason}") from e


def list_model_ids() -> list[str]:
    data = _request("GET", "/v1/models")
    rows = data.get("data") or []
    return [str(x.get("id", "")).strip() for x in rows if x.get("id")]


def resolve_model(explicit: str | None) -> str:
    if explicit:
        return explicit
    env_model = os.environ.get("LMSTUDIO_MODEL", "").strip()
    if env_model:
        return env_model
    ids = list_model_ids()
    if not ids:
        raise SystemExit(
            "No models from GET /v1/models. Load a model in LM Studio / llmster or set LMSTUDIO_MODEL."
        )
    return ids[0]


def chat_completion(model: str, user_text: str, temperature: float, max_tokens: int | None) -> str:
    payload: dict = {
        "model": model,
        "messages": [{"role": "user", "content": user_text}],
        "temperature": temperature,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    data = _request("POST", "/v1/chat/completions", payload)
    choices = data.get("choices") or []
    if not choices:
        raise SystemExit(f"Response has no choices: {json.dumps(data, ensure_ascii=False)[:800]}")
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if content is None:
        raise SystemExit(f"Missing message.content: {json.dumps(choices[0], ensure_ascii=False)}")
    return str(content)


def main() -> None:
    p = argparse.ArgumentParser(
        description="Send prompts to LM Studio (OpenAI-compatible /v1 API) and print replies."
    )
    p.add_argument("-p", "--prompt", help="Single question (one-shot)")
    p.add_argument("-i", "--interactive", action="store_true", help="Multi-turn prompts from stdin")
    p.add_argument("-m", "--model", help="Model id (default: LMSTUDIO_MODEL env or first from /v1/models)")
    p.add_argument("-t", "--temperature", type=float, default=0.7)
    p.add_argument("--max-tokens", type=int, default=None)
    args = p.parse_args()

    if bool(args.prompt) == bool(args.interactive):
        raise SystemExit('Use either --prompt "..." OR --interactive (-i).')

    model = resolve_model(args.model.strip() if args.model else None)

    if args.prompt:
        print(chat_completion(model, args.prompt, args.temperature, args.max_tokens))
        return

    print(f"Model: {model}\t({_base_url()}/v1)\nType a question (empty line to exit).\n")
    while True:
        try:
            line = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not line:
            return
        print("Assistant:")
        print(chat_completion(model, line, args.temperature, args.max_tokens))
        print()


if __name__ == "__main__":
    main()
