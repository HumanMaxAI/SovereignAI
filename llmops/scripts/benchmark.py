"""Measure local gateway latency and throughput. Output one JSON object per model."""
import argparse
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
            tokens = obj["usage"].get("completion_tokens")
    else:
        raise ValueError("incomplete stream")
    if first is None:
        raise ValueError("empty stream")
    return first, tokens


def measure(kind, model, args, nonce):
    embedding = kind == "embedding"
    endpoint = "embeddings" if embedding else "chat/completions"
    payload = {"model": model}
    if not args.cache:
        payload["cache"] = {"no-cache": True, "no-store": True}
    if embedding:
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
        if embedding:
            vectors = json.load(response)["data"]
            if len(vectors) != args.batch or not all(v["embedding"] for v in vectors):
                raise ValueError("missing vectors")
        elif args.cache:
            if not json.load(response)["choices"][0]["message"].get("content"):
                raise ValueError("empty chat")
        else:
            first, tokens = read_stream(response, start)
    return time.perf_counter() - start, first, tokens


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
        except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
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
    if kind == "embedding":
        report.update(batch=args.batch, vectors_per_s=round(len(good)*args.batch/duration, 2))
    elif not args.cache:
        report.update(ttft_p50_ms=percentile(ttft, .5), ttft_p95_ms=percentile(ttft, .95),
                      output_tokens_per_s=round(sum(r[2] for r in good)/duration, 2)
                      if good and all(r[2] for r in good) else None)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", help="Exact configured model ID, defaults to all chat and embedding routes")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--tokens", type=int, default=32)
    parser.add_argument("--batch", type=int, default=1)
    parser.add_argument("--cache", action="store_true", help="Repeat identical non-streaming requests")
    parser.add_argument("--think", action="store_true", help="Enable Ollama thinking")
    args = parser.parse_args()
    if not (1 <= args.runs <= 1000 and 1 <= args.concurrency <= min(args.runs, 32)
            and 1 <= args.tokens <= 4096 and 1 <= args.batch <= 128):
        parser.error("Invalid runs (1-1000), concurrency (1-32, at most runs), tokens (1-4096) or batch (1-128)")
    models = [(k, m) for k, m in catalogue() if k != "rerank" and (not args.model or args.model == m)]
    if not models:
        parser.error("No matching chat or embedding route")
    failed = False
    for kind, model in models:
        report = benchmark(kind, model, args)
        print(json.dumps(report), flush=True)
        failed |= bool(report["errors"] or report["first_error"])
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
