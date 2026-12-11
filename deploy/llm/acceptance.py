#!/usr/bin/env python3
"""Low-volume Chat Completions checks against an authorized staging gateway."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from stack import GEMMA_MODEL, MODEL, diagnostics


class CheckFailure(Exception):
    """An operator-facing diagnostic with no upstream response content."""


class RejectRedirects(HTTPRedirectHandler):
    """Never send the gateway bearer token to a redirect destination."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@contextmanager
def container_request(container, engine, base_url, token, path, payload):
    # Only the synthetic diagnostic request is transferred. The credential
    # travels over stdin and never appears in the child process arguments.
    node = """
    const { readFileSync } = require('node:fs');
    const { Readable } = require('node:stream');
    const { pipeline } = require('node:stream/promises');
    const { url, token, payload } = JSON.parse(readFileSync(0, 'utf8'));
    fetch(url, {
      redirect: 'manual', signal: AbortSignal.timeout(120000),
      method: payload === null ? 'GET' : 'POST',
      headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
      body: payload === null ? undefined : JSON.stringify(payload),
    }).then(async response => {
      process.stdout.write(response.status + '\\n');
      if (response.ok && response.body) await pipeline(Readable.fromWeb(response.body), process.stdout);
    }).catch(() => { process.exitCode = 1; });
    """
    url = base_url.rstrip("/") + path
    with subprocess.Popen([engine, "exec", "-i", container, "node", "-e", node],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
        try:
            process.stdin.write(json.dumps({"url": url, "token": token, "payload": payload}).encode())
            process.stdin.close()
            status = process.stdout.readline().strip()
            if not status.isdigit():
                raise CheckFailure("The application could not reach its private model endpoint.")
            if status != b"200":
                raise HTTPError(url, int(status), "Inference HTTP error", {}, None)
            yield process.stdout
        finally:
            if process.poll() is None:
                process.terminate()


def gateway_request(opener, base_url, token, path, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(base_url.rstrip("/") + path, data, {"Content-Type": "application/json"})
    request.add_unredirected_header("Authorization", "Bearer " + token)
    return opener.open(request, timeout=120)


def announce(check):
    print(json.dumps({"check": check}), flush=True)


def run_checks(args):
    try:
        address = urlsplit(args.base_url)
        if (
            address.scheme not in ("http", "https") or not address.hostname
            or address.username or address.password or address.query or address.fragment
            or not address.path.rstrip("/").endswith("/v1")
        ):
            raise ValueError()
        token = args.token_file.read_text().strip() if args.token_file else os.environ.get("SAHAYA_ACCEPTANCE_TOKEN", "")
    except (ValueError, OSError):
        raise CheckFailure("Provide an HTTP(S) gateway URL ending in /v1 and a readable token file.") from None
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
        raise CheckFailure("Use the same single-line bearer token from the gateway token file.")
    opener = build_opener(RejectRedirects())

    def request(path, payload=None):
        if args.container:
            return container_request(args.container, args.engine, args.base_url, token, path, payload)
        return gateway_request(opener, args.base_url, token, path, payload)

    def payload(text, **extra):
        return {"model": args.model, "messages": [{"role": "user", "content": text}],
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
            raise CheckFailure("Stream lacked text, terminal SSE or completion usage")
        return {
            "ttft_s": round(first_token - started, 3),
            "total_s": round(ended - started, 3),
            "completion_tokens": usage["completion_tokens"],
            "tokens_per_second_after_first": round(
                max(0, usage["completion_tokens"] - 1) / max(0.001, ended - first_token), 2
            ),
        }

    announce("models")
    with request("/models") as response:
        if args.model not in {entry["id"] for entry in json.load(response)["data"]}:
            raise CheckFailure("Gateway did not advertise the pinned model")
    announce("non_streaming")
    reply = generate(payload("Say hello in one short sentence."))
    if not reply.get("content"):
        raise CheckFailure("No non-streaming answer")
    schema = {"type": "object", "properties": {"answer": {"type": "integer"}},
              "required": ["answer"], "additionalProperties": False}
    announce("structured_json")
    reply = generate(payload("What is six times seven? Return JSON.", response_format={
        "type": "json_schema", "json_schema": {"name": "answer", "strict": True, "schema": schema},
    }))
    if json.loads(reply["content"]) != {"answer": 42}:
        raise CheckFailure("Unexpected structured response")
    if args.model in (MODEL, GEMMA_MODEL):
        announce("reasoning")
        reply = generate(payload("Think through what 11 times 13 is, then answer.",
                                 max_tokens=1024, chat_template_kwargs={"enable_thinking": True}))
        if not (reply.get("reasoning") or reply.get("reasoning_content")) or not reply.get("content"):
            raise CheckFailure("Reasoning and answer were not both present")
    announce("tool_call")
    function = {"name": "lookup", "description": "Look up a number", "parameters": schema}
    reply = generate(payload(
        "Call lookup with answer 42.",
        tools=[{"type": "function", "function": function}],
        tool_choice="auto" if args.model == GEMMA_MODEL else {"type": "function", "function": {"name": "lookup"}},
    ))
    if not any(call["function"]["name"] == "lookup" and
               json.loads(call["function"]["arguments"]) == {"answer": 42}
               for call in reply.get("tool_calls", [])):
        raise CheckFailure("Expected a valid tool call")
    announce("serial_stream")
    print(json.dumps({"serial_stream": stream()}))
    announce("concurrent_streams")
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        print(json.dumps({"concurrent_streams": list(pool.map(lambda _: stream(), range(args.concurrency)))}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    parser.add_argument("--token-file", type=Path)
    parser.add_argument("--container")
    parser.add_argument("--engine", choices=("podman", "docker"), default="podman")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--concurrency", type=int, choices=range(1, 9), default=2)
    args = parser.parse_args()
    try:
        run_checks(args)
    except HTTPError as error:
        if diagnostics:
            diagnostics.failure(error)
        if 300 <= error.code < 400:
            action = "Use the final HTTPS gateway address directly; redirects are rejected."
        elif error.code in (401, 403):
            action = "Check that the gateway token and app credential match."
        elif error.code == 404:
            action = "Check the gateway /v1 base URL and supported route."
        elif error.code == 503:
            action = "Check replica health and run stack.py status on the model host."
        else:
            action = "Check the reported inference phase and the replica logs locally."
        parser.exit(1, f"Acceptance failed [HTTP {error.code}]. {action}\n")
    except TimeoutError as error:
        if diagnostics:
            diagnostics.failure(error)
        parser.exit(1, "Acceptance timed out. Check replica load, time to first token and configured concurrency.\n")
    except URLError as error:
        if diagnostics:
            diagnostics.failure(error)
        parser.exit(1, "Gateway connection failed. Check the address, TLS trust and private route.\n")
    except CheckFailure as error:
        if diagnostics:
            diagnostics.failure(error)
        parser.exit(1, f"Acceptance failed. {error}\n")
    except (OSError, HTTPException, ValueError, TypeError, KeyError, IndexError, AttributeError) as error:
        if diagnostics:
            diagnostics.failure(error, include_message=False)
        parser.exit(1, "Acceptance failed. The response for the reported phase was incomplete or invalid. Check replica logs locally.\n")


if __name__ == "__main__":
    main()
