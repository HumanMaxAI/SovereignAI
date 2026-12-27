"""Shared operator entry point for evaluations and performance measurements."""
import json
import os
from pathlib import Path
import subprocess
import sys

from reports import STACK, Store, annotate_cache, publish_scores, sql


def main():
    profile, project, action, *args = sys.argv[1:]
    store = Store(profile, project)
    if action == "eval" and args[:1] == ["lens"]:
        from lens.publish import publish
        if len(args) != 2:
            sys.exit("Usage: eval lens RUN_ID")
        history = store.history(args[1])
        if not history:
            sys.exit("Run not found in this project.")
        print(json.dumps(publish(store, history[0]), indent=2))
        return 0
    if action == "eval" and args and args[0] in ("history", "show"):
        if (args[0] == "history" and len(args) != 1) or (args[0] == "show" and len(args) != 2):
            sys.exit("Usage: eval history | eval show RUN_ID")
        sql(profile, Path(__file__).with_name("store.sql").read_text(), "postgres")
        history = store.history(args[1] if len(args) == 2 else None)
        if len(args) == 2 and not history:
            sys.exit("Run not found in this profile and project.")
        print(json.dumps(history[0] if len(args) == 2 else history, ensure_ascii=False, indent=2))
        return 0
    if action == "eval" and args and args[0] in ("performance", "moonshot"):
        action = "benchmark" if args.pop(0) == "performance" else "eval"
    if action == "eval" and args[:1] == ["run"]:
        args[0] = "--dataset"
    publish_lens = "--lens" in args
    if publish_lens:
        if action != "eval" or not ("--dataset" in args or "--prompt-injection" in args):
            sys.exit("--lens requires eval run DATASET")
        args.remove("--lens")
    perf = action == "benchmark"
    if perf:
        python = os.environ.get("LITELLM_PYTHON")
        if not python:
            sys.exit("Run through llmops/stack.sh so the image runtime path is resolved.")
        cmd = [str(STACK), profile, "exec", "-T", "litellm",
               python, "/etc/sovereignai/benchmark.py"]
    else:
        cmd = [sys.executable, str(Path(__file__).parent / "moonshot/interface.py"), profile]
    if any(a in args for a in ("-h", "--help", "--export")):
        return subprocess.call(cmd + args)
    result = subprocess.run(cmd + args, stdout=subprocess.PIPE, text=True)
    if result.returncode == 2:
        return 2
    rows, summary = [], {}
    if perf:
        for line in result.stdout.splitlines():
            item = json.loads(line)
            if "summary" in item:
                summary = item["summary"]
            else:
                rows.append(item)
    elif result.stdout.strip():
        payload = json.loads(result.stdout)
        rows = payload if isinstance(payload, list) else [payload]
    try:
        annotate_cache(profile, rows)
    except subprocess.CalledProcessError:
        print("Cache accounting unavailable.", file=sys.stderr)
    for row in rows:
        if perf:
            print(json.dumps(row))
    report = store.save("performance" if perf else "moonshot", rows, result.returncode != 0, summary=summary or None)
    info = {k: report[k] for k in ("usage", "uncached_tokens", "cache_hits", "status")}
    info["run_id"] = report["id"]
    if perf:
        print(json.dumps({"summary": {**summary, **info}}))
    elif rows and rows[0].get("dataset"):
        print(json.dumps(report, indent=2))
    else:
        print(json.dumps({**(rows[0] if rows else {}), **info}, indent=2))
    if not perf and "--request-logs" in args:
        try:
            count = publish_scores(profile, report)
            print(f"Published {count} Moonshot scores to LiteLLM Request Logs.", file=sys.stderr)
        except (subprocess.CalledProcessError, RuntimeError, ValueError):
            sys.exit("Report saved but Request Logs publication failed. Check log IDs and database access.")
    if publish_lens and report["status"] == "ok":
        from lens.publish import publish
        link = publish(store, report)
        print("Lens: " + link["url"], file=sys.stderr)
    return int(report["status"] != "ok")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError:
        sys.exit("Evaluation history unavailable. Check PostgreSQL and any local report path printed above.")
    except RuntimeError as exc:
        sys.exit(str(exc))
    except (ValueError, OSError, KeyError) as exc:
        sys.exit(f"Evaluation failed ({type(exc).__name__}). Check run ID, report directory and service output.")
