#!/usr/bin/env python3
"""Low-volume Chat Completions checks against an authorized staging gateway."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from time import monotonic
from urllib.request import Request, urlopen

from stack import MODEL


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--concurrency", type=int, choices=range(1, 9), default=2)
    args = parser.parse_args()
    token = args.token_file.read_text().strip()
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}

    def request(path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else None
        return urlopen(Request(args.base_url.rstrip("/") + path, data, headers), timeout=120)

    def payload(text, **extra):
        return {"model": MODEL, "messages": [{"role": "user", "content": text}],
                "temperature": 0, "max_tokens": 256, **extra}

    def generate(body):
        with request("/chat/completions", body) as response:
            return json.load(response)["choices"][0]["message"]

    def stream():
        started = monotonic()
        first_token = None
        usage = None
        finished = False
        body = payload("Explain how a number line represents negative numbers in three sentences.",
                       stream=True, stream_options={"include_usage": True})
        with request("/chat/completions", body) as response:
            for line in response:
                if not line.startswith(b"data:"):
                    continue
                message = line[5:].strip()
                if message == b"[DONE]":
                    finished = True
                    break
                chunk = json.loads(message)
                choices = chunk.get("choices") or []
                if first_token is None and choices and choices[0]["delta"].get("content"):
                    first_token = monotonic()
                usage = chunk.get("usage") or usage
        ended = monotonic()
        if not finished or first_token is None or not usage or usage["completion_tokens"] <= 0:
            raise RuntimeError("Stream lacked text, terminal SSE or completion usage")
        return {
            "ttft_s": round(first_token - started, 3),
            "total_s": round(ended - started, 3),
            "completion_tokens": usage["completion_tokens"],
            "tokens_per_second_after_first": round(
                max(0, usage["completion_tokens"] - 1) / max(0.001, ended - first_token), 2
            ),
        }

    with request("/models") as response:
        if MODEL not in {entry["id"] for entry in json.load(response)["data"]}:
            raise RuntimeError("Gateway did not advertise the pinned model")
    reply = generate(payload("Say hello in one short sentence."))
    if not reply.get("content"):
        raise RuntimeError("No non-streaming answer")
    schema = {"type": "object", "properties": {"answer": {"type": "integer"}},
              "required": ["answer"], "additionalProperties": False}
    reply = generate(payload("What is six times seven? Return JSON.", response_format={
        "type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema},
    }))
    if json.loads(reply["content"]) != {"answer": 42}:
        raise RuntimeError("Unexpected structured response")
    reply = generate(payload("Think through what 11 times 13 is, then answer.",
                             max_tokens=1024, chat_template_kwargs={"enable_thinking": True}))
    if not (reply.get("reasoning") or reply.get("reasoning_content")) or not reply.get("content"):
        raise RuntimeError("Reasoning and answer were not both present")
    function = {"name": "lookup", "description": "Look up a number", "parameters": schema}
    reply = generate(payload(
        "Call lookup with answer 42.",
        tools=[{"type": "function", "function": function}],
        tool_choice={"type": "function", "function": {"name": "lookup"}},
    ))
    if not any(call["function"]["name"] == "lookup" and
               json.loads(call["function"]["arguments"]) == {"answer": 42}
               for call in reply.get("tool_calls", [])):
        raise RuntimeError("Expected a valid tool call")
    print(json.dumps({"serial_stream": stream()}))
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        print(json.dumps({"concurrent_streams": list(pool.map(lambda _: stream(), range(args.concurrency)))}))


if __name__ == "__main__":
    main()
