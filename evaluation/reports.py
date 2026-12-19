"""Project-scoped evaluation artifacts and PostgreSQL history. No model requests here."""
import base64
from datetime import datetime, timezone
from html import escape
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

HERE = Path(__file__).resolve().parent
STACK = HERE.parent / "llmops/stack.sh"
FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")


def totals(rows):
    result = {}
    for key in FIELDS:
        values = [(row.get("usage") or {}).get(key) for row in rows]
        result[key] = sum(values) if values and None not in values else None
    return result


def sql(profile, query, database="sovereign_eval"):
    result = subprocess.run(
        [str(STACK), profile, "exec", "-T", "postgres", "psql", "-XqAt", "-U", "postgres",
         "-v", "ON_ERROR_STOP=1", "-d", database],
        input=query, text=True, capture_output=True, check=True)
    return result.stdout.strip()


def annotate_cache(profile, rows):
    pending = []
    for row in rows:
        ids = row.pop("_call_ids", [])
        if row.get("mode") != "repeat" or not row.get("cache_enabled"):
            row["cache_hits"] = 0
            row["uncached_tokens"] = (row.get("usage") or {}).get("total_tokens")
            continue
        row.update(cache_hits=None, uncached_tokens=None)
        if ids and all(i and re.fullmatch(r"[a-f0-9-]{36}", i) for i in ids):
            pending.append((row, ids))
    # LiteLLM writes spend logs asynchronously. Never infer a cache hit from latency.
    for attempt in range(26):
        if not pending:
            return
        if attempt:
            time.sleep(1)
        ids = ",".join(f"'{i}'" for _, group in pending for i in group)
        logs = sql(profile, f"""
            SELECT json_build_array(litellm_call_id, cache_hit = 'True', total_tokens)
            FROM "LiteLLM_SpendLogs" WHERE litellm_call_id IN ({ids});
        """, "litellm")
        found = {i: (hit, count) for i, hit, count in map(json.loads, logs.splitlines())}
        for row, group in pending[:]:
            if all(i in found and found[i][0] is not None for i in group):
                row["cache_hits"] = sum(bool(found[i][0]) for i in group)
                counts = [found[i][1] for i in group if not found[i][0]]
                row["uncached_tokens"] = sum(counts) if None not in counts else None
                pending.remove((row, group))


def write(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
        out.write(content)
    os.replace(out.name, path)


def html(title, records, summary=False):
    def cell(value):
        return escape(str(value)) if value is not None else "—"

    headings = ["运行时间 UTC", "类型", "模型", "状态"] if summary else [
        "模型", "场景", "状态", "耗时 / P50 ms", "P95 ms", "首 token P50 ms", "token/s", "向量/s", "精确匹配"]
    headings += ["输入", "输出", "总 token", "未命中缓存 token", "命中次数"]
    body = []
    for r in records:
        if summary:
            ref = f'../../../{r["type"]}/{r["id"]}.html'
            cells = [f'<a href="{escape(ref)}">{cell(r["finished_at"])}</a>', cell(r["type"]),
                     cell(", ".join(r["models"])), cell(r["status"])]
        else:
            cells = [cell(r.get(k)) for k in ("model", "scenario", "status")]
            cells += [cell(r.get("elapsed_ms", r.get("p50_ms")))]
            cells += [cell(r.get(k)) for k in ("p95_ms", "ttft_p50_ms", "output_tokens_per_s",
                                               "vectors_per_s", "exact_match")]
        cells += [cell((r.get("usage") or {}).get(k)) for k in FIELDS]
        cells += [cell(r.get("uncached_tokens")), cell(r.get("cache_hits"))]
        body.append("<tr><td>" + "</td><td>".join(cells) + "</td></tr>")
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)}</title>
<style>body{{font:15px system-ui;color:#183248;background:#f4f7fa;margin:4%}}
small,a{{color:#086762}}section{{overflow:auto}}table{{background:white;border-collapse:collapse;
font-variant-numeric:tabular-nums;white-space:nowrap;width:100%}}th,td{{padding:12px;text-align:left;
border-bottom:1px solid #d7e2eb}}th{{background:#16354a;color:white}}tr:hover{{background:#eef9f8}}</style>
<small>SovereignAI / Evaluation</small><h1>{escape(title)}</h1>
<section><table><thead><tr><th>{'</th><th>'.join(headings)}</th></tr></thead>
<tbody>{''.join(body)}</tbody></table></section>
<p>总 token 包含首次请求和缓存返回的用量。未命中缓存 token 按网关记录统计。— 表示缺少数据或不适用。</p>
<p>性能分位数不含首次请求。Moonshot 单条检查仅验证接口，精确匹配单独列出。</p></html>"""


class Store:
    def __init__(self, profile, project, root=None):
        if profile not in ("opc", "enterprise") or not re.fullmatch("[a-z0-9][a-z0-9_-]*", project):
            raise ValueError("Invalid profile or project")
        self.profile, self.project = profile, project
        self.root = Path(root or os.environ.get("EVAL_REPORT_DIR") or HERE.parent / "reports")
        self.index = self.root / "summary" / project / profile

    def history(self, run_id=None):
        where = f"project='{self.project}' AND profile='{self.profile}'"
        if run_id:
            if not re.fullmatch("[a-zA-Z0-9_-]+", run_id):
                raise ValueError("Invalid run ID")
            where += f" AND id='{run_id}'"
        select = "report" if run_id else "report - 'results'"
        rows = sql(self.profile, f"SELECT {select} FROM runs WHERE {where} ORDER BY finished_at DESC LIMIT 50;")
        return [json.loads(line) for line in rows.splitlines()]

    def save(self, kind, rows, failed=False, finished=None, source="live", summary=None):
        finished = finished or datetime.now(timezone.utc)
        stamp = finished.strftime("%Y%m%dT%H%M%SZ")
        run_id = stamp + "-" + uuid.uuid4().hex[:12]
        for row in rows:
            row.setdefault("scenario", row.get("check", "unknown"))
            row.setdefault("status", "failed" if row.get("errors") or row.get("first_error") else "ok")
        report = dict(schema_version=1, id=run_id, profile=self.profile, project=self.project,
                      type=kind, summary=summary, source=source, finished_at=finished.isoformat(timespec="seconds"),
                      models=sorted({r["model"] for r in rows}), results=rows, usage=totals(rows),
                      status="failed" if failed or not rows or any(r["status"] != "ok" for r in rows) else "ok")
        for field in ("cache_hits", "uncached_tokens"):
            values = [r.get(field) for r in rows]
            report[field] = sum(values) if values and None not in values else None
        path = self.root / kind / run_id
        data = json.dumps(report, ensure_ascii=False, indent=2)
        write(path.with_suffix(".json"), data + "\n")
        total = dict(report, model="合计", scenario=f"{len(rows)} 项")
        write(path.with_suffix(".html"), html(f"{kind} · {self.project} · {stamp}", rows + [total]))
        print(f"Report: {path}.html", file=sys.stderr)
        try:
            self.persist(data)
        except subprocess.CalledProcessError:
            print("Local report saved. PostgreSQL history or index update failed.", file=sys.stderr)
        return report

    def persist(self, data):
        encoded = base64.b64encode(data.encode()).decode()
        sql(self.profile, (HERE / "store.sql").read_text() + f"""
            INSERT INTO runs SELECT doc->>'id', doc->>'profile', doc->>'project',
              (doc->>'finished_at')::timestamptz, doc
              FROM (SELECT convert_from(decode('{encoded}', 'base64'), 'UTF8')::jsonb AS doc) AS payload;
        """, "postgres")
        history = self.history()
        write(self.index / "index.json", json.dumps(history, ensure_ascii=False, indent=2))
        write(self.index / "index.html", html(f"{self.project} · {self.profile} · 最近评测", history, True))
