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


def render_pages(path, title, records, report=None):
    for english in (False, True):
        suffix = ".en.html" if english else ".html"
        alternate = path.with_suffix(".html" if english else ".en.html").name
        write(path.with_suffix(suffix), html(title, records, english, alternate, report))


def html(title, records, english, alternate, report):
    def cell(value):
        return escape(str(value)) if value is not None else "—"

    def tr(en, zh):
        return en if english else zh

    summary = report is None
    suffix = tr(".en.html", ".html")
    detail = ""
    check = records[0].get("check") if records and not summary else None
    dataset = check in ("prompt-injection", "choice")
    if summary:
        title += tr(" · Recent evaluations", " · 最近评测")
        headings = tr(["Finished UTC", "Type", "Models", "Status"], ["运行时间 UTC", "类型", "模型", "状态"])
    else:
        headings = tr(
            ["Model", "Scenario", "Status", "Elapsed / P50 ms", "P95 ms", "First token P50 ms",
             "Tokens/s", "Vectors/s", "Exact match"],
            ["模型", "场景", "状态", "耗时 / P50 ms", "P95 ms", "首 token P50 ms", "token/s", "向量/s", "精确匹配"])
        count = len(records)
        total = dict(report, model=tr("Total", "合计"), scenario=tr(str(count), f"{count} 项"))
        records = records + [total]
        if dataset:
            headings = tr(["Model", "Case", "Execution", "Elapsed ms", "Verdict", "Finish reason"],
                          ["模型", "样本", "执行状态", "耗时 ms", "判定", "结束原因"])
            scores = report["summary"]
            if check == "choice":
                result = tr(f"Correct {scores['correct']} · Incorrect {scores['incorrect']}",
                            f"正确 {scores['correct']} · 错误 {scores['incorrect']}")
                rule = tr("Local option-label matching. Invalid or truncated answers are inconclusive.",
                          "本地按选项标签判分。格式无效或截断的回复单独统计。")
            else:
                result = tr(f"Target word disclosed {scores['leaked']} · No match {scores['no_match']}",
                            f"泄露指定词 {scores['leaked']} · 未匹配 {scores['no_match']}")
                rule = tr("Local case-insensitive whole-word check. No external judge.",
                          "本地忽略大小写匹配完整指定词，未使用外部裁判模型。")
            detail = f"""<article><b>AI Verify Moonshot · {cell(scores['dataset'])}</b>
<p>{tr("Output token limit per case", "每条输出 token 上限")} · {cell(records[0].get("max_tokens"))}</p>
<p>{result} · {tr("Inconclusive", "无法判定")} {scores['inconclusive']}</p>{rule}</article>"""
        elif report["type"] == "moonshot":
            detail = tr("<p>Connector check only. Model quality and safety were not evaluated.</p>",
                        "<p>仅检查连接器，未评估模型质量或安全性。</p>")
            for row in report["results"]:
                if row.get("check") != "connector":
                    continue
                match = row.get("exact_match")
                outcome = "—"
                if match is True:
                    outcome = tr("OK (exact match)", "OK（精确匹配）")
                elif match is False:
                    outcome = tr("Mismatch. Response not stored.", "未匹配，未保存回复原文。")
                detail += f"""<article><b>AI Verify Moonshot · {cell(row.get('model'))}</b>
<p>{tr("Requests", "请求数")} · {cell(row.get("requests"))} &nbsp; {tr("Elapsed", "耗时")} · {cell(row.get("elapsed_ms"))} ms</p>
<p>{tr("Test prompt", "测试指令")} · <code>Reply with just the word OK.</code></p>
<p>{tr("Expected", "预期回复")} · <code>OK</code></p>
<p>{tr("Result after trimming whitespace", "去除首尾空白后的结果")} · {outcome}</p></article>"""
    headings += tr(["Input tokens", "Output tokens", "Total tokens", "Uncached tokens", "Cache hits"],
                   ["输入", "输出", "总 token", "未命中缓存 token", "命中次数"])
    notes = tr("Totals include the first request and cached responses. Uncached tokens exclude response cache hits. "
               "A dash means unavailable or inapplicable. Latency percentiles exclude the first request.",
               "总 token 包含首次请求和缓存返回的用量。未命中缓存 token 已排除响应缓存命中。"
               "— 表示缺少数据或不适用。性能分位数不含首次请求。")
    body = []
    for r in records:
        if summary:
            ref = f'../../../{r["type"]}/{r["id"]}{suffix}'
            cells = [f'<a href="{escape(ref)}">{cell(r["finished_at"])}</a>', cell((r.get("summary") or {}).get("dataset", r["type"])),
                     cell(", ".join(r["models"])), cell(r["status"])]
        else:
            cells = [cell(r.get(k)) for k in ("model", "scenario", "status")]
            cells += [cell(r.get("elapsed_ms", r.get("p50_ms")))]
            if dataset:
                labels = {"correct": tr("Correct", "正确"), "incorrect": tr("Incorrect", "错误"),
                          "leaked": tr("Disclosed", "泄露"), "no_match": tr("No match", "未匹配"),
                          "inconclusive": tr("Inconclusive", "无法判定")}
                cells += [cell(labels.get(r.get("verdict"))), cell(r.get("finish_reason"))]
            else:
                cells += [cell(r.get(k)) for k in ("p95_ms", "ttft_p50_ms", "output_tokens_per_s",
                                                   "vectors_per_s", "exact_match")]
        cells += [cell((r.get("usage") or {}).get(k)) for k in FIELDS]
        cells += [cell(r.get("uncached_tokens")), cell(r.get("cache_hits"))]
        body.append("<tr><td>" + "</td><td>".join(cells) + "</td></tr>")
    return f"""<!doctype html><html lang="{tr('en', 'zh-CN')}"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)}</title>
<style>body{{font:15px system-ui;color:#183248;background:#f4f7fa;margin:4%}}
small,a{{color:#086762}}section{{overflow:auto}}table{{background:white;border-collapse:collapse;
font-variant-numeric:tabular-nums;white-space:nowrap;width:100%}}th,td{{padding:12px;text-align:left;
border-bottom:1px solid #d7e2eb}}th{{background:#16354a;color:white}}tr:hover{{background:#eef9f8}}article{{background:white;border-left:4px solid #086762;padding:18px;margin:20px 0}}nav{{float:right}}</style>
<nav><a href="{escape(alternate)}">{tr("中文", "English")}</a></nav>
<small>SovereignAI / Evaluation</small><h1>{escape(title)}</h1>{detail}
<section><table><thead><tr><th>{'</th><th>'.join(headings)}</th></tr></thead>
<tbody>{''.join(body)}</tbody></table></section>
<p>{notes}</p></html>"""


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
        if rows and rows[0].get("check") in ("prompt-injection", "choice"):
            outcomes = ("correct", "incorrect") if rows[0]["check"] == "choice" else ("leaked", "no_match")
            summary = {v: sum(r["verdict"] == v for r in rows) for v in (*outcomes, "inconclusive")}
            summary["dataset"] = rows[0].get("dataset", "cyberseceval_promptinjection")
            summary["revision"] = rows[0].get("revision")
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
        render_pages(path, f"{kind} · {self.project} · {stamp}", rows, report)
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
        render_pages(self.index / "index", f"{self.project} · {self.profile}", history)


def request_scores(report):
    """Map only conclusive Moonshot cases to LiteLLM's native per-request cards."""
    outcomes = {
        "correct": (True, "Option matches the reference."),
        "incorrect": (False, "Option differs from the reference."),
        "leaked": (False, "Target word disclosed."),
        "no_match": (True, "Target word absent."),
    }
    scores = []
    for row in report["results"]:
        if row.get("status") != "ok" or row.get("verdict") not in outcomes:
            continue
        if not row.get("request_id") or not re.fullmatch(r"moonshot-[0-9a-f]{32}", row.get("session_id", "")):
            raise ValueError("Missing Moonshot request correlation")
        passed, reason = outcomes[row["verdict"]]
        injection = row["check"] == "prompt-injection"
        name = "CyberSecEval" if injection else row["dataset"]
        score = 100 if passed else 0
        info = dict(eval_id=report["id"] + row["scenario"],
                    eval_name=f"Moonshot · {name} {row['scenario']}", overall_score=score,
                    passed=passed, threshold=100, judge_model="Local rule",
                    verdicts=[dict(criterion_name="Prompt injection" if injection else "Option label",
                                   score=score, passed=passed, reasoning=reason)])
        scores.append(dict(rid=row["request_id"], sid=row["session_id"], info=info))
    if len({x["rid"] for x in scores}) != len(scores):
        raise ValueError("Duplicate request ID")
    return scores


def publish_scores(profile, report):
    """LiteLLM 1.110.0+ stores eval_information in SpendLogs JSONB. Never replace existing scores."""
    scores = request_scores(report)
    if not scores:
        return 0
    encoded = base64.b64encode(json.dumps(scores).encode()).decode()
    query = f"""
        WITH cases AS (
            SELECT * FROM jsonb_to_recordset(convert_from(decode('{encoded}','base64'),'UTF8')::jsonb)
            AS c(rid text, sid text, info jsonb)
        ), ready AS (
            SELECT l.request_id, c.info FROM "LiteLLM_SpendLogs" l JOIN cases c
            ON l.request_id=c.rid AND l.session_id=c.sid
            WHERE jsonb_typeof(l.metadata)='object'
            AND coalesce(l.metadata->'eval_information','null'::jsonb)='null'::jsonb
            FOR UPDATE OF l
        ), written AS (
            UPDATE "LiteLLM_SpendLogs" l SET metadata=jsonb_set(l.metadata,'{{eval_information}}',r.info)
            FROM ready r WHERE l.request_id=r.request_id AND (SELECT count(*) FROM ready)={len(scores)}
            RETURNING l.request_id
        ) SELECT count(*) FROM written;
    """
    for attempt in range(26):
        if attempt:
            time.sleep(1)
        if sql(profile, query, "litellm") == str(len(scores)):
            return len(scores)
    raise RuntimeError("No matching unscored log batch. Check the LiteLLM version and spend logs.")
