"""LLM requests, tool calling, fallback models, and web research."""
import asyncio
import json
import re
from datetime import datetime, timezone

import aiohttp

from .config import LLM_KEY, LLM_URL, MODELS

BROKEN_PING = re.compile(r"<@[!&]?\w*(?![\w>])")
SEARCH_TOOL = {"type": "function", "function": {
    "name": "web_search",
    "description": "Search for specific factual claims. Prefer official or primary sources, especially for game lore, character identities, group names, and member lists. Use precise queries and do not treat snippets as proof unless they directly support the claim.",
    "parameters": {"type": "object", "required": ["query"],
                   "properties": {"query": {"type": "string"}}}}}
ASKS_SEARCH = re.compile(
    r"search|google|look\s+(it\s+)?up|tìm kiếm|tra cứu|tra google|検索|調べ", re.I)
PLANNER = """Decide whether answering the newest message needs a web search.
Search for recent or changeable facts, detailed lore, character identification, exact group names or membership, specific dates, and any factual claim that could be wrong from memory. Search whenever the user asks.
Build a precise query that includes the exact subject and the fact to verify. For fictional settings, include the franchise name and prefer official/primary sources.
Do not search casual chat, feelings, jokes, or questions about this conversation.
Reply with only one concise search query, or only NONE. Today is {today}."""


class LLMError(Exception):
    pass


async def web_search(session, query):
    try:
        async with session.post(
                f"{LLM_URL}/search", headers={"Authorization": f"Bearer {LLM_KEY}"},
                json={"query": query, "max_results": 5}) as response:
            if response.status != 200:
                print(f"search failed: HTTP {response.status}: {(await response.text())[:300]}")
                return "Search is unavailable. Tell the user you could not check."
            results = (await response.json())["results"]
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError) as error:
        print("search failed:", repr(error))
        return "Search is unavailable. Tell the user you could not check."
    print(f"searched {query!r}: {len(results)} results")
    blocks = []
    for index, item in enumerate(results, 1):
        title = (item.get("title") or "Untitled result").strip()
        url = (item.get("url") or "").strip()
        snippet = (item.get("content") or "").strip()[:1000]
        blocks.append(
            f"RESULT {index}\nTitle: {title}\nURL: {url}\n"
            f"Search excerpt (may be incomplete): {snippet}"
        )
    return "\n\n".join(blocks) or "No results."


async def chat(session, model, messages, max_searches=2, include_model=False):
    messages = list(messages)
    for turn in range(max_searches + 1):
        async with session.post(
                f"{LLM_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LLM_KEY}"},
                json={"model": model, "messages": messages, "max_tokens": 4000,
                      "tools": [SEARCH_TOOL],
                      "tool_choice": "auto" if turn < max_searches else "none"}) as response:
            via = response.headers.get("x-routed-via", "unknown")
            if response.status != 200:
                raise LLMError(f"HTTP {response.status} via {via}: {(await response.text())[:300]}")
            payload = await response.json()
            choice = payload["choices"][0]
            actual_model = payload.get("model") or (via if via != "unknown" else model)
        reply = choice["message"]
        calls = reply.get("tool_calls")
        if calls and turn < max_searches:
            messages.append(reply)
            for call in calls:
                try:
                    query = json.loads(call["function"]["arguments"])["query"]
                    result = await web_search(session, query)
                except (KeyError, TypeError, ValueError):
                    result = "Invalid search request."
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
            continue
        answer = (reply.get("content") or "").strip()
        reason = choice.get("finish_reason")
        if answer and reason in (None, "stop") and not BROKEN_PING.search(answer):
            return (answer, actual_model) if include_model else answer
        raise LLMError(f"incomplete reply ({reason}) via {via}: {answer[-100:]!r}")


async def complete(session, messages):
    """Return (answer, model_id) for the model that successfully replied."""
    problem = "unknown"
    for model in MODELS:
        try:
            answer, actual_model = await chat(session, model, messages, include_model=True)
            print(f"LLM request model={model}; routed model={actual_model}")
            return answer, actual_model
        except (LLMError, aiohttp.ClientError, asyncio.TimeoutError,
                KeyError, IndexError, ValueError) as error:
            problem = repr(error)
            print(f"LLM {model} failed: {problem}")
    raise LLMError(problem)


async def research(session, question, context):
    query = ""
    try:
        query = await chat(session, "auto:fast", [
            {"role": "system", "content": PLANNER.format(today=datetime.now(timezone.utc).date())},
            {"role": "user", "content": f"{context}\n\nNewest message: {question}"}], max_searches=0)
        query = query.strip().strip('"')[:200]
    except (LLMError, aiohttp.ClientError, asyncio.TimeoutError,
            KeyError, IndexError, ValueError) as error:
        print("search planner failed:", repr(error))
    if query.upper().rstrip(".") in ("", "NONE"):
        if not ASKS_SEARCH.search(question):
            return ""
        query = question[:200]
    results = await web_search(session, query)
    return f"\n\nWeb search results for {query!r}:\n{results}"
