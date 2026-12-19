"""Measure local gateway latency and throughput. Run all performance scenarios by default."""
import argparse
from http.client import HTTPException
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import uuid

from smoke import catalogue


def read_stream(lines, start):
    first = None
    tokens = None
    for line in lines:
        if not line.startswith(b"data:"):
            continue
        event = line[5:].strip()
        if event == b"[DONE]":
            break
        obj = json.loads(event)
        if "error" in obj:
            raise ValueError("stream error")
        for choice in obj.get("choices", []):
            delta = choice.get("delta") or {}
            if first is None and (delta.get("content") or delta.get("reasoning_content")):
                first = time.perf_counter() - start
        if obj.get("usage"):
            tokens = obj["usage"]
    else:
        raise ValueError("incomplete stream")
    if first is None:
        raise ValueError("empty stream")
    return first, tokens


def measure(kind, model, args, nonce):
    embedding = kind == "embedding"
    endpoint = {"embedding": "embeddings", "rerank": "rerank"}.get(kind, "chat/completions")
    payload = {"model": model}
    if not args.cache:
        payload["cache"] = {"no-cache": True, "no-store": True}
    if kind == "rerank":
        payload.update(query=f"fruit {nonce}", documents=["apple", "stone", "pear"], top_n=2)
    elif embedding:
        payload["input"] = [f"Benchmark {nonce} document {i}" for i in range(args.batch)]
    else:
        payload.update(messages=[{"role": "user", "content": f"Test {nonce}. List the planets in order."}],
                       stream=not args.cache, max_tokens=args.tokens, temperature=0)
        if not args.cache:
            payload["stream_options"] = {"include_usage": True}
        if os.environ["INFERENCE_MODEL"].startswith("ollama_chat/"):
            payload["think"] = args.think
    req = Request("http://127.0.0.1:4000/v1/" + endpoint, data=json.dumps(payload).encode(),
                  headers={"Authorization": "Bearer " + os.environ["LITELLM_MASTER_KEY"],
                           "Content-Type": "application/json"})
    start = time.perf_counter()
    first = tokens = None
    with urlopen(req, timeout=300) as response:
        call_id = response.headers.get("x-litellm-call-id")
        if kind == "rerank" or embedding or args.cache:
            body = json.load(response)
            tokens = body.get("usage")
        if kind == "rerank":
            if not body["results"]:
                raise ValueError("missing ranking")
        elif embedding:
            vectors = body["data"]
            if len(vectors) != args.batch or not all(v["embedding"] for v in vectors):
                raise ValueError("missing vectors")
        elif args.cache:
            if not body["choices"][0]["message"].get("content"):
                raise ValueError("empty chat")
        else:
            first, tokens = read_stream(response, start)
    return time.perf_counter() - start, first, tokens, call_id


def percentile(values, fraction):
    if not values:
        return None
    return round(sorted(values)[math.ceil(len(values) * fraction) - 1] * 1000, 2)


def benchmark(kind, model, args):
    nonce = uuid.uuid4().hex[:8]

    def run(_):
        try:
            return measure(kind, model, args, nonce if args.cache else uuid.uuid4().hex[:8])
        except HTTPError as error:
            return f"HTTP {error.code}"
        except (OSError, HTTPException, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            return type(error).__name__

    first = run(None)
    if args.cache:
        time.sleep(0.5)
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        start = time.perf_counter()
        results = list(pool.map(run, range(args.runs)))
        duration = time.perf_counter() - start
    good = [r for r in results if isinstance(r, tuple)]
    times = [r[0] for r in good]
    ttft = [r[1] for r in good if r[1] is not None]
    report = dict(model=model, kind=kind, mode="repeat" if args.cache else "bypass",
                  requests=args.runs, concurrency=args.concurrency,
                  first_request_ms=round(first[0]*1000, 2) if isinstance(first, tuple) else None,
                  first_error=first if isinstance(first, str) else None,
                  errors=[r for r in results if isinstance(r, str)],
                  p50_ms=percentile(times, .5), p95_ms=percentile(times, .95),
                  requests_per_s=round(len(good)/duration, 3))
    samples = ([first] if isinstance(first, tuple) else []) + good
    report["usage"] = {}
    for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
        counts = [(item[2] or {}).get(field) for item in samples]
        report["usage"][field] = sum(counts) if counts and None not in counts else None
    report["_call_ids"] = [item[3] for item in samples]
    report["max_tokens"] = args.tokens if kind in ("chat", "reasoning") else None
    report["think"] = args.think if os.environ.get("INFERENCE_MODEL", "").startswith("ollama_chat/") else None
    if kind == "embedding":
        report.update(batch=args.batch, vectors_per_s=round(len(good)*args.batch/duration, 2))
    elif kind != "rerank" and not args.cache:
        report.update(ttft_p50_ms=percentile(ttft, .5), ttft_p95_ms=percentile(ttft, .95),
                      output_tokens_per_s=round(sum(r[2]["completion_tokens"] for r in good)/duration, 2)
                      if good and all((r[2] or {}).get("completion_tokens") is not None for r in good) else None)
    return report


def scenarios(kind, args):
    if not args.suite:
        yield "repeat" if args.cache else "custom", args
        return
    yield "single", args
    parallel = vars(args).copy()
    parallel.update(concurrency=2, batch=2 if kind == "embedding" else 1)
    yield "concurrent", argparse.Namespace(**parallel)
    if kind != "rerank":
        yield "repeat", argparse.Namespace(**{**vars(args), "cache": True})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", help="Only benchmark this configured model ID")
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--concurrency", type=int)
    parser.add_argument("--tokens", type=int, default=12)
    parser.add_argument("--batch", type=int)
    parser.add_argument("--cache", action="store_true", help="Only repeat identical non-streaming requests")
    parser.add_argument("--think", action="store_true", help="Enable Ollama thinking")
    args = parser.parse_args(argv)
    args.suite = not args.cache and args.concurrency is None and args.batch is None
    args.concurrency = 1 if args.concurrency is None else args.concurrency
    args.batch = 1 if args.batch is None else args.batch
    if not (1 <= args.runs <= 1000 and 1 <= args.concurrency <= min(args.runs, 32)
            and 1 <= args.tokens <= 4096 and 1 <= args.batch <= 128):
        parser.error("Invalid runs (1-1000), concurrency (1-32, at most runs), tokens (1-4096) or batch (1-128)")
    if args.suite and args.runs < 2:
        parser.error("The suite requires at least two runs. Use --concurrency 1 for a single request.")
    models = [(k, m) for k, m in catalogue() if (not args.model or args.model == m)
              and not (args.cache and k == "rerank")]
    if not models:
        parser.error("No matching route for this scenario")
    start = time.perf_counter()
    passed = 0
    failures = []
    for kind, model in models:
        for scenario, settings in scenarios(kind, args):
            print(f"[{model}] {scenario}", file=sys.stderr, flush=True)
            report = benchmark(kind, model, settings)
            report["scenario"] = scenario
            if settings.cache:
                ttl = "EMBEDDING_CACHE_TTL" if kind == "embedding" else "CHAT_CACHE_TTL"
                report["cache_enabled"] = (os.getenv("RESPONSE_CACHE_ENABLED", "").lower() == "true"
                                           and int(os.getenv(ttl, "0")) > 0)
            print(json.dumps(report), flush=True)
            if report["errors"] or report["first_error"]:
                failures.append({"model": model, "scenario": scenario})
            else:
                passed += 1
    print(json.dumps({"summary": {"models": len(models), "passed": passed, "failed": len(failures),
                                  "failures": failures, "seconds": round(time.perf_counter() - start, 2)}}),
          flush=True)
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
