"""LLM requests, tool calling, fallback models, and web research."""
import asyncio
import json
import re
from datetime import datetime, timezone

import aiohttp

from .config import LLM_KEY, LLM_URL, MODELS

BROKEN_PING = re.compile(r"<@[!&]?\\w*(?![\\w>])")
SEARCH_TOOL = {"type": "function", "function": {
    "name": "web_search",
    "description": "Search the web for current or uncertain facts.",
    "parameters": {"type": "object", "required": ["query"],
                   "properties": {"query": {"type": "string"}}}}}
ASKS_SEARCH = re.compile(
    r"search|google|look\\s+(it\\s+)?up|tìm kiếm|tra cứu|tra google|検索|調べ", re.I)
PLANNER = """Decide whether answering the newest message needs a web search.
It does for recent or changeable facts (news, prices, versions, game updates, who holds a role), for specific facts that could be wrong from memory, and when the user asks to search.
It does not for casual chat, feelings, jokes, or questions about this chat.
Reply with only a short search query, or only NONE. Today is {today}."""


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
    return "\\n\\n".join(
        f"{item.get('title')}\\n{item.get('url')}\\n{(item.get('content') or '')[:800]}"
        for item in results) or "No results."


async def chat(session, model, messages, max_searches=2):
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
            choice = (await response.json())["choices"][0]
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
            return answer
        raise LLMError(f"incomplete reply ({reason}) via {via}: {answer[-100:]!r}")


async def complete(session, messages):
    problem = "unknown"
    for model in MODELS:
        try:
            return await chat(session, model, messages)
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
            {"role": "user", "content": f"{context}\\n\\nNewest message: {question}"}], max_searches=0)
        query = query.strip().strip('"')[:200]
    except (LLMError, aiohttp.ClientError, asyncio.TimeoutError,
            KeyError, IndexError, ValueError) as error:
        print("search planner failed:", repr(error))
    if query.upper().rstrip(".") in ("", "NONE"):
        if not ASKS_SEARCH.search(question):
            return ""
        query = question[:200]
    results = await web_search(session, query)
    return f"\\n\\nWeb search results for {query!r}:\\n{results}"
