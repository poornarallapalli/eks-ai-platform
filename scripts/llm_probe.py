#!/usr/bin/env python3
"""
Client-side latency probe for any OpenAI-compatible endpoint (vLLM, gateway, ...).
Streams responses so it can measure what users actually feel:

  TTFT  time to first token      (queueing + prefill)
  ITL   time between tokens      (decode speed)
  tok/s output tokens per second per request
  E2E   total request time

Standard library only. Examples:
  python3 scripts/llm_probe.py --model llama-3.1-8b                       # 1 request
  python3 scripts/llm_probe.py --model llama-3.1-8b -c 8 -n 32            # 8 concurrent, 32 total
  python3 scripts/llm_probe.py --model llama-3.1-8b --prompt-words 3000   # long prompt (prefill test)
  python3 scripts/llm_probe.py --model llama-3.1-8b --sweep 1,4,8,16      # find where latency breaks
  LLM_API_KEY=sk-... python3 scripts/llm_probe.py --url http://localhost:4000/v1/chat/completions --model llama-3.1-8b -c 8
                                                                          # through the gateway (shows 429s)
"""
import argparse
import json
import statistics
import threading
import time
import collections
import os
import urllib.error
import urllib.request


def one_request(url, model, prompt, max_tokens, timeout, api_key=""):
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }).encode()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=body, headers=headers)
    t0 = time.perf_counter()
    first = None
    stamps = []
    out_tokens = None
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            chunk = json.loads(data)
            if chunk.get("usage"):
                out_tokens = chunk["usage"].get("completion_tokens")
            for choice in chunk.get("choices", []):
                if choice.get("delta", {}).get("content"):
                    now = time.perf_counter()
                    if first is None:
                        first = now
                    stamps.append(now)
    end = time.perf_counter()
    if first is None:
        raise RuntimeError("no tokens received")
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    n = out_tokens or len(stamps)
    decode_time = end - first
    return {
        "ttft": first - t0,
        "itl": statistics.mean(gaps) if gaps else 0.0,
        "tps": (n - 1) / decode_time if decode_time > 0 and n > 1 else 0.0,
        "e2e": end - t0,
        "tokens": n,
    }


def pct(values, p):
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, round(p / 100 * (len(s) - 1))))
    return s[k]


def run(url, model, prompt, max_tokens, concurrency, total, timeout, api_key=""):
    results, errors, lock = [], [], threading.Lock()
    remaining = [total]

    def worker():
        while True:
            with lock:
                if remaining[0] == 0:
                    return
                remaining[0] -= 1
            try:
                r = one_request(url, model, prompt, max_tokens, timeout, api_key)
                with lock:
                    results.append(r)
            except urllib.error.HTTPError as e:   # 429 = rate limited, 5xx = backend trouble
                with lock:
                    errors.append(f"HTTP {e.code}")
            except Exception as e:  # noqa: BLE001 - report every failure type
                with lock:
                    errors.append(type(e).__name__)

    t0 = time.perf_counter()
    threads = [threading.Thread(target=worker) for _ in range(concurrency)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0
    return results, errors, wall


def report(label, results, errors, wall):
    err_summary = dict(collections.Counter(errors))
    if not results:
        print(f"{label}: all {len(errors)} requests failed {err_summary}")
        return
    col = lambda k: [r[k] for r in results]  # noqa: E731
    total_tokens = sum(col("tokens"))
    print(f"{label}: ok={len(results)} err={len(errors)}  "
          f"TTFT p50={pct(col('ttft'), 50):.2f}s p95={pct(col('ttft'), 95):.2f}s  "
          f"ITL p50={pct(col('itl'), 50) * 1000:.0f}ms p95={pct(col('itl'), 95) * 1000:.0f}ms  "
          f"per-request {statistics.mean(col('tps')):.1f} tok/s  "
          f"E2E p95={pct(col('e2e'), 95):.1f}s  "
          f"aggregate {total_tokens / wall:.0f} tok/s")
    if errors:
        print(f"  errors: {err_summary}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://localhost:8000/v1/chat/completions")
    ap.add_argument("--model", required=True)
    ap.add_argument("-c", "--concurrency", type=int, default=1)
    ap.add_argument("-n", "--requests", type=int, default=0, help="total requests (default: 4 x concurrency)")
    ap.add_argument("--max-tokens", type=int, default=256)
    ap.add_argument("--prompt-words", type=int, default=0, help="pad the prompt to ~N words to test prefill")
    ap.add_argument("--sweep", default="", help="comma-separated concurrency levels, e.g. 1,4,8,16")
    ap.add_argument("--timeout", type=float, default=300)
    ap.add_argument("--api-key", default=os.environ.get("LLM_API_KEY", ""),
                    help="Bearer key for a gateway (default: $LLM_API_KEY)")
    a = ap.parse_args()

    prompt = "Explain in detail how Kubernetes schedules a pod onto a node."
    if a.prompt_words:
        prompt = ("context " * a.prompt_words) + "\n\n" + prompt

    levels = [int(x) for x in a.sweep.split(",") if x] or [a.concurrency]
    for c in levels:
        total = a.requests or 4 * c
        results, errors, wall = run(a.url, a.model, prompt, a.max_tokens, c, total, a.timeout, a.api_key)
        report(f"concurrency={c:<3}", results, errors, wall)


if __name__ == "__main__":
    main()
