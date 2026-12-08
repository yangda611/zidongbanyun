"""Optional OpenAI-compatible LLM title & description rewriter (disabled by default)."""

from __future__ import annotations

import json
from typing import Any

import httpx


class LLMRewriteError(Exception):
    pass


async def rewrite_title_description(
    *,
    origin_title: str,
    origin_description: str,
    author: str,
    llm_config: dict[str, Any],
    proxy_url: str = "",
    strict: bool = False,
) -> tuple[str, str]:
    """Call an OpenAI-compatible /chat/completions endpoint to rewrite title & description."""
    if not llm_config.get("enabled"):
        return origin_title, origin_description

    api_key = str(llm_config.get("api_key") or "").strip()
    base_url = str(llm_config.get("base_url") or "https://api.openai.com/v1").strip().rstrip("/")
    model = str(llm_config.get("model") or "gpt-4o-mini").strip()
    prompt = str(llm_config.get("prompt") or "").strip()

    if not api_key:
        raise LLMRewriteError("已开启 AI 改写但未填写 API Key。")

    user_content = (
        f"Original TikTok Title: {origin_title}\n"
        f"Original Description: {origin_description}\n"
        f"Author: {author}\n"
        "Respond strictly as JSON: {\"title\": \"...\", \"description\": \"...\"}"
    )

    payload = {
        "model": model,
        "temperature": 0.6,
        "messages": [
            {"role": "system", "content": prompt or "Rewrite TikTok title for YouTube Shorts as JSON."},
            {"role": "user", "content": user_content},
        ],
    }

    client_kwargs: dict[str, Any] = {"timeout": 30.0}
    if proxy_url:
        client_kwargs["proxy"] = proxy_url

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:
        raise LLMRewriteError(f"AI 改写请求失败: {exc}") from exc

    raw_text = ""
    try:
        raw_content = data["choices"][0]["message"]["content"]
        if not isinstance(raw_content, str) or not raw_content.strip():
            raise ValueError("empty content")
        raw_text = raw_content.strip()
        content = raw_text
        if content.startswith("```"):
            content = content.strip("`")
            if content.lower().startswith("json"):
                content = content[4:].strip()
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError("non-object JSON")
    except (IndexError, KeyError, TypeError, ValueError):
        if strict:
            # A connectivity test can still show plain text from a reachable model.
            if raw_text and not raw_text.startswith(("{", "[", "```")):
                return raw_text.splitlines()[0].strip()[:100], origin_description
            raise LLMRewriteError("接口返回 HTTP 200 但未包含有效的模型文本输出，请检查 Base URL 与模型名称。")
        return origin_title, origin_description

    title = parsed.get("title")
    description = parsed.get("description")
    title = title.strip() if isinstance(title, str) else ""
    description = description.strip() if isinstance(description, str) else ""
    if strict and not title:
        raise LLMRewriteError("模型返回 JSON 缺少有效的 title 字段。")
    return title or origin_title, description or origin_description
