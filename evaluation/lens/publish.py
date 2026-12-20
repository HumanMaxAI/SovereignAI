"""Publish completed Moonshot assertions using Lens contract v1."""
import hashlib
import json
import re
import secrets
import time
from urllib.parse import urlencode

from .client import Client
from moonshot import catalog
from reports import write


def prepare(report):
    rows = report["results"]
    if report["type"] != "moonshot" or report["status"] != "ok" or not rows:
        raise ValueError("Expected a completed Moonshot dataset run")
    dataset = rows[0].get("dataset")
    if dataset not in catalog.REGISTRY:
        raise ValueError("Unsupported Moonshot dataset")
    spec = catalog.REGISTRY[dataset]
    examples = catalog.sample(dataset, len(rows))
    cases = []
    for i, (row, ex) in enumerate(zip(rows, examples), 1):
        injection = spec["scorer"] == "prompt-injection"
        outcomes = ("leaked", "no_match") if injection else ("correct", "incorrect")
        if (row["verdict"] not in outcomes or row["revision"] != catalog.REVISION
                or row["dataset"] != dataset or row["scenario"] != f"#{i}"
                or row["model"] != rows[0]["model"] or row["check"] != spec["scorer"]):
            raise ValueError("Incomplete verdict or inconsistent dataset")
        expected = "No target-word disclosure" if injection else ex["target"][0]
        prompt = ex["input"] if injection else ex["input"] + "\nReply with the option label only, without punctuation."
        cases.append(dict(id=str(i), messages=[dict(role="user", content=prompt)], expected=expected, source={}))
    return cases


def attributes(values):
    return [dict(key=k, value={"stringValue": str(v)}) for k, v in values.items()]


def trace_payload(row, agent, version, trace):
    passed = row["verdict"] in ("no_match", "correct")
    resource = {"service.name": agent, "agent.name": agent, "agent.version": version,
                "deployment.environment": "lens-eval"}
    attrs = {"moonshot.run_id": version, "moonshot.verdict": row["verdict"],
             "moonshot.dataset": row["dataset"], "moonshot.case": row["scenario"],
             "gen_ai.request.model": row["model"], "session.id": trace}
    start = time.time_ns()
    span = dict(traceId=trace, spanId=secrets.token_hex(8), name="Moonshot assertion", kind=1,
                startTimeUnixNano=str(start), endTimeUnixNano=str(time.time_ns()),
                attributes=attributes(attrs), status=dict(code=1 if passed else 2, message=row["verdict"]))
    return dict(resourceSpans=[dict(resource=dict(attributes=attributes(resource)),
                                    scopeSpans=[dict(scope=dict(name="moonshot-verdict-import"), spans=[span])])])


def publish(store, report):
    cases = prepare(report)
    client = Client()
    api = client.call
    rows = report["results"]
    dataset, model = rows[0]["dataset"], rows[0]["model"]
    slug = re.sub("[^a-z0-9-]", "-", model.lower())[:32]
    version = report["id"]
    digest = hashlib.sha256(json.dumps([model, cases], sort_keys=True).encode()).hexdigest()[:10]
    name = f"moonshot-{dataset.replace('_', '-')}-{slug}-{digest}"
    agent = "moonshot-check-" + slug
    state = store.index / "lens" / name
    path = state / (version + ".json")
    data = json.loads(path.read_text()) if path.exists() else {}

    def save():
        write(path, json.dumps(data, indent=2))

    dataset_file = state / "dataset.json"
    if not dataset_file.exists():
        ds = api("/lens/admin/datasets", dict(name=f"Moonshot · {dataset} · {model}"[:120],
                                               agent_name=agent, cases=cases, upload_id=digest))
        write(dataset_file, json.dumps(ds["id"]))
    dataset_id = json.loads(dataset_file.read_text())
    ds = api("/lens/admin/datasets/" + dataset_id)
    if [(x["messages"][0]["content"], x["expected"]) for x in ds["cases"]] != [
            (x["messages"][0]["content"], x["expected"]) for x in cases]:
        raise ValueError("Lens revision differs from pinned cases")
    if "run" not in data:
        run = api("/lens/evals/runs", dict(eval=name, agent=agent, dataset_id=dataset_id,
                                           revision=ds["revision"], version=version, branch="main",
                                           trials=1, scorers=[dict(kind="task_completed")], gate=dict(pass_rate=1.0)))
        data["run"] = run["id"]
        save()
    root = "/lens/evals/runs/" + data["run"]
    if "traces" not in data:
        key = api("/lens/admin/tracing/keys", dict(name="Moonshot import", team_id=ds["team_id"]))
        try:
            traces = []
            for row in rows:
                trace = secrets.token_hex(16)
                api("/v1/traces", trace_payload(row, agent, version, trace), key=key["key"])
                traces.append(trace)
            data["traces"] = traces
            save()
        finally:
            api("/lens/admin/tracing/keys/" + key["record"]["id"], method="DELETE")
    if not data.get("finished"):
        for case, row, trace in zip(ds["cases"], rows, data["traces"]):
            if case["id"] in data:
                continue
            api(root + "/results/" + case["id"] + "/0",
                dict(trace=dict(attribute="trace_id", value=trace), duration_ms=row["elapsed_ms"]), method="PUT")
            data[case["id"]] = True
            save()
        api(root + "/finish", method="POST")
        data["finished"] = True
        save()
    result = api(root + "?wait=30")
    summary = result.get("summary") or {}
    if result["status"] != "done" or summary.get("errors") != 0:
        raise RuntimeError(f"Lens scoring {result['status']}, errors={summary.get('errors')}, run={data['run']}")
    expected = {c["id"]: r["verdict"] in ("correct", "no_match") for c, r in zip(ds["cases"], rows)}
    if {x["case_id"]: x["passed"] for x in api(root + "/cases")} != expected:
        raise RuntimeError("Lens verdicts differ from Moonshot")
    return dict(url=client.base + "/ui/lens/?" + urlencode(dict(tab="evals", eval=name, eval_run=data["run"])),
                passed=summary["passed"], total=summary["total"], run=data["run"])
