"""T18-D 错误路径与报告服务探针（只读，不改服务/数据）。

1) 非法输入 → 期望 4xx 且文案可读：start 早于 2014-01-01、end<start、universe 不存在、
   benchmark 不存在、表达式非法、未知字段、n_groups 越界、lang 非法。
2) 报告服务：对 lang=zh / lang=en 各跑一个任务 → report_url 200、大小>0、标题语言正确、
   图表字形不含 LastResort（matplotlib 兜底字体 = 中文乱码指纹）。

输出：error_paths_results.json / error_paths.log
"""
from __future__ import annotations

import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _common as C  # noqa: E402

BASE = C.payload()

CASES = [
    {"name": "start_before_min_2013-06-01", "overrides": {"start_date": "2013-06-01", "end_date": "2014-12-31"}, "expect": "4xx"},
    {"name": "end_before_start", "overrides": {"start_date": "2024-06-30", "end_date": "2024-01-01"}, "expect": "4xx"},
    {"name": "universe_bad", "overrides": {"universe": "not_a_universe"}, "expect": "4xx"},
    {"name": "benchmark_bad", "overrides": {"benchmark": "not_a_benchmark"}, "expect": "4xx"},
    {"name": "date_bad_format", "overrides": {"start_date": "20240105"}, "expect": "4xx"},
    {"name": "prompt_empty", "overrides": {"prompt": "   "}, "expect": "4xx"},
    {"name": "n_groups_too_small", "overrides": {"n_groups": 1}, "expect": "4xx"},
    {"name": "n_groups_too_large", "overrides": {"n_groups": 21}, "expect": "4xx"},
    {"name": "lang_bad", "overrides": {"lang": "cn"}, "expect": "4xx"},
    {"name": "expression_unbalanced_paren", "overrides": {"prompt": "rank(ts_delta(close, 20) / ts_shift(close, 20"}, "post": "expect 202+任务 failed 或 4xx"},
    {"name": "expression_unknown_op", "overrides": {"prompt": "ts_ret(close, 20)"}, "post": "expect 202+任务 failed 或 4xx"},
    {"name": "unknown_field", "overrides": {"unknown_field_xyz": 1}, "post": "期望 4xx；当前 pydantic 默认忽略未知字段"},
]


def classify(code: int, final_status: str | None) -> str:
    if 400 <= code < 500:
        return "4xx_reject"
    if code >= 500:
        return "5xx"
    if code == 202:
        return f"accepted_then_{final_status}"
    return f"http_{code}"


def main() -> int:
    C.main_guard()
    client = C.make_client()
    C.append_log("error_paths.log", f"# {time.strftime('%Y-%m-%d %H:%M:%S')} 错误路径探针 {len(CASES)} 例")
    results = []
    for case in CASES:
        body = dict(BASE)
        body.update(case["overrides"])
        rec = C.run_task(client, body, timeout=600.0)
        verdict = classify(rec["submit_http"], rec.get("final_status"))
        readable = bool(rec.get("submit_error")) or bool(rec.get("error"))
        expected_4xx = case.get("expect") == "4xx"
        ok = (400 <= rec["submit_http"] < 500) if expected_4xx else None
        entry = {
            "case": case["name"],
            "request_override": case["overrides"],
            "expectation": case.get("expect") or case.get("post"),
            "submit_http": rec["submit_http"],
            "verdict": verdict,
            "final_status": rec.get("final_status"),
            "task_id": rec.get("task_id"),
            "detail_text": rec.get("submit_error"),
            "task_error_text": rec.get("error"),
            "has_readable_message": readable,
            "expected_4xx": expected_4xx,
            "meets_4xx_expectation": ok,
            "e2e_seconds": rec.get("e2e_seconds"),
        }
        results.append(entry)
        C.append_log(
            "error_paths.log",
            f"{case['name']}: http={rec['submit_http']} verdict={verdict} 文案={'有' if readable else '无'} "
            f"detail={str(rec.get('submit_error'))[:200]!r} task_err={str(rec.get('error'))[:200]!r}",
        )
        time.sleep(1.0)

    # ---- 报告服务探针：zh 与 en 各一份 ----
    report_checks = []
    for lang in ("zh", "en"):
        body = C.payload(lang=lang)
        rec = C.run_task(client, body, timeout=900.0)
        url = (rec.get("brief") or {}).get("report_url")
        item = {"lang": lang, "task_id": rec.get("task_id"), "final_status": rec.get("final_status"),
                "report_status": (rec.get("brief") or {}).get("report_status"), "report_url": url,
                "e2e_seconds": rec.get("e2e_seconds")}
        if rec.get("final_status") == "completed" and not url:
            url = C.wait_for_report(client, rec["task_id"], timeout=180.0)
            item["report_waited_seconds"] = 180
            item["report_url"] = url
        if url:
            r = client.get(f"{C.BASE_URL}{url}", timeout=120)
            html = r.content.decode("utf-8", "errors")
            text_only = re.sub(r"<svg.*?</svg>", "", html, flags=re.S)
            title = re.search(r"<title>(.*?)</title>", html, flags=re.S)
            h1 = re.search(r"<h1[^>]*>(.*?)</h1>", html, flags=re.S)
            try:
                sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
                from quantgpt.report_i18n import report_title  # noqa: PLC0415
                from quantgpt.report import chart_font_signature  # noqa: PLC0415
                expected_title = report_title("top_group", lang)
                glyphs = chart_font_signature(html)
            except Exception as e:
                expected_title = f"<import failed: {e}>"
                glyphs = {}
            h1_text = re.sub(r"<[^>]+>", " ", h1.group(1)).strip() if h1 else None
            item.update({
                "http": r.status_code,
                "bytes": len(r.content),
                "html_title_tag": (title.group(1).strip() if title else None),
                "h1_text": h1_text,
                "expected_title": expected_title,
                "h1_title_matches": bool(h1_text and h1_text.startswith(expected_title)),
                "font_glyphs": glyphs,
                "lastresort_present": any("LastResort" in k for k in glyphs),
                "non_cjk_font_present": any(k in ("Arial", "ArialMT") for k in glyphs),
                "english_section_markers_in_text": [m for m in ("Cumulative Returns", "Sharpe", "Sortino") if m in text_only][:3],
            })
        report_checks.append(item)
        C.append_log("error_paths.log", f"报告 lang={lang}: http={item.get('http')} bytes={item.get('bytes')} "
                                       f"title={item.get('title_found')!r} 匹配={item.get('title_matches')} "
                                       f"字体={item.get('font_glyphs')} LastResort={item.get('lastresort_present')}")

    five_xx = [r for r in results if r["submit_http"] >= 500]
    missed_4xx = [r["case"] for r in results if r["expected_4xx"] and not r["meets_4xx_expectation"]]
    summary = {
        "cases": len(results),
        "five_xx_count": len(five_xx),
        "cases_not_4xx_as_expected": missed_4xx,
        "report_checks": report_checks,
        "cases_detail": results,
    }
    C.write_json("error_paths_results.json", summary)
    print(f"5xx={len(five_xx)} 未按 4xx 拒绝的案例={missed_4xx}")
    for rc in report_checks:
        print(f"report {rc['lang']}: http={rc.get('http')} bytes={rc.get('bytes')} h1_ok={rc.get('h1_title_matches')} "
              f"html_title_tag={rc.get('html_title_tag')!r} fonts={rc.get('font_glyphs')} LastResort={rc.get('lastresort_present')}")
    return 0 if not five_xx and not missed_4xx and all(rc.get("h1_title_matches") and not rc.get("lastresort_present")
                                                       and rc.get("http") == 200 and rc.get("bytes", 0) > 0
                                                       for rc in report_checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
