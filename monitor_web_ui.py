"""监控 Web UI：展示进度、文件列表，并支持运行/测试模式下的手动爬取与上传。"""

from __future__ import annotations

import logging
import time
from datetime import date
from functools import wraps

from flask import Flask, jsonify, render_template_string, request

from crawl_ccdi_regulations import CCDI_CATEGORY_PATHS
from backup_migrator import BackupMigrationController

logger = logging.getLogger(__name__)


def _safe_api(name: str):
    """接口兜底：任何异常都转成 JSON 错误，别让一次请求把整个 UI 线程带崩。"""

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                logger.exception("接口 %s 处理失败", name)
                return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

        return wrapper

    return decorator


def _ccdi_category_rows(snap: dict) -> list[dict]:
    """把「子分类定义 + 状态文件里的进度 + 已登记文档数」合并成界面用的列表。"""
    status = (snap.get("category_status", {}) or {}).get("ccdi", {}) or {}
    counts: dict[str, int] = {}
    for doc in (snap.get("documents", {}) or {}).values():
        if doc.get("source") != "ccdi":
            continue
        path = doc.get("category_path") or ""
        counts[path] = counts.get(path, 0) + 1
    rows = []
    for main_cat, sub_cat, code in CCDI_CATEGORY_PATHS:
        entry = status.get(code) or {}
        name = f"{main_cat}/{sub_cat}"
        crawled = counts.get(name, 0)
        total = entry.get("total")
        estimated = bool(entry.get("total_estimated", True))
        state = entry.get("status") or "pending"
        derived = False
        # 重新启动时分类状态会被重置成 pending：已登记数达到总数就说明这个分类是完成的
        if state == "pending" and total and crawled >= int(total):
            state = "done"
            derived = True  # 这是「此前已完成」，不是本次刚扫完
        # 标了完成、但登记数明显少于（精确的）总数：说明那一轮没真正爬全
        if state == "done" and not estimated and total and crawled < int(total):
            state = "partial"
        rows.append(
            {
                "code": code,
                "main": main_cat,
                "sub": sub_cat,
                "name": name,
                "total": total,
                "total_estimated": estimated,
                "crawled": crawled,
                "status": state,
                "derived": derived,
                "reason": entry.get("reason") or "",
            }
        )
    # ---- 「其他」统计：一级/二级都用减法算 ----
    main_totals: dict[str, int] = {}
    for code, main_name in (
        ("law_validity_01", "党内法规制度"),
        ("law_validity_02", "国家法律法规"),
    ):
        entry = status.get(code) or {}
        value = entry.get("total")
        if isinstance(value, int):
            main_totals[main_name] = value
    subs_by_main: dict[str, list[int]] = {}
    subs_count: dict[str, int] = {}
    for main_cat, sub_cat, code in CCDI_CATEGORY_PATHS:
        subs_count[main_cat] = subs_count.get(main_cat, 0) + 1
        entry = status.get(code) or {}
        value = entry.get("total")
        if isinstance(value, int):
            subs_by_main.setdefault(main_cat, []).append(value)

    for main_name in ("党内法规制度", "国家法律法规"):
        name = f"{main_name}/其他"
        crawled = counts.get(name, 0)
        total = None
        totals = subs_by_main.get(main_name, [])
        if (
            main_name in main_totals
            and len(totals) == subs_count.get(main_name, 0)
        ):
            total = max(0, main_totals[main_name] - sum(totals))
        rows.append(
            {
                "code": f"other_{main_name}",
                "main": main_name,
                "sub": "其他",
                "name": name,
                "total": total,
                "total_estimated": False,
                "crawled": crawled,
                # 「其他」是兜底目录，不参与"待爬/部分完成"判断，统一显示完成
                "status": "done",
                "derived": False,
                "reason": "" if total is not None else "总数未知（缺一级目录统计）",
            }
        )

    overall = ((snap.get("total_estimate") or {}).get("ccdi") or {}).get("value")
    other_total = None
    if isinstance(overall, int) and len(main_totals) == 2:
        other_total = max(0, overall - sum(main_totals.values()))
    crawled = counts.get("其他", 0)
    rows.append(
            {
                "code": "other_root",
                "main": "其他",
                "sub": "",
                "name": "其他（未归类）",
                "total": other_total,
                "total_estimated": False,
                "crawled": crawled,
                "status": "done",
                "derived": False,
                "reason": "",
            }
        )
    return rows


HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>纪律法规爬虫监控</title>
  <style>
    * { box-sizing: border-box; }
    body { font-family: -apple-system, "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif; margin: 0 auto; padding: 26px 22px 60px; max-width: 1200px; background: #f4f6fb; color: #1f2937; font-size: 14px; line-height: 1.5; }
    h1 { margin: 0 0 6px; font-size: 22px; letter-spacing: .3px; }
    h1::before { content: ""; display: inline-block; width: 6px; height: 20px; border-radius: 3px; background: #2563eb; margin-right: 10px; vertical-align: -3px; }
    .sub { color: #6b7280; margin: 0 0 22px; font-size: 13px; }
    .card { background: #fff; border: 1px solid #e8edf5; border-radius: 12px; padding: 18px 20px; box-shadow: 0 1px 3px rgba(16,24,40,.05); margin-bottom: 18px; }
    .card h2 { font-size: 15px; margin: 0 0 14px; color: #111827; font-weight: 600; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 18px; align-items: stretch; margin-bottom: 18px; }
    .grid .card { margin-bottom: 0; }
    .progress-card { position: relative; text-align: center; }
    .progress-card .stat-row { justify-content: center; }
    .pc-title { font-size: 20px; font-weight: 700; letter-spacing: .5px; color: #111827; margin: 0 0 10px; }
    .pc-num { font-size: 26px; font-weight: 700; color: #111827; margin: 8px 0 2px; }
    .pc-msg { font-size: 13px; color: #6b7280; margin-top: 8px; word-break: break-word; }
    /* 中纪检「上次区间」小标签 */
    .range-tags { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; align-items: center; }
    .tag-range-label { background: #f1f5f9; color: #64748b; border: 1px solid #e2e8f0; }
    .tag-range-fwd { background: #e0edff; color: #1d4ed8; border: 1px solid #c7ddfd; }
    .tag-range-back { background: #f3e8ff; color: #7e22ce; border: 1px solid #e9d5ff; }
    .tag-range-max { background: #dcfce7; color: #15803d; border: 1px solid #bbf7d0; }
    .tag-failed { background: #fee2e2; color: #b91c1c; border: 1px solid #fecaca; }
    .tag-noupdate { background: #ccfbf1; color: #0f766e; border: 1px solid #99f6e4; }
    .mini-btn { padding: 3px 10px; border: 1px solid #fecaca; border-radius: 999px;
      background: #fff1f2; color: #b91c1c; font-size: 12px; cursor: pointer; }
    .mini-btn:hover:not(:disabled) { background: #ffe4e6; }
    .agent-overview { display: grid; grid-template-columns: minmax(310px, .82fr) minmax(520px, 1.55fr); gap: 18px; align-items: stretch; }
    .agent-libs { display: flex; flex-direction: column; gap: 18px; min-height: 100%; }
    .agent-libs > .card { flex: 1 1 0; margin-bottom: 0; display: flex; flex-direction: column; justify-content: flex-start; padding-top: 18px; }
    .agent-task-card { display: flex; flex-direction: column; height: 100%; }
    .agent-dataset-card { text-align: center; min-width: 0; padding-left: 14px; padding-right: 14px; background: linear-gradient(180deg, #f7fbff 0%, #edf5ff 100%); border-color: #d9e8f8; }
    .agent-dataset-card .stat-row { justify-content: center; }
    .agent-dataset-card .lib-title { text-align: center; }
    .lib-id { margin-top: 7px; padding: 7px 2px; text-align: center; white-space: nowrap; font-family: Consolas, "Courier New", monospace; font-size: 10.8px; line-height: 1.45; color: #475569; background: #f8fafc; border: 1px solid #eef2f7; border-radius: 7px; overflow: hidden; }
    .task-id-list { display: flex; flex-wrap: wrap; gap: 5px; max-height: 156px; overflow: auto; margin-top: 8px; }
    .retry-box { border: 1px solid #fecaca; border-radius: 8px; background: #fff7f7; margin-top: 9px; overflow: hidden; }
    .retry-box > summary { cursor: pointer; list-style: none; padding: 6px 8px; color: #b91c1c; font-size: 12px; font-weight: 600; }
    .retry-box > summary::-webkit-details-marker { display: none; }
    .retry-box > summary::before { content: "▸"; display: inline-block; margin-right: 5px; color: #ef4444; }
    .retry-box[open] > summary::before { transform: rotate(90deg); }
    .retry-box .task-id-list { padding: 0 7px 7px; margin-top: 0; max-height: 130px; }
    .backfill-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin: 12px 0; }
    .backfill-mini { border: 1px solid #dfe6f0; border-radius: 11px; padding: 12px; background: linear-gradient(180deg, #fff 0%, #f8fafc 100%); min-width: 0; box-shadow: 0 2px 8px rgba(15,23,42,.04); }
    .backfill-mini .bf-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 9px; }
    .backfill-mini .bf-title { font-size: 14px; font-weight: 700; color: #1e293b; }
    .bf-section { min-width: 0; }
    .bf-section-title { display: flex; align-items: center; gap: 6px; margin-bottom: 7px; }
    .bf-section-title .tag { font-weight: 600; }
    .bf-divider { height: 1px; background: linear-gradient(90deg, transparent, #d8e0eb 12%, #d8e0eb 88%, transparent); margin: 12px 0; }
    .bf-num-line { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; margin: 5px 0; }
    .backfill-mini .bf-num { font-size: 19px; font-weight: 750; color: #111827; }
    .backfill-mini .bf-msg { font-size: 11px; color: #64748b; margin-top: 5px; line-height: 1.45; word-break: break-word; }
    .backfill-mini .bar { height: 6px; margin-top: 6px; }
    .bf-tags { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 8px; }
    .bf-tags .tag { font-size: 10.5px; padding: 2px 7px; background: #eef4fb; color: #31547a; border: 1px solid #dae7f5; }
    .bf-error { margin-top: 8px; padding: 6px 8px; border-radius: 7px; background: #fff1f2; border: 1px solid #fecdd3; color: #b91c1c; font-size: 11px; text-align: left; word-break: break-word; }
    .year-panel { margin-top: 12px; border-top: 1px solid #e5eaf2; padding-top: 11px; }
    .year-panel > summary { cursor: pointer; list-style: none; display: flex; align-items: center; flex-wrap: wrap; gap: 8px; color: #1e293b; font-weight: 600; }
    .year-panel > summary::-webkit-details-marker { display: none; }
    .year-panel > summary::before { content: "▸"; color: #94a3b8; display: inline-block; }
    .year-panel[open] > summary::before { transform: rotate(90deg); }
    .year-table-wrap { max-height: 340px; overflow: auto; margin-top: 9px; border: 1px solid #e5eaf2; border-radius: 8px; }
    .year-table { width: 100%; border-collapse: collapse; font-size: 11.5px; }
    .year-table th { position: sticky; top: 0; background: #f8fafc; color: #64748b; padding: 7px 8px; text-align: left; z-index: 1; }
    .year-table td { padding: 6px 8px; border-top: 1px solid #eef2f7; vertical-align: top; }
    .year-table .year-column-col { width: 92px; }
    .year-table .year-column { white-space: nowrap; }
    .year-table .page-position-col { width: 124px; }
    .year-table .page-position { white-space: nowrap; }
    .year-table .year-description { min-width: 310px; line-height: 1.65; }
    .year-table .year-description .bf-tags { margin-top: 0; }
    .year-table tr.current td { background: #eff6ff; }
    .year-table tr.current td:first-child { box-shadow: inset 3px 0 0 #3b82f6; }
    .year-table tr.year-main-row { cursor: pointer; }
    .year-table tr.year-main-row:hover td { background: #f8fbff; }
    .year-table tr.year-page-detail td { background: #f8fafc; padding: 8px 12px; }
    .year-page-table { width: 100%; border-collapse: collapse; font-size: 11px; }
    .year-page-table th, .year-page-table td { padding: 4px 7px; border-bottom: 1px solid #edf1f6; text-align: left; }
    .year-page-table th { color: #64748b; font-weight: 600; background: transparent; position: static; }
    .year-page-table .page-index { padding-left: 24px; width: 140px; white-space: nowrap; }
    .year-page-table .page-counts { width: 112px; white-space: nowrap; }
    .year-page-table .page-status { width: 96px; white-space: nowrap; }
    .year-page-table .page-ids { min-width: 360px; }
    .page-id-details > summary { cursor: pointer; color: #2563eb; font-size: 11px; list-style: none; display: flex; align-items: center; flex-wrap: wrap; gap: 5px; }
    .page-id-details > summary::-webkit-details-marker { display: none; }
    .page-id-details > summary::before { content: "▸"; display: inline-block; margin-right: 4px; }
    .page-id-details[open] > summary::before { transform: rotate(90deg); }
    .page-id-details .tag, .year-table .inline-num { padding: 1px 6px; font-size: 10.5px; }
    .page-id-box { margin-top: 6px; padding: 6px 8px; border-radius: 7px; border: 1px solid; line-height: 2; }
    .page-id-box.web { background: #eff6ff; border-color: #bfdbfe; }
    .page-id-box.local { background: #ecfdf5; border-color: #bbf7d0; }
    .page-id-box .box-label { display: inline-block; margin-right: 6px; font-weight: 600; font-size: 10.5px; }
    .page-id-box.web .box-label { color: #1d4ed8; }
    .page-id-box.local .box-label { color: #15803d; }
    .id-chip { display: inline-block; margin: 2px 4px 2px 0; padding: 1px 6px; border-radius: 5px; border: 1px solid; font-size: 10.5px; line-height: 1.45; }
    .id-chip.web { color: #1e40af; background: #dbeafe; border-color: #93c5fd; }
    .id-chip.local { color: #166534; background: #dcfce7; border-color: #86efac; }
    .id-chip.unmatched { color: #991b1b; background: #fee2e2; border-color: #f87171; font-weight: 700; }
    .year-progress-mini { height: 4px; background: #e8ecf4; border-radius: 999px; overflow: hidden; margin-top: 4px; min-width: 72px; }
    .year-progress-mini > span { display: block; height: 100%; background: linear-gradient(90deg, #60a5fa, #2563eb); }
    @media (max-width: 640px) { .backfill-grid { grid-template-columns: 1fr; } }
    .version-families { margin-top: 4px; }
    .section-toggle { border: none; background: transparent; color: #64748b; cursor: pointer; font-size: 12px; padding: 2px 5px; }
    .version-controls { display: flex; align-items: center; flex-wrap: wrap; gap: 9px; margin: 10px 0; }
    .version-controls input[type="search"] { flex: 1 1 260px; min-width: 180px; padding: 7px 9px; border: 1px solid #d5dbe5; border-radius: 8px; }
    .version-controls select { padding: 5px 7px; border: 1px solid #d5dbe5; border-radius: 6px; background: #fff; }
    .version-pager { display: flex; justify-content: center; align-items: center; flex-wrap: wrap; gap: 7px; margin-top: 12px; }
    .version-pager button { padding: 5px 10px; border: 1px solid #d5dbe5; border-radius: 7px; background: #fff; cursor: pointer; }
    .version-pager button.active { background: #2563eb; border-color: #2563eb; color: #fff; }
    .version-pager input { width: 54px; padding: 5px 7px; border: 1px solid #d5dbe5; border-radius: 6px; text-align: center; }
    .version-family { border: 1px solid #e5eaf2; border-radius: 9px; margin-top: 8px; background: #fbfcfe; }
    .version-family > summary { cursor: pointer; padding: 9px 11px; list-style: none; display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
    .version-family > summary::-webkit-details-marker { display: none; }
    .version-family > summary::before { content: "▸"; color: #94a3b8; }
    .version-family[open] > summary::before { transform: rotate(90deg); }
    .version-row { display: grid; grid-template-columns: minmax(130px, 160px) minmax(220px, 1.25fr) minmax(180px, 1fr) 112px; gap: 12px; padding: 8px 11px; border-top: 1px solid #eef1f6; align-items: start; font-size: 12px; }
    .version-row > div { min-width: 0; overflow-wrap: anywhere; }
    .version-row .tag { max-width: 100%; white-space: normal; word-break: break-all; }
    .version-row.latest { background: #f0fdf4; }
    .version-row.version-head { background: #f8fafc; color: #64748b; font-weight: 600; font-size: 11px; }
    .badge-latest { background: #dcfce7; color: #15803d; border: 1px solid #bbf7d0; }
    .dialog-mask { position: fixed; inset: 0; background: rgba(15,23,42,.48); display: none; align-items: center; justify-content: center; padding: 20px; z-index: 50; }
    .dialog-mask.open { display: flex; }
    .dialog-box { width: min(560px, 100%); background: #fff; border-radius: 14px; padding: 22px; box-shadow: 0 24px 60px rgba(15,23,42,.25); }
    .dialog-box h3 { margin: 0 0 10px; color: #991b1b; }
    .dialog-box p { margin: 8px 0; color: #475569; line-height: 1.7; }
    .dialog-actions { display: flex; justify-content: flex-end; gap: 10px; margin-top: 18px; }
    .dialog-actions button { padding: 8px 16px; border-radius: 8px; border: 1px solid #d5dbe5; background: #fff; cursor: pointer; }
    .dialog-actions .danger { color: #fff; background: #dc2626; border-color: #dc2626; }
    @media (max-width: 900px) { .agent-overview { grid-template-columns: 1fr; } .version-row { grid-template-columns: 64px 1fr; } }
    /* 中纪检：子分类进度 + 右侧两张卡片，等高排列 */
    .ccdi-bottom { display: flex; gap: 16px; align-items: stretch; margin-bottom: 18px; }
    .ccdi-cat-col { flex: 1 1 auto; min-width: 0; display: flex; }
    .ccdi-cat-col > .card { flex: 1 1 auto; margin-bottom: 0; }
    .ccdi-side { flex: 0 0 360px; display: flex; flex-direction: column; gap: 16px; }
    .ccdi-side .card { margin-bottom: 0; }
    .ccdi-side .card:last-child { flex: 1 1 auto; display: flex; flex-direction: column; }
    .range-tags { border: 1px solid #e6ebf3; background: #fbfcfe; border-radius: 10px;
      padding: 8px; display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
    .range-tags .tag { text-align: center; }
    .range-tags .tag-range-label { grid-column: 1 / -1; text-align: left; }
    .failed-actions { display: flex; gap: 8px; margin-top: 8px; }
    .failed-ids { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; max-height: 190px; overflow: auto; }
    .side-title { font-size: 15px; font-weight: 600; color: #111827; margin-bottom: 10px; }
    @media (max-width: 900px) {
      .ccdi-bottom { flex-direction: column; }
      .ccdi-side { flex: 0 0 auto; }
    }
    .pc-stop { position: absolute; top: 14px; right: 14px; width: 32px; height: 32px; font-size: 12px; }
    .pc-stop:hover:not(:disabled) { box-shadow: 0 4px 10px rgba(239,68,68,.28); }
    .stat { font-size: 24px; font-weight: 650; color: #111827; margin-top: 4px; }
    .lib-title { font-size: 15px; font-weight: 600; margin-bottom: 6px; }
    .card-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
    .card-head h2 { margin: 0; }
    .th-sort { cursor: pointer; user-select: none; white-space: nowrap; }
    .th-sort .arrow { font-size: 10px; color: #bbb; margin-left: 4px; }
    .th-sort.active { color: #2563eb; }
    .th-sort.active .arrow { color: #2563eb; }
    .files-controls { display: flex; align-items: center; gap: 8px; font-size: 13px; }
    .files-controls button { padding: 5px 12px; border: 1px solid #d5dbe5; border-radius: 8px; background: #fff; cursor: pointer; font-size: 12px; color: #374151; transition: .15s; }
    .files-controls button:hover:not(:disabled) { border-color: #93b4f5; color: #2563eb; }
    .files-controls button:disabled { opacity: .5; cursor: not-allowed; }
    .files-controls select { padding: 4px 6px; border: 1px solid #d5dbe5; border-radius: 6px; font-size: 12px; }
    .pager { display: inline-flex; gap: 3px; align-items: center; }
    .pager button { min-width: 26px; padding: 3px 6px !important; font-size: 12px; border: 1px solid #d5dbe5; border-radius: 6px; background: #fff; color: #374151; cursor: pointer; }
    .pager button:hover:not(:disabled):not(.active) { border-color: #93b4f5; color: #2563eb; }
    .pager button.active { background: #2563eb; border-color: #2563eb; color: #fff; cursor: default; }
    .pager .gap { color: #9aa3af; font-size: 12px; padding: 0 2px; user-select: none; }
    .tag-cat { background: #e0f2fe; color: #0369a1; }
    .tag-src-ccdi { background: #dbeafe; color: #1d4ed8; }
    .tag-src-bit { background: #ede9fe; color: #6d28d9; }
    .tag-yes { background: #dcfce7; color: #15803d; }
    .tag-no { background: #f1f5f9; color: #64748b; }
    .tag-time { background: #eef2f7; color: #334155; border: 1px solid #e2e8f0; font-family: Consolas, "Courier New", monospace; }
    .tag-time.next { background: #e0edff; color: #1d4ed8; border-color: #c7ddfd; }
    .files-table { table-layout: fixed; }
    .files-table td { word-break: break-word; }
    .files-table td:first-child, .files-table td:last-child { white-space: nowrap; }
    .alert { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; padding: 10px 14px; border-radius: 8px; margin-bottom: 12px; font-size: 13px; }
    .alert-error { background: #fee2e2; color: #991b1b; border: 1px solid #fecaca; }
    .alert-warning { background: #fef3c7; color: #92400e; border: 1px solid #fde68a; }
    .alert-info { background: #dbeafe; color: #1e40af; border: 1px solid #bfdbfe; }
    .alert button { border: none; background: transparent; cursor: pointer; color: inherit; font-size: 12px; text-decoration: underline; flex: 0 0 auto; }
    .stat-row { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
    .pill { display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 12px; }
    .pill.done { background: #dcfce7; color: #15803d; }
    .pill.running { background: #dbeafe; color: #1d4ed8; }
    .pill.pending { background: #fef3c7; color: #b45309; }
    .pill.failed { background: #fee2e2; color: #b91c1c; }
    .muted { color: #6b7280; font-size: 13px; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 9px 10px; border-bottom: 1px solid #eef1f6; vertical-align: top; }
    th { background: #f8fafc; color: #4b5563; font-weight: 600; position: sticky; top: 0; z-index: 1; }
    tbody tr:hover { background: #f8fbff; }
    .bar { height: 8px; background: #e8ecf4; border-radius: 999px; overflow: hidden; margin-top: 8px; }
    .bar > span { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, #60a5fa, #2563eb); transition: width .3s ease; }
    .bar.indeterminate > span { width: 38%; background: linear-gradient(90deg, #bfdbfe, #60a5fa); animation: indet 1.3s linear infinite; }
    @keyframes indet { 0% { margin-left: -38%; } 100% { margin-left: 100%; } }
    .note { margin-top: 8px; font-size: 12px; color: #b45309; background: #fffbeb; border: 1px solid #fde68a; border-radius: 8px; padding: 5px 9px; }
    .skipped-list { margin-top: 6px; display: flex; flex-direction: column; gap: 4px; }
    .skipped-item { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 12px; color: #7c2d12; background: #fff7ed; border: 1px solid #fed7aa; border-radius: 6px; padding: 3px 8px; }
    .skipped-item .sk-cat { font-weight: 600; word-break: break-all; }
    .skipped-item .sk-reason { flex: 0 0 auto; color: #9a3412; background: #ffedd5; border-radius: 999px; padding: 1px 8px; font-size: 11px; }
    /* 子分类进度面板（整行、可折叠） */
    .cat-panel > summary { cursor: pointer; list-style: none; display: flex; align-items: center; gap: 10px; padding: 2px 0 10px; }
    .cat-panel > summary::-webkit-details-marker { display: none; }
    .cat-panel > summary::before { content: "▸"; color: #94a3b8; transition: transform .15s; display: inline-block; }
    .cat-panel[open] > summary::before { transform: rotate(90deg); }
    .cat-summary-title { font-weight: 600; color: #111827; font-size: 14px; }
    .cat-summary-meta { color: #64748b; font-size: 12.5px; }
    .cat-table { width: 100%; border-collapse: collapse; font-size: 13px; }
    .cat-table th { text-align: left; padding: 7px 10px; background: #f8fafc; color: #64748b; font-weight: 600; border-bottom: 1px solid #eef1f6; position: static; }
    .cat-table td { padding: 6px 10px; border-bottom: 1px solid #f1f5f9; vertical-align: middle; }
    .cat-table tr.current td { background: #eff6ff; }
    .cat-table tr.current td:first-child { box-shadow: inset 3px 0 0 #3b82f6; }
    .cat-table .num { font-family: Consolas, "Courier New", monospace; color: #475569; white-space: nowrap; }
    .cat-table .progress-mini { height: 5px; background: #e8ecf4; border-radius: 999px; overflow: hidden; margin-top: 4px; min-width: 90px; }
    .cat-table .progress-mini > span { display: block; height: 100%; background: linear-gradient(90deg, #60a5fa, #2563eb); }
    .cat-scroll { max-height: 380px; overflow-y: auto; }
    .tag-cat-pending { background: #f1f5f9; color: #64748b; }
    .tag-cat-running { background: #dbeafe; color: #1d4ed8; }
    .tag-cat-done { background: #dcfce7; color: #15803d; }
    .tag-cat-skipped { background: #fee2e2; color: #b91c1c; }
    .tag-cat-interrupted { background: #fef3c7; color: #b45309; }
    .tag-cat-partial { background: #ffedd5; color: #c2410c; }
    .tag-retry { background: #fff7ed; color: #9a3412; border: 1px solid #fed7aa; }
    .tag-retry-pending { background: #eef4ff; color: #1d4ed8; border: 1px solid #d6e4ff; }
    .url-line { font-family: Consolas, "Courier New", monospace; font-size: 11.5px; color: #475569; word-break: break-all; }
    .url-line.prev { color: #94a3b8; font-size: 11px; }
    .tag-http { font-family: Consolas, monospace; font-size: 11px; padding: 1px 6px; border-radius: 4px; background: #e5e7eb; color: #374151; }
    .tag-http.ok { background: #dcfce7; color: #15803d; }
    .tag-http.redirect { background: #dbeafe; color: #1d4ed8; }
    .tag-http.bad { background: #fee2e2; color: #b91c1c; }
    .tag-no-retry { background: #f8fafc; color: #94a3b8; border: 1px solid #e2e8f0; }
    .tag { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; }
    .running { background: #dbeafe; color: #1d4ed8; }
    .idle { background: #e5e7eb; color: #374151; }
    .error { background: #fee2e2; color: #b91c1c; }
    .progress-card.is-error { border-color: #fca5a5; box-shadow: 0 0 0 3px rgba(239,68,68,.08); }
    .progress-card.progress-ccdi { background: linear-gradient(180deg, #f5f9ff 0%, #eaf3ff 100%); border-color: #d6e7fb; }
    .progress-card.progress-bit { background: linear-gradient(180deg, #f9f7ff 0%, #f0ebff 100%); border-color: #e3dafb; }
    .controls { display: flex; flex-wrap: wrap; gap: 14px; align-items: flex-end; }
    .controls label { font-size: 13px; color: #444; display: flex; flex-direction: column; gap: 4px; }
    .controls select, .controls input { padding: 7px 9px; border: 1px solid #d5dbe5; border-radius: 8px; font-size: 13px; background: #fff; color: #1f2937; }
    .controls select:focus, .controls input:focus { outline: none; border-color: #93b4f5; box-shadow: 0 0 0 3px rgba(37,99,235,.12); }
    .controls button { padding: 8px 15px; border: none; border-radius: 8px; cursor: pointer; font-size: 13px; background: #eef1f6; color: #374151; transition: .15s; }
    .controls button:hover:not(:disabled) { filter: brightness(.96); }
    #top_btn_upload { background: #16a34a; color: #fff; }
    /* 图标按钮：顶栏控制按钮与卡片内的终止按钮共用 */
    button.icon-btn { padding: 0; border: none; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; color: #fff; background: #2563eb; line-height: 1; font-family: "Segoe UI Symbol", "Segoe UI Emoji", -apple-system, sans-serif; transition: .15s; cursor: pointer; }
    button.icon-btn:hover:not(:disabled) { filter: none; transform: translateY(-1px); }
    button.icon-btn.pause-mode { background: #f59e0b; }
    button.icon-btn.danger { background: #ef4444; }
    button.icon-btn:disabled { opacity: .5; cursor: not-allowed; }
    .controls .icon-btn { width: 42px; height: 42px; font-size: 15px; }
    .controls .icon-btn:hover:not(:disabled) { box-shadow: 0 4px 10px rgba(37,99,235,.3); }
    .controls .icon-btn.pause-mode:hover:not(:disabled) { box-shadow: 0 4px 10px rgba(245,158,11,.3); }
    .controls .icon-btn.danger:hover:not(:disabled) { box-shadow: 0 4px 10px rgba(239,68,68,.3); }
    .controls button:disabled { opacity: .5; cursor: not-allowed; }
    .tab-group { display: inline-flex; border: 1px solid #d5dbe5; border-radius: 8px; overflow: hidden; }
    .tab-group .tab { padding: 7px 14px; border: none; background: #fff; cursor: pointer; font-size: 13px; color: #444; }
    .tab-group .tab:hover:not(.active) { background: #f1f5fb; }
    .tab-group .tab.active { background: #2563eb; color: #fff; }
    .tabs { display: flex; gap: 4px; border-bottom: 1px solid #d5dbe5; margin: 4px 0 14px; }
    .tabs .tab { padding: 8px 18px; border: 1px solid transparent; border-bottom: none; border-radius: 8px 8px 0 0; background: #eef1f6; color: #555; cursor: pointer; font-size: 13px; margin-bottom: -1px; }
    .tabs .tab:hover:not(.active) { background: #e6ebf4; }
    .tabs .tab.active { background: #fff; border-color: #d5dbe5; color: #111; font-weight: 600; }
    .mode-panel .controls { margin-top: 10px; }
    .field-block { display: flex; flex-direction: column; gap: 4px; font-size: 13px; color: #444; }
    .interval-row { display: flex; gap: 6px; align-items: center; }
    .interval-row input { width: 80px; }
    .interval-row input[type="time"] { width: 120px; }
    .sched-row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
    .tag-first { background: #fef3c7; color: #b45309; border: 1px solid #fde68a; }
    .tag-daily { background: #eef2f7; color: #475569; border: 1px solid #e2e8f0; }
    .config-view { margin-top: 12px; border-top: 1px dashed #e5e9f2; padding-top: 10px; }
    .cfg-details { margin-top: 12px; }
    .cfg-details > summary { cursor: pointer; font-size: 13px; color: #2563eb;
      list-style: none; display: inline-flex; align-items: center; gap: 6px; user-select: none; }
    .cfg-details > summary::-webkit-details-marker { display: none; }
    .cfg-details > summary::before { content: "▸"; font-size: 12px; transition: transform .15s; }
    .cfg-details[open] > summary::before { transform: rotate(90deg); }
    .cfg-details > summary:hover { color: #1d4ed8; text-decoration: underline; }
    .cfg-row { display: flex; gap: 12px; font-size: 12px; padding: 2px 0; }
    .cfg-key { color: #6b7280; min-width: 260px; }
    .cfg-val { color: #111827; font-family: Consolas, "Courier New", monospace; word-break: break-all; }
    #ctl_status { margin-top: 10px; font-size: 13px; }
    .hint { font-size: 12px; color: #9aa3af; margin-top: 8px; line-height: 1.6; }
    /* =========================================================
       v2 蓝白主题：左侧导航 + 顶栏 + 面板化布局
       ========================================================= */
    :root {
      --b900: #0a2a5e;
      --b800: #103a7d;
      --b700: #164a9e;
      --b600: #1d5fc4;
      --b500: #2f7ae5;
      --b100: #e6f0ff;
      --b50: #f4f8ff;
      --ink: #152238;
      --ink2: #42536b;
      --muted2: #6b7c93;
      --line: #e1e9f4;
      --line2: #cfdcf0;
      --bg2: #f1f5fb;
      --surface: #ffffff;
      --green: #12946a;
      --amber: #b7791f;
      --red: #d64545;
      --shadow-sm: 0 1px 2px rgba(16, 42, 80, .05), 0 6px 18px rgba(16, 42, 80, .05);
      --shadow-md: 0 10px 30px rgba(16, 42, 80, .10);
    }
    html, body { height: 100%; }
    body {
      margin: 0; padding: 0; max-width: none; background: var(--bg2);
      color: var(--ink); font-size: 14px; line-height: 1.55;
      font-family: -apple-system, "Segoe UI", "Microsoft YaHei", "PingFang SC", sans-serif;
      -webkit-font-smoothing: antialiased;
    }
    h1, h2, h3 { margin: 0; }
    code { font-family: Consolas, "Courier New", monospace; }
    .app { display: flex; min-height: 100vh; }

    /* ---------- 侧边栏 ---------- */
    .sidebar {
      width: 228px; flex: 0 0 228px; position: sticky; top: 0; height: 100vh;
      display: flex; flex-direction: column; color: #eaf2ff;
      background: linear-gradient(180deg, #0a2a5e 0%, #113a7d 55%, #164a9e 100%);
      box-shadow: 2px 0 16px rgba(10, 42, 94, .18); z-index: 30;
    }
    .brand { display: flex; gap: 11px; align-items: center; padding: 22px 18px 20px; }
    .brand-mark {
      width: 38px; height: 38px; border-radius: 11px; flex: 0 0 38px;
      display: flex; align-items: center; justify-content: center;
      font-weight: 800; font-size: 19px; color: var(--b800);
      background: linear-gradient(145deg, #ffffff, #d7e7ff);
      box-shadow: 0 4px 12px rgba(0, 0, 0, .22);
    }
    .brand-text { display: flex; flex-direction: column; line-height: 1.25; min-width: 0; }
    .brand-text b { font-size: 15.5px; letter-spacing: .3px; white-space: nowrap; }
    .brand-text span { font-size: 11px; color: #a9c6f2; margin-top: 3px; white-space: nowrap; }
    .nav { display: flex; flex-direction: column; gap: 4px; padding: 8px 12px; }
    .nav-item {
      display: flex; align-items: center; gap: 10px; width: 100%;
      padding: 10px 12px; border: none; border-radius: 9px; cursor: pointer;
      background: transparent; color: #c9dcf8; font-size: 13.5px; text-align: left;
      transition: background .15s, color .15s;
    }
    .nav-item:hover { background: rgba(255, 255, 255, .09); color: #fff; }
    .nav-item.active { background: rgba(255, 255, 255, .16); color: #fff; font-weight: 600; box-shadow: inset 3px 0 0 #7fb2ff; }
    .ni-ico { width: 18px; text-align: center; font-size: 14px; opacity: .9; }
    .side-foot { margin-top: auto; padding: 16px 18px 20px; border-top: 1px solid rgba(255, 255, 255, .12); font-size: 11.5px; color: #a9c6f2; }
    .side-foot code { display: block; margin-top: 6px; padding: 7px 8px; border-radius: 7px; background: rgba(0, 0, 0, .18); color: #dbe9ff; font-size: 10.5px; word-break: break-all; line-height: 1.5; }
    .sf-row { display: flex; align-items: center; gap: 7px; }
    .dot { width: 8px; height: 8px; border-radius: 50%; background: #8fa6c4; display: inline-block; }
    .dot.running { background: #43d39e; box-shadow: 0 0 0 3px rgba(67, 211, 158, .18); }
    .dot.paused { background: #f0b429; }
    .dot.idle { background: #8fa6c4; }

    /* ---------- 主区域 ---------- */
    .main { flex: 1; min-width: 0; padding: 0 26px 48px; }
    .topbar {
      position: sticky; top: 0; z-index: 20;
      display: flex; align-items: center; justify-content: space-between; gap: 18px;
      padding: 18px 0 15px; margin-bottom: 4px;
      background: linear-gradient(180deg, rgba(241, 245, 251, .98) 70%, rgba(241, 245, 251, 0));
      backdrop-filter: blur(6px);
    }
    .tb-title h1 { font-size: 21px; letter-spacing: .2px; color: var(--b900); }
    .tb-title h1::before { content: ""; display: inline-block; width: 4px; height: 18px; border-radius: 3px; background: linear-gradient(180deg, var(--b500), var(--b700)); margin-right: 9px; vertical-align: -2px; }
    .tb-title .sub { margin: 3px 0 0 13px; font-size: 12.5px; color: var(--muted2); }
    .tb-actions { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; }
    .status-chip {
      display: inline-flex; align-items: center; gap: 7px; padding: 6px 12px;
      border-radius: 999px; font-size: 12.5px; font-weight: 600;
      background: #eef2f8; color: #5a6c85; border: 1px solid var(--line);
      white-space: nowrap;
    }
    .status-chip::before { content: ""; width: 7px; height: 7px; border-radius: 50%; background: #8fa6c4; }
    .status-chip.running { background: #e7f7f1; color: #0c7a57; border-color: #c4ecdd; }
    .status-chip.running::before { background: #12b886; box-shadow: 0 0 0 3px rgba(18, 184, 134, .16); }
    .status-chip.idle { background: #e8f1ff; color: #1d5fc4; border-color: #cfe1fb; }
    .status-chip.idle::before { background: #2f7ae5; box-shadow: 0 0 0 3px rgba(47, 122, 229, .14); }
    .status-chip.paused { background: #fdf6e3; color: #8a6413; border-color: #f2e2b6; }
    .status-chip.paused::before { background: #e0a312; }

    /* ---------- 按钮 ---------- */
    .btn {
      display: inline-flex; align-items: center; justify-content: center; gap: 6px;
      padding: 8px 15px; border-radius: 9px; border: 1px solid var(--line2);
      background: #fff; color: var(--ink2); font-size: 13px; font-weight: 500;
      cursor: pointer; transition: .15s; white-space: nowrap; line-height: 1.2;
    }
    .btn:hover:not(:disabled) { border-color: #a9c6f2; color: var(--b700); }
    .btn:disabled { opacity: .5; cursor: not-allowed; }
    .btn-primary { background: linear-gradient(180deg, var(--b500), var(--b600)); border-color: var(--b600); color: #fff; box-shadow: 0 4px 12px rgba(29, 95, 196, .22); }
    .btn-primary:hover:not(:disabled) { color: #fff; background: linear-gradient(180deg, var(--b600), var(--b700)); }
    .btn-danger { background: #fff; border-color: #f2c2c2; color: #b93c3c; }
    .btn-danger:hover:not(:disabled) { background: #fff5f5; color: #9f2f2f; border-color: #e8a8a8; }
    .btn-ghost { background: var(--b50); border-color: #c9ddf9; color: var(--b700); }
    .btn-sm { padding: 5px 10px; font-size: 12px; border-radius: 7px; }
    #top_btn_toggle.pause-mode { background: linear-gradient(180deg, #f0b429, #dd9a12); border-color: #dd9a12; }
    #top_btn_upload { background: #fff; color: var(--b700); border: 1px solid var(--line2); }

    /* ---------- 面板 ---------- */
    .panel { display: none; }
    .panel.active { display: block; animation: panelIn .18s ease; }
    @keyframes panelIn { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }

    /* ---------- 卡片 ---------- */
    .card {
      background: var(--surface); border: 1px solid var(--line); border-radius: 14px;
      padding: 18px 20px; margin-bottom: 16px; box-shadow: var(--shadow-sm);
    }
    .card h2 { font-size: 14.5px; font-weight: 650; color: var(--ink); margin: 0 0 14px; letter-spacing: .2px; }
    .card-head h2 { margin: 0; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 16px; margin-bottom: 16px; align-items: stretch; }
    .grid .card { margin-bottom: 0; }
    .stat { font-size: 25px; font-weight: 700; color: var(--b900); margin-top: 4px; letter-spacing: .3px; }
    .muted { color: var(--muted2); font-size: 12.5px; }
    .hint { font-size: 12px; color: #8a9ab0; margin-top: 10px; line-height: 1.65; }
    .side-title { font-size: 14px; font-weight: 650; color: var(--ink); margin-bottom: 10px; }

    /* ---------- 进度卡片 ---------- */
    .progress-card { position: relative; text-align: left; border-top: 3px solid var(--line2); overflow: hidden; }
    .progress-card .stat-row { justify-content: flex-start; }
    .progress-card.progress-ccdi { border-top-color: var(--b500); }
    .progress-card.progress-bit { border-top-color: #6f7ff0; }
    .progress-card.progress-dzb { border-top-color: #17a2a2; }
    .pc-title { font-size: 14.5px; font-weight: 650; color: var(--ink); margin: 0 0 8px; display: inline-block; }
    .progress-card > .tag { float: right; margin-top: 2px; margin-right: 34px; }
    .pc-num { font-size: 24px; font-weight: 700; color: var(--b900); margin: 8px 0 2px; letter-spacing: .3px; }
    .pc-msg { font-size: 12.5px; color: var(--muted2); margin-top: 7px; word-break: break-word; }
    .progress-card.is-error { border-color: #f3c0c0; box-shadow: 0 0 0 3px rgba(214, 69, 69, .07), var(--shadow-sm); background: #fffafa; }
    .error-actions { margin-top: 10px; display: flex; gap: 8px; }
    .pc-stop { position: absolute; top: 12px; right: 12px; width: 30px; height: 30px; font-size: 11px; }

    /* ---------- 表单 ---------- */
    .controls { display: flex; flex-wrap: wrap; gap: 14px; align-items: flex-end; }
    .controls label { font-size: 12.5px; color: var(--ink2); display: flex; flex-direction: column; gap: 5px; }
    .controls select, .controls input, .version-controls input[type="search"], .version-controls select {
      padding: 8px 10px; border: 1px solid var(--line2); border-radius: 8px;
      font-size: 13px; background: #fff; color: var(--ink); outline: none;
      transition: border-color .15s, box-shadow .15s;
    }
    .controls select:focus, .controls input:focus, .version-controls input[type="search"]:focus {
      border-color: #9dc0f0; box-shadow: 0 0 0 3px rgba(47, 122, 229, .13);
    }
    .controls button { padding: 8px 14px; border: 1px solid var(--line2); border-radius: 8px; cursor: pointer; font-size: 13px; background: #fff; color: var(--ink2); transition: .15s; }
    .controls button:hover:not(:disabled) { border-color: #a9c6f2; color: var(--b700); }
    .controls button:disabled { opacity: .5; cursor: not-allowed; }
    .field-block { display: flex; flex-direction: column; gap: 5px; font-size: 12.5px; color: var(--ink2); }
    .check-group { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 2px; }
    #test_scope_tabs, #upload_scope_tabs { align-self: flex-start; width: max-content; max-width: 100%; }
    .scope-row {
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 16px; flex: 1 1 100%; align-items: start;
    }
    @media (max-width: 1100px) { .scope-row { grid-template-columns: 1fr; } }
    .backup-controls { align-items: flex-end; }
    .backup-path { flex: 1 1 520px; min-width: 260px; }
    .backup-path input { width: 100%; }
    .backup-msg {
      margin: 10px 0 8px; padding: 9px 12px; border-radius: 8px;
      background: #f7faff; border: 1px solid #e6eefb; color: var(--ink2);
      font-size: 12.5px; white-space: pre-wrap; overflow-wrap: anywhere;
    }
    .backup-table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
    .backup-table th {
      text-align: left; color: #6b7c93; font-weight: 600; font-size: 11.5px;
      padding: 8px 10px; background: #f7faff; border-bottom: 1px solid var(--line);
      position: sticky; top: 0; z-index: 1;
    }
    .backup-table td { padding: 8px 10px; border-top: 1px solid #eef3fa; vertical-align: top; }
    .backup-table tr.running td { background: #f2f7ff; }
    .backup-table tr.error td { background: #fff7f7; }
    .backup-table .b-path { font-weight: 600; color: var(--ink); }
    .backup-table .b-sub { color: var(--muted2); font-size: 11.5px; }
    .backup-dirs-wrap { max-height: 520px; overflow: auto; border: 1px solid var(--line); border-radius: 10px; margin-top: 12px; }
    .check {
      display: inline-flex; align-items: center; gap: 6px; padding: 6px 11px;
      border: 1px solid var(--line2); border-radius: 8px; background: #fff;
      font-size: 12.5px; color: var(--ink2); cursor: pointer; user-select: none;
      flex-direction: row; transition: .15s;
    }
    .check:hover { border-color: #a9c6f2; color: var(--b700); }
    .check input { accent-color: var(--b600); width: 14px; height: 14px; margin: 0; }
    .check:has(input:checked) { background: #eef5ff; border-color: #b7d2f7; color: var(--b700); }
    .check:has(input:disabled) { opacity: .55; cursor: default; }

    /* ---------- 分段/标签页 ---------- */
    .tab-group { display: inline-flex; border: 1px solid var(--line2); border-radius: 9px; overflow: hidden; background: #fff; }
    .tab-group .tab { padding: 7px 13px; border: none; background: transparent; cursor: pointer; font-size: 12.5px; color: var(--ink2); }
    .tab-group .tab:hover:not(.active) { background: var(--b50); }
    .tab-group .tab.active { background: var(--b600); color: #fff; font-weight: 600; }
    .tabs { display: flex; gap: 6px; border-bottom: 1px solid var(--line); margin: 4px 0 16px; }
    .tabs .tab { padding: 8px 16px; border: none; border-bottom: 2px solid transparent; background: transparent; color: var(--muted2); cursor: pointer; font-size: 13px; margin-bottom: -1px; }
    .tabs .tab:hover:not(.active) { color: var(--b700); }
    .tabs .tab.active { border-bottom-color: var(--b600); color: var(--b700); font-weight: 650; }

    /* ---------- 标签/徽章 ---------- */
    .tag { display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 11.5px; line-height: 1.6; border: 1px solid transparent; }
    .tag-src-ccdi { background: #e5efff; color: #1b4fa8; }
    .tag-src-bit { background: #ecebff; color: #4f46a5; }
    .tag-src-dzb { background: #e2f7f5; color: #0f7c78; }
    .tag-no { background: #f1f4f9; color: #6b7c93; }
    .tag-yes { background: #e3f7ee; color: #0c7a57; }
    .tag-first { background: #fdf3dd; color: #916312; border-color: #f2e0b4; }
    .tag-daily { background: #eef2f8; color: #52657f; border-color: var(--line); }
    .tag-cat { background: #e8f1ff; color: #1b4fa8; }
    .tag-time { background: #f4f7fc; color: #465a75; border-color: var(--line); font-family: Consolas, monospace; font-size: 11px; }
    .tag-time.next { background: #e8f1ff; color: var(--b700); border-color: #cfe1fb; }
    .tag-noupdate { background: #e3f7f3; color: #0f7c78; }
    .tag-failed { background: #fdecec; color: #b93c3c; }
    .pill { display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 11.5px; }
    .pill.done { background: #e3f7ee; color: #0c7a57; }
    .pill.running { background: #e7f1ff; color: var(--b700); }
    .pill.pending { background: #fdf3dd; color: #916312; }
    .pill.failed { background: #fdecec; color: #b93c3c; }
    .tag.running, .running { background: #e7f1ff; color: var(--b700); }
    .tag.idle, .idle { background: #eef2f8; color: #5a6c85; }
    .tag.error, .error { background: #fdecec; color: #b93c3c; }
    .badge-latest { background: #e3f7ee; color: #0c7a57; }

    /* ---------- 进度条 ---------- */
    .bar { height: 7px; background: #eaf0f8; border-radius: 999px; overflow: hidden; margin-top: 9px; }
    .bar > span { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, #6fa8f5, var(--b600)); transition: width .3s ease; }
    .bar.indeterminate > span { width: 38%; background: linear-gradient(90deg, #cfe1fb, #6fa8f5); animation: indet 1.3s linear infinite; }

    /* ---------- 通知中心 ---------- */
    .alerts { margin: 4px 0 16px; }
    .alert-summary { display: flex; align-items: baseline; gap: 10px; margin-bottom: 8px; }
    .alert-summary .as-title { font-size: 13px; font-weight: 650; color: var(--ink); }
    .alert-summary .as-count { font-size: 12px; color: var(--muted2); }
    .alert-summary .as-error { color: var(--red); }
    .alert-summary .as-warn { color: var(--amber); }
    .alert { display: flex; align-items: flex-start; gap: 10px; padding: 11px 14px; border-radius: 10px; margin-bottom: 8px; font-size: 13px; border: 1px solid; }
    .alert-error { background: #fff6f6; color: #8f2f2f; border-color: #f3cccc; }
    .alert-warning { background: #fffbef; color: #7d5a12; border-color: #f0dfb2; }
    .alert-info { background: #f2f7ff; color: #1b4fa8; border-color: #cfe1fb; }
    .alert-ico { flex: 0 0 22px; width: 22px; height: 22px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; font-size: 12px; font-weight: 700; color: #fff; margin-top: 1px; }
    .alert-error .alert-ico { background: #d35b5b; }
    .alert-warning .alert-ico { background: #d8a12c; }
    .alert-info .alert-ico { background: var(--b500); }
    .alert-body { flex: 1; min-width: 0; }
    .alert-head { display: flex; align-items: baseline; gap: 8px; }
    .alert-head b { font-size: 12.5px; }
    .alert-time { font-size: 11px; color: #9aa9bd; }
    .alert-msg { margin-top: 2px; line-height: 1.6; word-break: break-word; }
    .alert-close { border: none; background: transparent; cursor: pointer; color: inherit; opacity: .55; font-size: 16px; line-height: 1; padding: 0 2px; }
    .alert-close:hover { opacity: 1; }

    /* 连接失败横幅 */
    .banner { display: flex; align-items: center; gap: 12px; padding: 11px 16px; border-radius: 11px; margin: 4px 0 14px; border: 1px solid; font-size: 13px; }
    .banner-error { background: #fff5f5; border-color: #f3c7c7; color: #8f2f2f; }
    .banner .bi { width: 22px; height: 22px; border-radius: 50%; background: #d35b5b; color: #fff; display: inline-flex; align-items: center; justify-content: center; font-weight: 700; flex: 0 0 22px; }
    .banner .btext { flex: 1; display: flex; flex-direction: column; gap: 2px; min-width: 0; }
    .banner .btext span { font-size: 12px; opacity: .9; word-break: break-word; }
    .inline-error { display: flex; align-items: flex-start; gap: 9px; margin-top: 12px; padding: 10px 13px; border-radius: 9px; background: #fff6f6; border: 1px solid #f3cccc; color: #8f2f2f; font-size: 12.5px; line-height: 1.6; }
    .inline-error::before { content: "!"; flex: 0 0 18px; width: 18px; height: 18px; border-radius: 50%; background: #d35b5b; color: #fff; display: inline-flex; align-items: center; justify-content: center; font-size: 11px; font-weight: 700; margin-top: 1px; }
    .inline-note { display: flex; align-items: flex-start; gap: 9px; margin-top: 12px; padding: 10px 13px; border-radius: 9px; background: #f0fbf6; border: 1px solid #c9ecdd; color: #0c6b4e; font-size: 12.5px; line-height: 1.6; }
    .inline-note::before { content: "✓"; flex: 0 0 18px; width: 18px; height: 18px; border-radius: 50%; background: #12a374; color: #fff; display: inline-flex; align-items: center; justify-content: center; font-size: 10px; font-weight: 700; margin-top: 1px; }

    /* ---------- 浮动提示 ---------- */
    .toast-wrap { position: fixed; right: 22px; bottom: 22px; z-index: 100; display: flex; flex-direction: column; gap: 9px; max-width: min(420px, calc(100vw - 40px)); }
    .toast { display: flex; align-items: flex-start; gap: 9px; padding: 11px 13px; border-radius: 11px; background: #16324f; color: #f2f7ff; box-shadow: var(--shadow-md); font-size: 13px; animation: toastIn .18s ease; }
    .toast-success { background: #0f6b4f; }
    .toast-error { background: #9d3333; }
    .toast-warning { background: #7d5a12; }
    .toast-ico { width: 19px; height: 19px; border-radius: 50%; background: rgba(255, 255, 255, .18); display: inline-flex; align-items: center; justify-content: center; font-size: 11px; font-weight: 700; flex: 0 0 19px; }
    .toast-text { flex: 1; line-height: 1.5; word-break: break-word; }
    .toast-close { border: none; background: transparent; color: inherit; opacity: .65; font-size: 16px; cursor: pointer; line-height: 1; }
    @keyframes toastIn { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: none; } }

    /* ---------- 表格 ---------- */
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 9px 10px; border-bottom: 1px solid #edf2f9; vertical-align: top; }
    th { background: #f7faff; color: #52657f; font-weight: 600; position: sticky; top: 0; z-index: 1; }
    tbody tr:hover { background: #f8fbff; }
    .files-table td { word-break: break-word; }
    .files-table td:first-child, .files-table td:last-child { white-space: nowrap; }
    .files-controls { display: flex; align-items: center; gap: 8px; font-size: 12.5px; flex-wrap: wrap; }
    .files-controls button, .version-pager button { padding: 5px 11px; border: 1px solid var(--line2); border-radius: 7px; background: #fff; cursor: pointer; font-size: 12px; color: var(--ink2); }
    .files-controls button:hover:not(:disabled), .version-pager button:hover:not(:disabled) { border-color: #a9c6f2; color: var(--b700); }
    .files-controls button:disabled { opacity: .5; cursor: not-allowed; }
    .files-controls select { padding: 5px 7px; border: 1px solid var(--line2); border-radius: 6px; font-size: 12px; background: #fff; }
    .pager { display: inline-flex; gap: 4px; align-items: center; }
    .pager button { min-width: 27px; padding: 3px 6px; font-size: 12px; border: 1px solid var(--line2); border-radius: 6px; background: #fff; color: var(--ink2); cursor: pointer; }
    .pager button.active { background: var(--b600); border-color: var(--b600); color: #fff; }
    .pager .gap { color: #9aa9bd; padding: 0 2px; }
    .th-sort { cursor: pointer; user-select: none; white-space: nowrap; }
    .th-sort .arrow { font-size: 10px; color: #b6c3d6; margin-left: 4px; }
    .th-sort.active { color: var(--b700); }
    .th-sort.active .arrow { color: var(--b700); }

    /* ---------- 版本 ---------- */
    .version-controls { display: flex; align-items: center; flex-wrap: wrap; gap: 9px; margin: 10px 0; }
    .version-controls input[type="search"] { flex: 1 1 260px; min-width: 180px; }
    .version-pager { display: flex; justify-content: center; align-items: center; flex-wrap: wrap; gap: 7px; margin-top: 12px; }
    .version-pager button.active { background: var(--b600); border-color: var(--b600); color: #fff; }
    .version-pager input { width: 56px; padding: 5px 7px; border: 1px solid var(--line2); border-radius: 6px; text-align: center; }
    .version-family { border: 1px solid var(--line); border-radius: 10px; margin-top: 8px; background: #fbfcff; }
    .version-family > summary { cursor: pointer; padding: 10px 12px; list-style: none; display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
    .version-family > summary::-webkit-details-marker { display: none; }
    .version-row { display: grid; grid-template-columns: minmax(130px, 160px) minmax(220px, 1.25fr) minmax(180px, 1fr) 112px; gap: 12px; padding: 8px 12px; border-top: 1px solid #eef3fa; align-items: start; font-size: 12px; }
    .version-row > div { min-width: 0; overflow-wrap: anywhere; }
    .version-row.latest { background: #f2fbf7; }
    .version-row.version-head { background: #f7faff; color: #6b7c93; font-weight: 600; font-size: 11px; }

    /* ---------- 知识库 ---------- */
    .agent-overview { display: grid; grid-template-columns: minmax(290px, .8fr) minmax(480px, 1.5fr); gap: 16px; align-items: stretch; }
    .agent-libs { display: flex; flex-direction: column; gap: 14px; min-height: 100%; }
    .agent-libs > .card { flex: 0 0 auto; margin-bottom: 0; }
    .agent-task-card { display: flex; flex-direction: column; height: 100%; }
    .agent-dataset-card { text-align: left; min-width: 0; background: linear-gradient(180deg, #fbfdff 0%, #f2f8ff 100%); border-color: #dbe8f8; }
    .agent-dataset-card .stat-row { justify-content: flex-start; }
    .agent-dataset-card .lib-title { text-align: left; }
    .lib-title { font-size: 13.5px; font-weight: 650; margin-bottom: 5px; color: var(--ink); }
    .lib-id { margin-top: 7px; padding: 6px 8px; text-align: left; white-space: nowrap; font-family: Consolas, monospace; font-size: 10.5px; color: #52657f; background: #f5f8fd; border: 1px solid #e8eff9; border-radius: 6px; overflow: hidden; }

    /* ---------- 内部面板沿用蓝白配色 ---------- */
    .backfill-mini { border: 1px solid var(--line); border-radius: 10px; padding: 12px; background: #fbfdff; box-shadow: none; }
    .bf-error { background: #fff6f6; border-color: #f3cccc; color: #8f2f2f; }
    .year-table th, .cat-table th { background: #f7faff; color: #52657f; }
    .year-table tr.current td, .cat-table tr.current td { background: #eef5ff; }
    .year-table tr.current td:first-child, .cat-table tr.current td:first-child { box-shadow: inset 3px 0 0 var(--b500); }
    .cat-panel > summary::before, .year-panel > summary::before, .cfg-details > summary::before, .version-family > summary::before { color: #94a9c4; }
    .dialog-box { border-radius: 14px; }
    .dialog-box h3 { color: #9d3333; }

    /* ---------- 响应式 ---------- */
    @media (max-width: 1180px) {
      .agent-overview { grid-template-columns: 1fr; }
      .ccdi-bottom { flex-direction: column; }
      .ccdi-side { flex: 0 0 auto; width: 100%; flex-direction: row; }
      .ccdi-side .card { flex: 1 1 0; }
    }
    @media (max-width: 900px) {
      .app { display: block; }
      .sidebar { position: static; width: auto; height: auto; flex-direction: column; }
      .brand { padding: 14px 16px 10px; }
      .nav { flex-direction: row; overflow-x: auto; padding: 4px 10px 10px; gap: 6px; }
      .nav-item { width: auto; white-space: nowrap; padding: 8px 14px; }
      .nav-item.active { box-shadow: none; }
      .side-foot { display: none; }
      .main { padding: 0 14px 40px; }
      .topbar { flex-direction: column; align-items: stretch; gap: 10px; position: static; padding-top: 12px; }
      .tb-actions { justify-content: flex-start; }
      .ccdi-side { flex-direction: column; }
    }

    /* ---------- v3：总览三色来源卡 / 进度节点 / 进度详情 ---------- */
    .overview-stats {
      display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 16px;
    }
    .ov-stat {
      flex: 1 1 180px; background: #fff; border: 1px solid var(--line);
      border-radius: 13px; padding: 13px 18px; box-shadow: var(--shadow-sm);
      display: flex; flex-direction: column; gap: 2px;
    }
    .ov-stat .ov-label { font-size: 12px; color: var(--muted2); letter-spacing: .3px; }
    .ov-stat .ov-value { font-size: 26px; font-weight: 800; color: var(--b900); line-height: 1.2; }
    .ov-stat .ov-sub { font-size: 11.5px; color: #8a9ab0; }
    .source-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .src-card {
      position: relative; background: #fff; border: 1px solid var(--line);
      border-radius: 16px; padding: 18px 18px 15px; box-shadow: var(--shadow-sm);
      overflow: hidden; text-align: left; transition: transform .15s, box-shadow .15s;
    }
    .src-card:hover { transform: translateY(-1px); box-shadow: var(--shadow-md); }
    .src-card::before {
      content: ""; position: absolute; left: 0; top: 0; right: 0; height: 4px;
      background: var(--src-accent, var(--b500));
    }
    .src-card.src-ccdi { --src-accent: #2f7ae5; --src-soft: #e8f1ff; --dot1: #a9c9ff; --dot2: #5b93f2; --dot3: #1d5fc4; }
    .src-card.src-bit { --src-accent: #6f7ff0; --src-soft: #edecff; --dot1: #c8c9ff; --dot2: #8b93f4; --dot3: #5a63d8; }
    .src-card.src-dzb { --src-accent: #17a2a2; --src-soft: #e2f7f5; --dot1: #a9e5e2; --dot2: #4fc3bf; --dot3: #128f8c; }
    .src-dots { position: absolute; top: 16px; right: 16px; display: flex; gap: 5px; }
    .src-dots i { width: 9px; height: 9px; border-radius: 50%; display: inline-block; background: var(--dot2); }
    .src-dots i:nth-child(1) { background: var(--dot1); }
    .src-dots i:nth-child(2) { background: var(--dot2); }
    .src-dots i:nth-child(3) { background: var(--dot3); }
    .src-head { display: flex; align-items: center; gap: 9px; padding-right: 40px; }
    .src-name { font-size: 17px; font-weight: 750; color: var(--ink); letter-spacing: .2px; }
    .src-status { margin-left: auto; font-size: 12px; font-weight: 650; padding: 3px 10px; border-radius: 999px; background: #eef2f8; color: #52657f; white-space: nowrap; }
    .src-status.idle { background: #e8f1ff; color: #1d5fc4; }
    .src-status.running { background: #e7f7f1; color: #0c7a57; }
    .src-status.paused { background: #fdf6e3; color: #8a6413; }
    .src-status.error { background: #fdecec; color: #b93c3c; }
    .src-count { font-size: 31px; font-weight: 800; color: var(--b900); line-height: 1.15; margin: 10px 0 0; letter-spacing: .5px; }
    .src-count small { font-size: 13px; font-weight: 600; color: #8a9ab0; margin-left: 3px; }
    .src-today { font-size: 12.5px; color: var(--muted2); margin-top: 6px; display: flex; align-items: baseline; gap: 6px; }
    .src-today b { font-size: 15px; color: var(--src-accent); }
    .src-tasks { margin-top: 12px; display: flex; flex-direction: column; gap: 5px; }
    .src-task {
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      padding: 5px 9px; border-radius: 8px; background: #f7faff;
      border: 1px solid #eef3fa; font-size: 12px;
    }
    .src-task .st-label { color: #6b7c93; display: inline-flex; align-items: center; gap: 6px; }
    .src-task .st-label::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--src-accent); opacity: .75; }
    .src-task .st-value { font-weight: 600; color: var(--ink2); text-align: right; }
    .src-task .st-value.is-running { color: #0c7a57; }
    .src-task .st-value.is-ready { color: #1b4fa8; }
    .src-task .st-value.is-pending { color: #916312; }
    .src-task .st-value.is-error { color: #b93c3c; }
    .src-bar { height: 5px; background: #eaf0f8; border-radius: 999px; overflow: hidden; margin-top: 12px; }
    .src-bar > span { display: block; height: 100%; border-radius: 999px; background: var(--src-accent); opacity: .85; transition: width .3s ease; }

    /* 进度节点 */
    .stage-card { padding: 16px 18px 14px; }
    .stage-nodes { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
    .stage-node {
      display: flex; align-items: center; gap: 11px; padding: 11px 13px;
      border: 1px solid var(--line); border-radius: 11px; background: #fbfcff;
      cursor: pointer; transition: .15s; text-align: left;
    }
    .stage-node:hover { border-color: #a9c6f2; background: #f6faff; }
    .stage-node.active { border-color: #9dc0f0; background: #eef5ff; box-shadow: 0 0 0 3px rgba(47, 122, 229, .10); }
    .stage-dot { width: 30px; height: 30px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; font-size: 13px; font-weight: 700; color: #fff; background: #9aa9bd; flex: 0 0 30px; }
    .stage-node.running .stage-dot { background: #2f7ae5; box-shadow: 0 0 0 4px rgba(47, 122, 229, .16); }
    .stage-node.done .stage-dot { background: #12a374; }
    .stage-node.error .stage-dot { background: #d35b5b; }
    .stage-node.pending .stage-dot { background: #b6c3d6; }
    .stage-text { min-width: 0; }
    .stage-name { display: block; font-size: 13.5px; font-weight: 650; color: var(--ink); }
    .stage-meta { display: block; font-size: 11.5px; color: var(--muted2); margin-top: 1px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .stage-bar { height: 4px; background: #eaf0f8; border-radius: 999px; overflow: hidden; margin-top: 12px; }
    .stage-bar > span { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, #6fa8f5, #1d5fc4); transition: width .3s ease; }
    .stage-detail { display: block; }
    .stage-detail[hidden] { display: none; }
    .source-detail-card {
      background: #fff; border: 1px solid var(--line); border-radius: 16px;
      padding: 16px 18px; margin-bottom: 16px; box-shadow: var(--shadow-sm);
    }
    .source-detail-card .progress-card {
      border: 0; border-left: 3px solid #dce6f5; border-radius: 0;
      background: #fff !important; box-shadow: none; padding: 0 0 0 14px; margin-bottom: 12px;
    }
    .source-detail-card .progress-card.progress-ccdi { border-left-color: #2f7ae5; }
    .source-detail-card .progress-card.progress-bit { border-left-color: #6f7ff0; }
    .source-detail-card .progress-card.progress-dzb { border-left-color: #17a2a2; }
    .source-detail-card #bit_pages_card,
    .source-detail-card #dzb_categories_card,
    .source-detail-card #bit_pages_card,
    .source-detail-card #dzb_categories_card,
    .source-detail-card .ccdi-bottom .card {
      border: 0; box-shadow: none; padding: 0; margin: 0 0 8px; background: transparent;
    }
    .source-detail-card .ccdi-bottom .side-card {
      border: 1px solid #eef3fa; border-radius: 10px; padding: 12px;
      background: #fbfdff; margin-bottom: 10px;
    }
    .source-detail-card > .card { border: none; box-shadow: none; padding: 0; margin: 0; }
    .source-detail-card .ccdi-bottom { margin-bottom: 0; }
    .source-detail-card .side-card { border: 1px solid #eef3fa; box-shadow: none; }
    .sd-head { display: flex; align-items: center; gap: 9px; margin-bottom: 10px; }
    .sd-name { font-size: 16px; font-weight: 750; color: var(--ink); }
    .sd-meta { font-size: 12px; color: var(--muted2); margin-left: auto; }
    .progress-source-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 14px; }
    .progress-source-grid .source-detail-card { margin-bottom: 0; }
    .upload-source-card { text-align: left; }
    .upload-source-card.us-ccdi { border-top: 3px solid #2f7ae5; }
    .upload-source-card.us-bit { border-top: 3px solid #6f7ff0; }
    .upload-source-card.us-dzb { border-top: 3px solid #17a2a2; }
    .upload-source-card .us-num { font-size: 24px; font-weight: 800; color: var(--b900); margin: 6px 0 2px; }
    .upload-source-card .us-sub { font-size: 12px; color: var(--muted2); }
    @media (max-width: 1100px) {
      .progress-source-grid { grid-template-columns: 1fr; }
    }

    /* 分页/分类进度表 */
    .page-table { margin-top: 4px; }
    .page-table .page-no { white-space: nowrap; font-weight: 600; color: var(--ink2); }
    .page-table .page-status { white-space: nowrap; }
    .page-table tr.current td { background: #eef5ff; }
    .page-table tr.current td:first-child { box-shadow: inset 3px 0 0 var(--b500); }
    .cat-table .cat-main { color: var(--ink); font-weight: 600; }
    .cat-table .cat-sub { color: var(--ink2); }
    .cat-table .cat-sub-empty { color: #b6c3d6; }

    @media (max-width: 1080px) {
      .source-grid { grid-template-columns: 1fr; }
      .stage-nodes { grid-template-columns: 1fr; }
    }
    .backfill-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .backfill-grid.index-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); margin: 4px 0 0; }
    @media (max-width: 1200px) {
      .backfill-grid, .backfill-grid.index-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    @media (max-width: 760px) {
      .backfill-grid, .backfill-grid.index-grid { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
<div class="app">
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-mark">纪</div>
      <div class="brand-text"><b>纪律法规爬虫</b><span>监控与知识库管理</span></div>
    </div>
    <nav class="nav">
      <button class="nav-item active" data-panel="overview" onclick="showPanel('overview')"><span class="ni-ico">▦</span>总览</button>
      <button class="nav-item" data-panel="kb" onclick="showPanel('kb')"><span class="ni-ico">▤</span>知识库</button>
      <button class="nav-item" data-panel="crawl" onclick="showPanel('crawl')"><span class="ni-ico">⇣</span>进度详情</button>
      <button class="nav-item" data-panel="docs" onclick="showPanel('docs')"><span class="ni-ico">☰</span>文件与版本</button>
      <button class="nav-item" data-panel="backup" onclick="showPanel('backup')"><span class="ni-ico">⇪</span>备份文件</button>
    </nav>
    <div class="side-foot">
      <div class="sf-row"><span>输出目录</span></div>
      <code id="output_dir_display">{{ output_dir }}</code>
      <div class="sf-row" style="margin-top:12px"><span class="dot idle" id="side_dot"></span><span id="side_state">空闲</span></div>
    </div>
  </aside>

  <main class="main">
    <header class="topbar">
      <div class="tb-title">
        <h1 id="page_title">总览</h1>
        <p class="sub" id="page_sub">运行状态、今日新增与各来源进度</p>
      </div>
      <div class="tb-actions">
        <span class="status-chip idle" id="top_state">空闲</span>
        <button id="top_btn_toggle" class="btn btn-primary" onclick="toggleRun()" title="开始">▶ <span>开始</span></button>
        <button id="top_btn_stop" class="btn btn-danger" onclick="stopTop()" title="终止所有任务" disabled>■ <span>终止</span></button>
        <button id="top_btn_upload" class="btn" onclick="startUpload()">立即上传</button>
      </div>
    </header>

    <div id="conn_banner" class="banner banner-error" style="display:none">
      <span class="bi">!</span>
      <div class="btext"><b>无法连接后端服务</b><span id="conn_text">正在重试…</span></div>
      <button class="btn btn-sm" onclick="refresh()">立即重试</button>
    </div>

    <div id="alerts" class="alerts"></div>

    <section class="panel active" data-panel="overview">
      <div class="overview-stats" id="overview_stats"></div>
      <div class="grid source-grid" id="summary"></div>

      <div class="card">
        <div class="card-head">
          <h2>运行控制</h2>
          <span class="muted">任务模式、保存位置与并发方式</span>
        </div>
        <div class="controls">
          <div class="field-block">
            <span>任务模式</span>
            <div class="tab-group" id="task_mode_tabs">
              <button type="button" class="tab" data-task="crawl_only" onclick="setTaskMode('crawl_only')">仅爬取</button>
              <button type="button" class="tab" data-task="upload_only" onclick="setTaskMode('upload_only')">仅上传</button>
              <button type="button" class="tab" data-task="crawl_upload" onclick="setTaskMode('crawl_upload')">爬取并自动上传</button>
            </div>
          </div>
          <label>保存位置
            <input id="top_output_dir" type="text" style="width:300px" />
          </label>
          <button id="top_btn_output_dir" onclick="setOutputDir('top')">应用保存位置</button>
          <div class="field-block">
            <span>爬取方式</span>
            <div class="tab-group" id="parallel_tabs">
              <button type="button" class="tab" data-parallel="sequential" onclick="setParallel(false)">顺序</button>
              <button type="button" class="tab" data-parallel="parallel" onclick="setParallel(true)">并行</button>
            </div>
          </div>
        </div>
        <div id="top_upload_progress" style="display:none;margin-top:10px">
          <div class="muted" id="top_upload_text">—</div>
          <div class="bar" id="top_upload_bar_wrap"><span id="top_upload_bar" style="width:0%"></span></div>
        </div>
        <div class="hint">「开始」按上方任务模式执行：仅爬取＝爬完不上传；仅上传＝不爬取，直接上传本地未上传文件（没有版本索引时先建立）；爬取并自动上传＝爬完按上传策略自动上传。任务运行中可暂停/继续，终止会停止所有任务。</div>
      </div>

<div class="card">
        <div class="card-head">
          <h2>任务控制</h2>
          <span class="muted">运行 / 测试模式与调度时间</span>
        </div>
    <div class="tabs" id="mode_tabs">
      <button type="button" class="tab" data-mode="run" onclick="setMode('run')">运行模式</button>
      <button type="button" class="tab" data-mode="test" onclick="setMode('test')">测试模式</button>
    </div>

    <div class="mode-panel" id="panel_run">
      <div class="muted">运行模式：全量爬取全部来源（中纪检 + 校纪检 + 党办规范）。</div>
      <div class="controls">
        <label>每日爬取时间（留空=不启用）
          <input id="run_crawl_time" type="time" onchange="saveScheduleTimes('run')" />
        </label>
        <label>每日上传时间（留空=不启用）
          <input id="run_upload_time" type="time" onchange="saveScheduleTimes('run')" />
        </label>
        <label>上传间隔（天，0=随爬取立即上传）
          <input id="run_upload_days" type="number" min="0" max="365" step="1" value="3"
                 onchange="saveUploadDays(this)" />
        </label>
      </div>
      <div class="stat-row" id="run_schedule_info"></div>
      <details class="cfg-details">
        <summary>配置（只读，点击展开 / 收起）</summary>
        <div class="config-view" id="run_config_view"></div>
      </details>
    </div>

    <div class="mode-panel" id="panel_test" style="display:none">
      <div class="muted">测试模式：可选择全量爬取或只爬取勾选的来源，并限制每个来源的爬取条数。</div>
      <div class="controls">
        <div class="scope-row">
          <div class="field-block">
            <span>爬取范围</span>
            <div class="tab-group" id="test_scope_tabs">
              <button type="button" class="tab" data-scope="all" onclick="setTestScope('all')">全量爬取（三个来源）</button>
              <button type="button" class="tab" data-scope="selected" onclick="setTestScope('selected')">只爬选定网页</button>
            </div>
            <div class="check-group" id="test_source_checks">
              <label class="check"><input type="checkbox" value="ccdi" onchange="onTestSourceChange()" /> <span>中纪检</span></label>
              <label class="check"><input type="checkbox" value="bit" onchange="onTestSourceChange()" /> <span>校纪检</span></label>
              <label class="check"><input type="checkbox" value="dzb" onchange="onTestSourceChange()" /> <span>党办规范</span></label>
            </div>
            <div class="hint" id="test_source_hint">勾选几个来源就只爬取这几个；全量爬取时三个来源都会执行。</div>
          </div>
          <div class="field-block">
            <span>上传范围</span>
            <div class="tab-group" id="upload_scope_tabs">
              <button type="button" class="tab" data-uscope="all" onclick="setUploadScope('all')">全量上传（三个来源）</button>
              <button type="button" class="tab" data-uscope="selected" onclick="setUploadScope('selected')">只上传选定来源</button>
            </div>
            <div class="check-group" id="upload_source_checks">
              <label class="check"><input type="checkbox" value="ccdi" onchange="onUploadSourceChange()" /> <span>中纪检</span></label>
              <label class="check"><input type="checkbox" value="bit" onchange="onUploadSourceChange()" /> <span>校纪检</span></label>
              <label class="check"><input type="checkbox" value="dzb" onchange="onUploadSourceChange()" /> <span>党办规范</span></label>
            </div>
            <div class="hint" id="upload_source_hint">勾选几个来源就只上传这几个；全量上传时三个来源都会执行。</div>
          </div>
        </div>
        <label>测试爬取条数（每个来源）
          <input id="test_count" type="number" min="1" value="5" onchange="saveSettings()" />
        </label>
        <label>校纪检 PDF 缩放（0.1 ~ 2.0）
          <input id="test_pdf_scale_bit" type="number" min="0.1" max="2" step="0.05" value="0.9" onchange="savePdfScale()" />
        </label>
        <div class="field-block">
          <span>测试条数范围</span>
          <div class="tab-group" id="fulltest_tabs">
            <button type="button" class="tab" data-fulltest="off" onclick="setFullTest(false)">按条数</button>
            <button type="button" class="tab" data-fulltest="on" onclick="setFullTest(true)">不限条数</button>
          </div>
        </div>
        <div class="field-block">
          <span>定时方式（爬取与上传）</span>
          <div class="sched-row">
            <div class="tab-group" id="testsched_tabs">
              <button type="button" class="tab" data-testsched="interval" onclick="setTestSched('interval')">按间隔</button>
              <button type="button" class="tab" data-testsched="daily" onclick="setTestSched('daily')">按每日时间点</button>
            </div>
            <div id="test_interval_block" class="interval-row">
              <span class="muted">爬取</span>
              <input id="test_crawl_interval" type="number" min="0" step="1" value="0" title="0=关闭" onchange="saveTestIntervals()" />
              <select id="test_crawl_unit" onchange="saveTestIntervals()">
                <option value="1">分钟</option>
                <option value="60">小时</option>
              </select>
              <span class="muted">上传</span>
              <input id="test_upload_interval" type="number" min="0" step="1" value="0" title="0=关闭" onchange="saveTestIntervals()" />
              <select id="test_upload_unit" onchange="saveTestIntervals()">
                <option value="1">分钟</option>
                <option value="60">小时</option>
              </select>
            </div>
            <div id="test_daily_block" class="interval-row" style="display:none">
              <span class="muted">爬取</span>
              <input id="test_crawl_time" type="time" title="留空=不启用" onchange="saveScheduleTimes('test')" />
              <span class="muted">上传</span>
              <input id="test_upload_time" type="time" title="留空=不启用" onchange="saveScheduleTimes('test')" />
              <span class="muted">每</span>
              <input id="test_upload_days" type="number" min="0" max="365" step="1" value="3"
                     title="0=随爬取立即上传" onchange="saveUploadDays(this)" />
              <span class="muted">天上传</span>
            </div>
          </div>
        </div>
      </div>
      <div class="stat-row" id="test_schedule_info"></div>
      <div class="hint" id="test_sched_hint"></div>
      <div class="hint">间隔到点后按上面的「来源 + 测试爬取条数」执行：来源为「全部」时，中纪检、校纪检、党办规范各爬该条数。间隔上传会把当前所有未上传的文件推送到知识库；爬取与上传不会同时进行，若到点时任务正忙则顺延到下一个间隔。</div>
    </div>

    <div class="hint">选择模式后，用页面右上角的「开始 / 暂停 / 终止」运行；实际执行哪种任务由上方「运行控制 → 任务模式」决定。「上传间隔（天）」只影响定时上传检查点：填 0 → 每次爬取结束后立即上传全部未上传文件；填 N → 每 N 天到上传时间点统一上传一次。</div>
    <div class="muted" id="ctl_status">—</div>
      </div>
    </section>

    <section class="panel" data-panel="crawl">
      <div class="card stage-card">
        <div class="stage-nodes" id="stage_nodes"></div>
        <div class="stage-bar"><span id="stage_bar"></span></div>
      </div>

      <div class="stage-detail" data-stage="crawl">
        <div class="source-detail-card" id="crawl_block_ccdi">
          <div id="crawl_card_ccdi"></div>
          <div class="ccdi-bottom">
            <div id="category_panel" class="ccdi-cat-col"></div>
            <div class="ccdi-side">
              <div class="card side-card" id="range_card"></div>
              <div class="card side-card" id="failed_card"></div>
            </div>
          </div>
        </div>
        <div class="source-detail-card" id="crawl_block_bit">
          <div id="crawl_card_bit"></div>
          <div class="card" id="bit_pages_card"></div>
        </div>
        <div class="source-detail-card" id="crawl_block_dzb">
          <div id="crawl_card_dzb"></div>
          <div class="card" id="dzb_categories_card"></div>
        </div>
      </div>

      <div class="stage-detail" data-stage="index" style="display:none">
        <div id="index_detail"></div>
      </div>

      <div class="stage-detail" data-stage="upload" style="display:none">
        <div id="upload_detail"></div>
      </div>
    </section>

    <section class="panel" data-panel="kb">
      <div class="card">
        <div class="card-head">
          <h2>学科智能体信息</h2>
          <span class="muted">RAGFlow 连接与知识库状态</span>
        </div>
    <div class="controls">
      <label>地址
        <input id="agent_base_url" type="text" style="width:190px" />
      </label>
      <label>API
        <input id="agent_api_key" type="text" style="width:340px" />
      </label>
      <label>中纪检库名称
        <input id="agent_name_ccdi" type="text" style="width:160px" />
      </label>
      <label>校纪检库名称
        <input id="agent_name_bit" type="text" style="width:160px" />
      </label>
      <label>党办规范库名称
        <input id="agent_name_dzb" type="text" style="width:190px" />
      </label>
      <button id="agent_save_btn" class="btn btn-primary" onclick="saveAgentConfig()">保存配置</button>
      <button id="agent_refresh_btn" class="btn" onclick="refreshAgentStatus()">手动刷新</button>
      <button id="agent_migrate_btn" class="btn btn-danger" onclick="openMigrationDialog()">迁库</button>
      <button id="agent_cancel_parsing_btn" class="btn" onclick="cancelAllParsing()">取消全部解析</button>
    </div>
    <div id="agent_msg" class="inline-note" style="display:none"></div>
    <div id="agent_error" class="inline-error" style="display:none"></div>
    <div class="agent-overview" style="margin-top:14px">
      <div id="agent_datasets" class="agent-libs"></div>
    </div>
      </div>

      <div class="card" id="replacement_card">
        <div class="card-head">
          <h2>多版本文件替换记录</h2>
          <span class="muted">新版本上传后，旧版本从知识库删除；本地文件全部保留</span>
        </div>
        <div id="replacement_records"></div>
      </div>
    </section>

    <section class="panel" data-panel="backup">
      <div class="card">
        <div class="card-head">
          <h2>备份文件迁移</h2>
          <span class="muted">独立任务：每个三级目录建立知识库，按文件数从少到多上传，解析窗口 30</span>
        </div>
        <div class="controls backup-controls">
          <label class="backup-path">服务器文件夹
            <input id="backup_root" placeholder="例如 /data/backup 或 D:\备份" />
          </label>
          <button class="btn" id="backup_scan_btn" onclick="scanBackup()">扫描目录</button>
          <button class="btn btn-primary" id="backup_start_btn" onclick="startBackup()">开始迁移</button>
          <button class="btn" id="backup_stop_btn" onclick="stopBackup()">停止</button>
        </div>
        <div class="hint">
          目录结构：文件夹A / 二级目录 / 三级目录 / 文件。中纪检、校纪检目录复用现有知识库并补登记版本索引；
          其他三级目录新建“备份-二级-三级”知识库。使用与「知识库」页相同的 RAGFlow 地址和 API Key；
          该任务独立运行，不影响爬取、上传和索引任务；本页用「开始迁移」启动，顶部「开始」仍属于爬取/上传任务。
        </div>
        <div class="backup-msg" id="backup_msg">空闲</div>
        <div class="stat-row" id="backup_overall"></div>
        <div class="bar" id="backup_bar"><span></span></div>
        <div id="backup_dirs"><div class="muted">填写文件夹路径后点「扫描目录」预览三级目录与文件数。</div></div>
      </div>
    </section>

    <section class="panel" data-panel="docs">
      <div class="card">
        <div class="card-head">
          <h2>本地文件路径修复</h2>
          <span class="muted">项目复制到服务器、文件搬家后，把旧地址重新指向服务器上的文件</span>
        </div>
        <div class="controls backup-controls">
          <label class="backup-path">党政规范文件根目录（可选，留空只修复项目内路径）
            <input id="repair_dzb_root" placeholder="例如 /data/regulations/党办规范" />
          </label>
          <button class="btn btn-primary" onclick="repairLocalPaths()">扫描并修复</button>
        </div>
        <div class="hint">
          中纪检/校纪检优先按当前输出目录下的「中纪检」「校纪检」相对路径重定位；仍找不到时按文件名在来源目录里找唯一文件。
          党办规范默认在当前输出目录的「党办规范」下找，也可在上面填写服务器上的新根目录。
        </div>
        <div class="backup-msg" id="repair_result">需要时点「扫描并修复」。</div>
      </div>
      <div class="card">
        <div class="card-head">
          <h2>历史记录</h2>
      <div class="files-controls">
        <span class="muted">每页
          <select id="files_page_size" onchange="setFilesPageSize(this.value)">
            <option value="10">10</option>
            <option value="20" selected>20</option>
            <option value="50">50</option>
            <option value="100">100</option>
          </select>
        </span>
        <button id="files_prev" onclick="setFilesPage(filesPage - 1)">上一页</button>
        <span class="pager" id="files_pager"></span>
        <span class="muted" id="files_page_info">—</span>
        <button id="files_next" onclick="setFilesPage(filesPage + 1)">下一页</button>
      </div>
    </div>
    <table class="files-table">
      <colgroup>
        <col style="width:90px" />
        <col />
        <col style="width:220px" />
        <col style="width:170px" />
        <col style="width:90px" />
      </colgroup>
      <thead>
        <tr>
          <th class="th-sort" onclick="sortFilesBy('source')">来源<span class="arrow" id="arrow_source"></span></th>
          <th class="th-sort" onclick="sortFilesBy('title')">标题<span class="arrow" id="arrow_title"></span></th>
          <th class="th-sort" onclick="sortFilesBy('category_path')">分类<span class="arrow" id="arrow_category_path"></span></th>
          <th class="th-sort" onclick="sortFilesBy('crawled_at')">爬取时间<span class="arrow" id="arrow_crawled_at"></span></th>
          <th class="th-sort" onclick="sortFilesBy('uploaded')">已上传<span class="arrow" id="arrow_uploaded"></span></th>
        </tr>
      </thead>
      <tbody id="files"></tbody>
    </table>
  </div>

  <div class="card" id="versions_card">
    <div class="card-head">
      <h2><button id="version_toggle_btn" class="section-toggle" onclick="toggleVersionsCard()" title="展开/收起">▼</button> 多版本文档</h2>
      <span class="muted">仅最新版本会进入学科智能体</span>
    </div>
    <div id="version_card_body">
      <div class="version-controls">
        <input id="version_search" type="search" placeholder="搜索标题、链接后缀或位置" oninput="changeVersionSearch(this.value)" />
        <div class="tab-group" id="version_source_tabs">
          <button type="button" class="tab active" data-source="all" onclick="setVersionSource('all')">全部</button>
          <button type="button" class="tab" data-source="ccdi" onclick="setVersionSource('ccdi')">中纪检</button>
          <button type="button" class="tab" data-source="bit" onclick="setVersionSource('bit')">校纪检</button>
          <button type="button" class="tab" data-source="dzb" onclick="setVersionSource('dzb')">党办规范</button>
        </div>
        <label class="muted">每页
          <select id="version_page_size" onchange="changeVersionPageSize(this.value)">
            <option value="5">5</option>
            <option value="10" selected>10</option>
            <option value="20">20</option>
            <option value="50">50</option>
          </select>
        </label>
      </div>
      <div id="version_families" class="version-families"></div>
      <div class="version-pager">
        <button onclick="setVersionPage(versionPage - 1)">上一页</button>
        <span id="version_pager"></span>
        <button onclick="setVersionPage(versionPage + 1)">下一页</button>
        <span class="muted">跳至</span>
        <input id="version_jump" type="number" min="1" value="1" onchange="jumpVersionPage(this.value)" />
        <span class="muted">页</span>
        <span id="version_page_info" class="muted">—</span>
      </div>
    </div>
      </div>
    </section>
  </main>
</div>

<div class="toast-wrap" id="toasts"></div>

  <div class="dialog-mask" id="migration_dialog" role="dialog" aria-modal="true" aria-labelledby="migration_title">
    <div class="dialog-box">
      <h3 id="migration_title">确认迁移学科智能体知识库？</h3>
      <p>此操作会删除当前的「中纪检」「校纪检」「党办规范」知识库，然后创建同名新库，并把本地每个标题族的最新版本重新上传。</p>
      <p>迁库前会尽量补录历史发布日期；旧库数据删除后无法通过本程序恢复。任务执行期间不能爬取或上传。</p>
      <div class="dialog-actions">
        <button type="button" onclick="closeMigrationDialog()">取消</button>
        <button type="button" class="danger" id="migration_confirm_btn" onclick="confirmMigration()">再次确认并迁库</button>
      </div>
    </div>
  </div>

<script>
async function api(url, options) {
  const res = await fetch(url, options);
  const data = await res.json().catch(() => ({}));
  return { ok: res.ok, status: res.status, data };
}

function setCtlStatus(text, isError) {
  const el = document.getElementById('ctl_status');
  if (el) {
    el.textContent = text;
    el.style.color = isError ? '#d64545' : '#12946a';
  }
  // 操作失败时除了写在任务卡里，再弹一个浮动提示：
  // 用户可能正在其它面板，看不到「运行控制」里的这行字。
  if (isError) toast(text, 'error');
}

// ---------------------------------------------------------------
// 系统化布局：左侧导航切换面板 + 顶部通知
// ---------------------------------------------------------------
const PANEL_META = {
  overview: ['总览', '运行状态、今日新增与各来源进度'],
  kb: ['知识库', '学科智能体连接、三个库状态与多版本替换记录'],
  backup: ['备份文件迁移', '按三级目录建立知识库、上传并解析备份文件'],
  crawl: ['进度详情', '爬取、索引与上传任务的进度节点与明细'],
  docs: ['文件与版本', '历史记录与多版本文档'],
};

function showPanel(name) {
  const target = PANEL_META[name] ? name : 'overview';
  document.querySelectorAll('.panel').forEach(p => {
    p.classList.toggle('active', p.getAttribute('data-panel') === target);
  });
  document.querySelectorAll('.nav-item').forEach(btn => {
    btn.classList.toggle('active', btn.getAttribute('data-panel') === target);
  });
  const meta = PANEL_META[target];
  const title = document.getElementById('page_title');
  const sub = document.getElementById('page_sub');
  if (title) title.textContent = meta[0];
  if (sub) sub.textContent = meta[1];
  try { localStorage.setItem('dsh_panel', target); } catch (e) {}
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function toast(message, type) {
  const wrap = document.getElementById('toasts');
  if (!wrap || !message) return;
  const level = type || 'info';
  const icon = level === 'error' ? '✕' : (level === 'success' ? '✓' : (level === 'warning' ? '!' : 'i'));
  const el = document.createElement('div');
  el.className = 'toast toast-' + level;
  el.innerHTML = '<span class="toast-ico">' + icon + '</span>'
    + '<span class="toast-text">' + esc(message) + '</span>'
    + '<button class="toast-close" onclick="this.parentNode.remove()">×</button>';
  wrap.appendChild(el);
  setTimeout(() => { if (el.parentNode) el.remove(); }, 6000);
}

function setConnBanner(message) {
  const el = document.getElementById('conn_banner');
  if (!el) return;
  if (!message) {
    el.style.display = 'none';
    return;
  }
  const text = document.getElementById('conn_text');
  if (text) text.textContent = message;
  el.style.display = 'flex';
}

async function startCrawlSource(source) {
  const r = await api('/api/crawl', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ source: source }),
  });
  if (!r.ok) {
    toast('启动爬取失败：' + (r.data.error || r.status), 'error');
    return;
  }
  toast((SOURCE_LABELS[source] || '全部来源') + '爬取任务已启动', 'success');
}

function retrySource(source) {
  startCrawlSource(source);
}

let uiMode = 'run';
let uiUpload = 'manual';
let uiTaskMode = 'crawl_upload';
let activeStage = 'crawl';
let agentFullApiKey = '';
let agentMaskedApiKey = '';
let agentConnected = null;  // null=未知；true/false=最近一次知识库连接结果
let prevUploadRunning = false;
let prevRunningAny = false;
let uiRunning = false;
let uiPaused = false;
// 状态文件里是否有来源仍标记为 running（可能是终端/其它进程在跑）
let uiStateBusy = false;
let uiParallel = true;
let uiFullTest = false;
let uiTestSched = 'interval';
let uiTestScope = 'all';
let uiTestSources = ['ccdi', 'bit', 'dzb'];
let uiUploadScope = 'all';
let uiUploadSources = ['ccdi', 'bit', 'dzb'];
let scopeEditAt = 0;
let filesPage = 1;
let filesPageSize = 20;
let filesSort = 'crawled_at';
let filesDir = 'desc';
let filesPages = 1;
let uploadHideTimer = null;
let uploadSessionActive = false;
let lastUploadSig = null;
let uiYearPanelOpen = true;
const expandedYears = new Set();
const expandedPageDetails = new Set();
let allVersionFamilies = [];
let versionPage = 1;
let versionPageSize = 10;
let versionSource = 'all';
let versionQuery = '';
let versionCardOpen = true;

function applyVisual() {
  const auto = (uiTaskMode === 'crawl_upload');
  document.getElementById('panel_run').style.display = (uiMode === 'run') ? 'block' : 'none';
  document.getElementById('panel_test').style.display = (uiMode === 'test') ? 'block' : 'none';
  document.querySelectorAll('#mode_tabs .tab').forEach(t => {
    t.classList.toggle('active', t.dataset.mode === uiMode);
  });
  document.querySelectorAll('#task_mode_tabs .tab').forEach(t => {
    t.classList.toggle('active', t.dataset.task === uiTaskMode);
  });
  document.querySelectorAll('#parallel_tabs .tab').forEach(t => {
    t.classList.toggle('active', (t.dataset.parallel === 'parallel') === uiParallel);
  });
  document.querySelectorAll('#fulltest_tabs .tab').forEach(t => {
    t.classList.toggle('active', (t.dataset.fulltest === 'on') === uiFullTest);
  });
  document.querySelectorAll('#testsched_tabs .tab').forEach(t => {
    t.classList.toggle('active', t.dataset.testsched === uiTestSched);
  });
  document.querySelectorAll('#test_scope_tabs .tab').forEach(t => {
    t.classList.toggle('active', t.dataset.scope === uiTestScope);
  });
  document.querySelectorAll('#test_source_checks input').forEach(cb => {
    cb.checked = uiTestScope === 'all' ? true : uiTestSources.includes(cb.value);
    cb.disabled = uiTestScope === 'all';
  });
  const sourceHint = document.getElementById('test_source_hint');
  if (sourceHint) {
    sourceHint.textContent = uiTestScope === 'all'
      ? '全量爬取：中纪检、校纪检、党办规范三个来源都会执行。'
      : '只爬取勾选的来源：' + selectedTestSources()
          .map(x => SOURCE_LABELS[x] || x).join('、');
  }
  document.querySelectorAll('#upload_scope_tabs .tab').forEach(t => {
    t.classList.toggle('active', t.dataset.uscope === uiUploadScope);
  });
  document.querySelectorAll('#upload_source_checks input').forEach(cb => {
    cb.checked = uiUploadScope === 'all' ? true : uiUploadSources.includes(cb.value);
    cb.disabled = uiUploadScope === 'all';
  });
  const uploadHint = document.getElementById('upload_source_hint');
  if (uploadHint) {
    uploadHint.textContent = uiUploadScope === 'all'
      ? '全量上传：中纪检、校纪检、党办规范三个来源都会执行。'
      : '只上传勾选的来源：' + selectedUploadSources()
          .map(x => SOURCE_LABELS[x] || x).join('、');
  }
  const isInterval = (uiTestSched !== 'daily');
  const intervalBlock = document.getElementById('test_interval_block');
  if (intervalBlock) intervalBlock.style.display = isInterval ? 'flex' : 'none';
  const dailyBlock = document.getElementById('test_daily_block');
  if (dailyBlock) dailyBlock.style.display = isInterval ? 'none' : 'flex';
  const schedHint = document.getElementById('test_sched_hint');
  if (schedHint) {
    schedHint.textContent = isInterval
      ? '按上面的间隔自动触发爬取与上传（爬取/上传分别按各自勾选的来源执行）。'
      : '按上面的「每日爬取/上传时间」触发：爬取使用测试模式的来源与条数，上传使用上传范围勾选的来源。';
  }
  document.getElementById('top_btn_upload').style.display = auto ? 'none' : 'inline-flex';
}

// 用户正在编辑的输入框不要被轮询回写覆盖（否则会出现“打字/点击上下键不灵敏”）
function setInputValue(id, value) {
  const el = document.getElementById(id);
  if (!el) return;
  if (document.activeElement === el) return;
  el.value = value;
}

function applySettings(s) {
  uiMode = (s.mode === 'test') ? 'test' : 'run';
  uiUpload = s.upload_mode === 'auto' ? 'auto' : 'manual';
  uiTaskMode = ['crawl_only', 'upload_only', 'crawl_upload'].includes(s.task_mode)
    ? s.task_mode
    : (uiUpload === 'manual' ? 'crawl_only' : 'crawl_upload');
  uiParallel = !!s.parallel;
  uiFullTest = !!s.full_test;
  uiTestSched = (s.test_schedule_mode === 'daily') ? 'daily' : 'interval';
  // 用户刚改过范围时，别让在途的轮询把本地选择覆盖回去
  const allowScopeUpdate = (Date.now() - scopeEditAt) > 5000;
  if (allowScopeUpdate) {
    uiTestScope = (s.test_scope === 'selected') ? 'selected' : 'all';
    uiTestSources = Array.isArray(s.test_sources) && s.test_sources.length
      ? s.test_sources.filter(x => ['ccdi', 'bit', 'dzb'].includes(x))
      : ['ccdi', 'bit', 'dzb'];
    uiUploadScope = (s.upload_scope === 'selected') ? 'selected' : 'all';
    uiUploadSources = Array.isArray(s.upload_sources) && s.upload_sources.length
      ? s.upload_sources.filter(x => ['ccdi', 'bit', 'dzb'].includes(x))
      : ['ccdi', 'bit', 'dzb'];
  }
  setInputValue('test_count', s.test_count);
  setInputValue('test_pdf_scale_bit', s.pdf_scale_bit);
  if (document.getElementById('run_crawl_time')) {
    setInputValue('run_crawl_time', s.crawl_time || '');
    setInputValue('run_upload_time', s.upload_time || '');
    setInputValue('test_crawl_time', s.crawl_time || '');
    setInputValue('test_upload_time', s.upload_time || '');
    if (s.upload_interval_days !== undefined && s.upload_interval_days !== null) {
      setInputValue('run_upload_days', s.upload_interval_days);
      setInputValue('test_upload_days', s.upload_interval_days);
    }
    document.getElementById('run_schedule_info').innerHTML =
      timeTag('下一次爬取', fmtTime(s.next_daily_crawl_at), 'next')
      + timeTag('下一次上传', nextUploadLabel(s), 'next');
  }
  if (allowScopeUpdate && s.test_source) {
    // 兼容旧后端的单选来源字段；新后端用 test_scope / test_sources
    if (!s.test_scope && s.test_source !== 'all') {
      uiTestScope = 'selected';
      uiTestSources = [s.test_source];
    }
  }
  applyIntervalDisplay('test_crawl_interval', 'test_crawl_unit', s.crawl_interval_minutes);
  applyIntervalDisplay('test_upload_interval', 'test_upload_unit', s.upload_interval_minutes);
  const schedEl = document.getElementById('test_schedule_info');
  if (schedEl) {
    schedEl.innerHTML =
      timeTag('下一次爬取', fmtTime(uiTestSched === 'daily' ? s.next_daily_crawl_at : s.next_crawl_at), 'next')
      + timeTag('下一次上传',
          uiTestSched === 'daily' ? nextUploadLabel(s) : fmtTime(s.next_upload_at), 'next');
  }
  if (s.output_dir) {
    setInputValue('top_output_dir', s.output_dir);
    document.getElementById('output_dir_display').textContent = s.output_dir;
  }
  if (s.config_info) renderConfigInfo(s.config_info);
  applyVisual();
  uiRunning = !!(
    s.crawl_running || s.upload_running || s.migration_running || s.index_building
  );
  uiPaused = !!s.paused;
  const toggleBtn = document.getElementById('top_btn_toggle');
  const toggleLabel = uiPaused ? '继续' : ((uiRunning && !uiPaused) ? '暂停' : '开始');
  toggleBtn.innerHTML = ((uiRunning && !uiPaused) ? '⏸' : '▶')
    + ' <span>' + toggleLabel + '</span>';
  toggleBtn.title = toggleLabel;
  toggleBtn.classList.toggle('pause-mode', uiRunning && !uiPaused);
  // 状态文件里还有来源显示「运行中」时，停止按钮必须可用，
  // 否则会出现「进度卡片在爬、顶部停止却是灰的」。
  const busy = uiRunning || uiStateBusy;
  const indexReady = s.index_ready !== false;
  toggleBtn.disabled = false;
  document.getElementById('top_btn_stop').disabled = !busy;
  document.getElementById('top_btn_upload').disabled = busy || !indexReady;
  const migrateBtn = document.getElementById('agent_migrate_btn');
  if (migrateBtn) migrateBtn.disabled = busy;
  document.getElementById('top_btn_output_dir').disabled = uiRunning;
  document.getElementById('top_output_dir').disabled = uiRunning;
  const stateText = !busy
    ? '空闲'
    : (uiRunning ? (uiPaused ? '已暂停' : '运行中') : '运行中（其它进程）');
  const stateEl = document.getElementById('top_state');
  stateEl.textContent = stateText;
  stateEl.className = 'status-chip ' + (busy ? (uiPaused ? 'paused' : 'running') : 'idle');
  const sideState = document.getElementById('side_state');
  if (sideState) sideState.textContent = stateText;
  const sideDot = document.getElementById('side_dot');
  if (sideDot) sideDot.className = 'dot ' + (busy ? (uiPaused ? 'paused' : 'running') : 'idle');
}

function currentSettings() {
  return {
    mode: uiMode,
    test_count: parseInt(document.getElementById('test_count').value, 10),
    test_scope: uiTestScope,
    test_sources: selectedTestSources(),
    upload_scope: uiUploadScope,
    upload_sources: selectedUploadSources(),
    full_test: uiFullTest,
    test_schedule_mode: uiTestSched,
    upload_mode: uiUpload,
    task_mode: uiTaskMode,
    parallel: uiParallel,
  };
}

async function saveSettings() {
  const r = await api('/api/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(currentSettings()),
  });
  if (!r.ok) { setCtlStatus('保存失败：' + (r.data.error || r.status), true); return; }
  setCtlStatus('设置已保存', false);
}

function setMode(mode) {
  uiMode = mode;
  applyVisual();
  if (agentFullApiKey) {
    document.getElementById('agent_api_key').value = agentFullApiKey;
  }
  saveSettings();
}

function setUpload(mode) {
  uiUpload = mode;
  applyVisual();
  saveSettings();
}

const TASK_MODE_LABELS = {
  crawl_only: '仅爬取',
  upload_only: '仅上传',
  crawl_upload: '爬取并自动上传',
};

function setTaskMode(mode) {
  if (!TASK_MODE_LABELS[mode]) return;
  uiTaskMode = mode;
  applyVisual();
  saveSettings();
  toast('任务模式已切换为「' + TASK_MODE_LABELS[mode] + '」', 'success');
}

function setParallel(value) {
  uiParallel = !!value;
  applyVisual();
  saveSettings();
}

function setFullTest(value) {
  uiFullTest = !!value;
  applyVisual();
  saveSettings();
}

function setTestSched(value) {
  uiTestSched = (value === 'daily') ? 'daily' : 'interval';
  applyVisual();
  saveSettings();
}

function selectedTestSources() {
  if (uiTestScope === 'all') return ['ccdi', 'bit', 'dzb'];
  return ['ccdi', 'bit', 'dzb'].filter(x => uiTestSources.includes(x));
}

function setTestScope(scope) {
  scopeEditAt = Date.now();
  uiTestScope = scope === 'selected' ? 'selected' : 'all';
  if (uiTestScope === 'all') uiTestSources = ['ccdi', 'bit', 'dzb'];
  applyVisual();
  saveSettings();
}

function onTestSourceChange() {
  scopeEditAt = Date.now();
  const checked = Array.from(
    document.querySelectorAll('#test_source_checks input:checked')
  ).map(cb => cb.value);
  if (!checked.length) {
    toast('至少保留一个要爬取的来源', 'warning');
    applyVisual();
    return;
  }
  uiTestScope = 'selected';
  uiTestSources = checked;
  applyVisual();
  saveSettings();
}

function selectedUploadSources() {
  if (uiUploadScope === 'all') return ['ccdi', 'bit', 'dzb'];
  return ['ccdi', 'bit', 'dzb'].filter(x => uiUploadSources.includes(x));
}

function setUploadScope(scope) {
  scopeEditAt = Date.now();
  uiUploadScope = scope === 'selected' ? 'selected' : 'all';
  if (uiUploadScope === 'all') uiUploadSources = ['ccdi', 'bit', 'dzb'];
  applyVisual();
  saveSettings();
}

function onUploadSourceChange() {
  scopeEditAt = Date.now();
  const checked = Array.from(
    document.querySelectorAll('#upload_source_checks input:checked')
  ).map(cb => cb.value);
  if (!checked.length) {
    toast('至少保留一个要上传的来源', 'warning');
    applyVisual();
    return;
  }
  uiUploadScope = 'selected';
  uiUploadSources = checked;
  applyVisual();
  saveSettings();
}

async function saveScheduleTimes(scope) {
  const prefix = (scope === 'test') ? 'test_' : 'run_';
  const body = {
    crawl_time: document.getElementById(prefix + 'crawl_time').value || '',
    upload_time: document.getElementById(prefix + 'upload_time').value || '',
  };
  const r = await api('/api/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  });
  if (!r.ok) { setCtlStatus('保存定时时间失败：' + (r.data.error || r.status), true); return; }
  setCtlStatus('定时时间已保存', false);
  if (r.data.settings) applySettings(r.data.settings);
}

async function saveUploadDays(el) {
  const raw = el && el.value !== undefined
    ? el.value
    : document.getElementById('run_upload_days').value;
  const days = parseInt(raw, 10);
  if (isNaN(days) || days < 0) {
    setCtlStatus('上传间隔必须是不小于 0 的整数', true);
    return;
  }
  const r = await api('/api/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ upload_interval_days: days }),
  });
  if (!r.ok) { setCtlStatus('保存上传间隔失败：' + (r.data.error || r.status), true); return; }
  setCtlStatus(
    days === 0
      ? '上传间隔已设为 0：每次爬取结束后立即上传全部未上传文件'
      : '上传间隔已设为每 ' + days + ' 天统一上传',
    false
  );
  if (r.data.settings) applySettings(r.data.settings);
}

async function savePdfScale() {
  const value = parseFloat(document.getElementById('test_pdf_scale_bit').value);
  if (isNaN(value)) { setCtlStatus('缩放必须是数字', true); return; }
  const r = await api('/api/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ pdf_scale_bit: value }),
  });
  if (!r.ok) { setCtlStatus('保存缩放失败：' + (r.data.error || r.status), true); return; }
  setCtlStatus('校纪检 PDF 缩放已保存', false);
  if (r.data.settings) applySettings(r.data.settings);
}

function renderConfigInfo(info) {
  const el = document.getElementById('run_config_view');
  if (!el) return;
  el.innerHTML = Object.keys(info).map(key =>
    '<div class="cfg-row"><span class="cfg-key">' + esc(key) + '</span>'
    + '<span class="cfg-val">' + esc(String(info[key])) + '</span></div>'
  ).join('');
}

function fmtTime(iso) {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '—';
  const p = n => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' '
    + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
}

// 「下一次上传」：间隔设为 0 时是随爬取立即上传，没有固定时间点
function nextUploadLabel(s) {
  if (s && s.upload_strategy === 'interval' && s.upload_interval_days === 0) {
    return '随爬取立即上传';
  }
  return fmtTime(s ? s.next_daily_upload_at : null);
}

// 中纪检上次各区间爬到哪：正向边界 / 倒爬起点与游标 / 最大有效编号
function ccdiRangeInfo(iw) {
  if (!iw || !iw.last_id) return '';
  const tags = [];
  const fwd = iw.forward_last_valid || 0;
  const bmin = iw.backward_last_valid || 0;
  const bmax = iw.backward_max_valid || 0;
  if (fwd) tags.push('<span class="tag tag-range-fwd">正爬最大有效 ' + fwd + '</span>');
  if (bmin) tags.push('<span class="tag tag-range-back">倒爬最小有效 ' + bmin + '</span>');
  if (bmax) tags.push('<span class="tag tag-range-back">倒爬最大有效 ' + bmax + '</span>');
  const maxValid = iw.last_valid_id || 0;
  if (maxValid) {
    tags.push('<span class="tag tag-range-max">最大有效编号 ' + maxValid + '</span>');
  }
  if (!tags.length) return '';
  return '<div class="range-tags"><span class="tag tag-range-label">上次区间</span>'
    + tags.join('') + '</div>';
}

let uiFailedOpen = false;
let lastSettings = {};

function toggleFailedIds() {
  uiFailedOpen = !uiFailedOpen;
  const el = document.getElementById('failed_card');
  if (el) el.innerHTML = failedCardHtml(lastSettings);
}

// 右下列：失败编号总数 + 可展开的具体编号 + 立即重试
function failedCardHtml(settings) {
  const ids = settings.failed_ids || [];
  let html = '<div class="side-title">失败编号</div>';
  if (!ids.length) {
    return html + '<div class="pc-msg">当前没有失败编号</div>';
  }
  html += '<div class="pc-msg">共 <b>' + ids.length + '</b> 个待重试</div>'
    + '<div class="range-tags">'
    + '<span class="tag tag-failed">' + ids.length + ' 个</span>'
    + (settings.next_failed_retry_at
        ? '<span class="tag tag-time next">下次 ' + esc(fmtTime(settings.next_failed_retry_at)) + '</span>'
        : '<span class="tag tag-time">第 ' + (settings.failed_retry_round || 0) + '/3 轮</span>')
    + '</div>';
  html += '<div class="failed-actions">'
    + '<button class="mini-btn" onclick="toggleFailedIds()">'
    + (uiFailedOpen ? '收起编号' : '展开编号') + '</button>'
    + '<button class="mini-btn" onclick="retryFailed()"'
    + (settings.crawl_running ? ' disabled' : '') + '>立即重试</button>'
    + '</div>';
  if (uiFailedOpen) {
    html += '<div class="failed-ids">'
      + ids.map(i => '<span class="tag tag-failed">' + i + '</span>').join('')
      + '</div>';
  }
  return html;
}

// 时间标签：next 用于“下一次”，默认用于“上一次”
function timeTag(label, value, variant) {
  const raw = value || '—';
  const shown = (typeof raw === 'string' && /^\d{4}-\d{2}-\d{2}T/.test(raw))
    ? fmtTime(raw) : raw;
  return '<span class="tag tag-time' + (variant ? ' ' + variant : '') + '">'
    + esc(label) + '：' + esc(shown) + '</span>';
}

// 分钟数回填到「数值 + 单位」控件（能被 60 整除时用小时显示）
function applyIntervalDisplay(inputId, unitId, minutes) {
  const input = document.getElementById(inputId);
  const unit = document.getElementById(unitId);
  if (!input || !unit) return;
  if (document.activeElement === input) return;
  const m = parseInt(minutes, 10) || 0;
  if (m > 0 && m % 60 === 0) {
    input.value = m / 60;
    unit.value = '60';
  } else {
    input.value = m;
    unit.value = '1';
  }
}

function intervalMinutes(inputId, unitId) {
  const value = parseInt(document.getElementById(inputId).value, 10);
  const unit = parseInt(document.getElementById(unitId).value, 10) || 1;
  if (isNaN(value) || value < 0) return 0;
  return value * unit;
}

async function saveTestIntervals() {
  const body = {
    crawl_interval_minutes: intervalMinutes('test_crawl_interval', 'test_crawl_unit'),
    upload_interval_minutes: intervalMinutes('test_upload_interval', 'test_upload_unit'),
  };
  const r = await api('/api/settings', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  });
  if (!r.ok) { setCtlStatus('保存间隔失败：' + (r.data.error || r.status), true); return; }
  setCtlStatus('间隔设置已保存', false);
  if (r.data.settings) applySettings(r.data.settings);
}

async function setOutputDir(prefix) {
  const val = document.getElementById(prefix + '_output_dir').value.trim();
  const r = await api('/api/output_dir', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ output_dir: val }),
  });
  if (!r.ok) { setCtlStatus('修改保存位置失败：' + (r.data.error || r.status), true); return; }
  setCtlStatus('保存位置已更新', false);
  if (r.data.settings) applySettings(r.data.settings);
}

async function startCrawl() {
  const body = { source: 'all' };
  let targets = ['ccdi', 'bit', 'dzb'];
  if (uiMode === 'test') {
    targets = selectedTestSources();
    if (!targets.length) {
      toast('请至少勾选一个要爬取的来源', 'warning');
      return;
    }
    body.sources = targets;
  }
  const r = await api('/api/crawl', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  });
  if (!r.ok) { setCtlStatus('启动爬取失败：' + (r.data.error || r.status), true); return; }
  const taskLabel = TASK_MODE_LABELS[uiTaskMode] || '任务';
  setCtlStatus(taskLabel + '已启动', false);
  toast(taskLabel + '已启动'
    + (uiTaskMode === 'upload_only' ? '（本地未上传文件；缺索引时会先建立）'
      : '（' + targets.map(x => SOURCE_LABELS[x] || x).join('、') + '）'), 'success');
  // 立即刷新一次，让顶部状态和进度卡马上显示“运行中”，不用等下一次轮询
  await refresh();
}

async function startUpload() {
  const sources = selectedUploadSources();
  if (!sources.length) {
    toast('请至少勾选一个要上传的来源', 'warning');
    return;
  }
  const r = await api('/api/upload', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ sources }),
  });
  if (!r.ok) { setCtlStatus('启动上传失败：' + (r.data.error || r.status), true); return; }
  setCtlStatus('上传任务已启动', false);
  toast('上传任务已启动（' + sources.map(x => SOURCE_LABELS[x] || x).join('、') + '）', 'success');
  await refresh();
}

async function toggleRun() {
  if (uiRunning && uiPaused) {
    const r = await api('/api/resume', { method: 'POST' });
    if (!r.ok) { setCtlStatus('继续失败：' + (r.data.error || r.status), true); return; }
    setCtlStatus(r.data.message || '任务已继续', false);
    toast(r.data.message || '任务已继续', 'success');
    return;
  }
  if (uiRunning) {
    const r = await api('/api/pause', { method: 'POST' });
    if (!r.ok) { setCtlStatus('暂停失败：' + (r.data.error || r.status), true); return; }
    setCtlStatus(r.data.message || '任务已暂停', false);
    toast(r.data.message || '任务已暂停', 'warning');
    return;
  }
  await startCrawl();
}

async function stopTop() {
  const r = await api('/api/stop', { method: 'POST' });
  if (!r.ok) { setCtlStatus('终止失败：' + (r.data.error || r.status), true); return; }
  setCtlStatus(r.data.message || '已终止所有任务', false);
  toast(r.data.message || '已终止所有任务', 'warning');
}

async function retryFailed() {
  const r = await api('/api/retry_failed', { method: 'POST' });
  if (!r.ok) {
    setCtlStatus('重试失败编号失败：' + (r.data.error || r.status), true);
    return;
  }
  setCtlStatus('已开始重试 ' + (r.data.count || '') + ' 个失败编号', false);
}

async function stopSource() {
  await stopTop();
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function tagNumbers(text) {
  const value = String(text ?? '');
  const pattern = /\\d+(?:\\s*\\/\\s*\\d+)?/g;
  let html = '';
  let last = 0;
  let match;
  while ((match = pattern.exec(value)) !== null) {
    html += esc(value.slice(last, match.index));
    html += '<span class="tag inline-num">' + esc(match[0]) + '</span>';
    last = match.index + match[0].length;
  }
  return html + esc(value.slice(last));
}

function rememberPageDetail(details) {
  const key = details.dataset.detailKey || '';
  if (!key) return;
  if (details.open) expandedPageDetails.add(key);
  else expandedPageDetails.delete(key);
}

function pageIdChips(ids, cls, unmatchedIds) {
  const values = (ids || []).map(String);
  if (!values.length) return '<span class="muted">—</span>';
  return values.map(id => {
    const missing = unmatchedIds && unmatchedIds.has(id);
    return '<span class="id-chip ' + cls + (missing ? ' unmatched' : '') + '">'
      + esc(id) + '</span>';
  }).join('');
}

function renderAgentStatus(data) {
  agentConnected = !!data.ok;
  agentFullApiKey = data.api_key || '';
  agentMaskedApiKey = data.api_key_masked || '';
  setInputValue('agent_base_url', data.base_url || '');
  // 不论运行模式还是测试模式，API Key 都完整显示，方便直接核对/复制
  setInputValue('agent_api_key', agentFullApiKey);
  setInputValue('agent_name_ccdi', data.dataset_name_ccdi || '');
  setInputValue('agent_name_bit', data.dataset_name_bit || '');
  setInputValue('agent_name_dzb', data.dataset_name_dzb || '');

  const errEl = document.getElementById('agent_error');
  const dsEl = document.getElementById('agent_datasets');
  renderAgentTaskCard(data.upload_state || {}, data.parse_settings || {});
  if (!data.ok) {
    errEl.textContent = '知识库连接失败：' + (data.error || '未知错误')
      + '（本地爬取、索引与文件保存不受影响；连接恢复后会自动加载三个库的状态）';
    errEl.style.display = 'flex';
    if (!dsEl.querySelector('.agent-dataset-card')) {
      dsEl.innerHTML = '<div class="card agent-dataset-card">'
        + '<div class="lib-title">知识库未连接</div>'
        + '<div class="muted">配置地址与 API Key 后，这里会显示中纪检 / 校纪检 / 党办规范三个库的文件数、解析进度与库 ID。</div>'
        + '</div>';
    }
    renderAgentRetryBoxes(data.upload_state || {});
    return;
  }
  errEl.style.display = 'none';
  dsEl.innerHTML = (data.datasets || []).map(ds => {
    const source = ds.source || (ds.name === '中纪检' ? 'ccdi' : (ds.name === '校纪检' ? 'bit' : (ds.name === '党办规范' ? 'dzb' : '')));
    const libName = ds.dataset_name || ds.name;
    if (!ds.found) {
      return '<div class="card agent-dataset-card"><div class="lib-title">' + esc(ds.name) + '</div>'
        + '<div class="muted">未找到知识库「' + esc(libName) + '」</div>'
        + (source ? '<div id="agent_retry_' + source + '"></div>' : '')
        + '</div>';
    }
    const extra = (ds.counted !== undefined && ds.total !== ds.counted)
      ? ' <span class="muted">（状态统计 ' + ds.counted + '）</span>' : '';
    return '<div class="card agent-dataset-card">'
      + '<div class="lib-title">' + esc(ds.name) + '</div>'
      + '<div class="stat">' + ds.total + '</div>'
      + '<div class="muted">' + esc(libName) + ' · 文件总数' + extra + '</div>'
      + '<div class="lib-id">库ID：' + esc(ds.dataset_id) + '</div>'
      + '<div class="stat-row">'
      + '<span class="pill done">已完成 ' + ds.done + '</span>'
      + '<span class="pill running">解析中 ' + ds.running + '</span>'
      + '<span class="pill pending">上传中 ' + ds.pending + '</span>'
      + '<span class="pill failed">失败 ' + ds.failed + '</span>'
      + '</div>'
      + (source ? '<div id="agent_retry_' + source + '"></div>' : '')
      + '</div>';
  }).join('') || '<div class="muted">暂无数据</div>';
  renderAgentRetryBoxes(data.upload_state || {});
}

function toggleYearRow(row) {
  const year = row.getAttribute('data-year');
  const detail = row.nextElementSibling;
  if (!detail || !detail.classList.contains('year-page-detail')) return;
  const open = detail.style.display === 'none';
  detail.style.display = open ? 'table-row' : 'none';
  if (open) expandedYears.add(year); else expandedYears.delete(year);
  const arrow = row.querySelector('.year-arrow');
  if (arrow) arrow.textContent = open ? '▾' : '▸';
}

function yearProgressPanel(state) {
  const rows = (state.year_rows || []).slice().sort((a, b) =>
    (parseInt(b.year, 10) || 0) - (parseInt(a.year, 10) || 0)
  );
  if (!rows.length) return '';
  const statusText = {
    pending: '待扫描',
    running: '补录中',
    done: '完成',
    partial: '部分完成',
    error: '异常',
    interrupted: '已中断',
    skipped_no_missing: '无需补录'
  };
  const doneCount = rows.filter(row => row.status === 'done' || row.status === 'skipped_no_missing').length;
  const currentYear = String(state.year || '');
  const webYearsById = new Map();
  const webYearOccurrences = new Map();
  const unmatchedWebIds = new Set();
  rows.forEach(row => {
    const year = String(row.year || '');
    (row.page_results || []).forEach(page => {
      (page.web_ids || []).forEach(id => {
        const key = String(id);
        if (!webYearsById.has(key)) webYearsById.set(key, new Set());
        webYearsById.get(key).add(year);
        const occurrenceKey = year + ':' + key;
        webYearOccurrences.set(
          occurrenceKey,
          (webYearOccurrences.get(occurrenceKey) || 0) + 1
        );
      });
      (page.unmatched_ids || []).forEach(id => unmatchedWebIds.add(String(id)));
    });
    (row.unmatched_web_ids || []).forEach(id => unmatchedWebIds.add(String(id)));
  });
  const repeatedWebIds = [...webYearsById.entries()]
    .filter(([, years]) => years.size > 1)
    .map(([id]) => id);
  const sameYearRepeatedIds = [...webYearOccurrences.entries()]
    .filter(([, count]) => count > 1)
    .map(([key]) => key.split(':').slice(1).join(':'));
  let html = '<details class="year-panel"'
    + (uiYearPanelOpen ? ' open' : '')
    + ' ontoggle="uiYearPanelOpen=this.open">'
    + '<summary><span>中纪检 · 年份日期补全进度</span>'
    + '<span class="muted">完成 ' + doneCount + '/' + rows.length + '</span>'
    + (currentYear ? '<span class="tag running">当前 ' + esc(currentYear) + ' 年</span>' : '')
    + '<span class="tag ' + (repeatedWebIds.length ? 'tag-failed' : 'tag-yes') + '">'
    + '跨年重复' + repeatedWebIds.length + '项</span>'
    + '<span class="tag ' + (sameYearRepeatedIds.length ? 'tag-failed' : 'tag-yes') + '">'
    + '同年重复' + sameYearRepeatedIds.length + '项</span>'
    + '<span class="tag ' + (unmatchedWebIds.size ? 'tag-failed' : 'tag-yes') + '">'
    + '未匹配' + unmatchedWebIds.size + '项</span>'
    + '</summary>'
    + '<div class="year-table-wrap"><table class="year-table"><colgroup>'
    + '<col class="year-column-col"><col style="width:130px"><col class="page-position-col">'
    + '<col style="width:92px"><col></colgroup><thead><tr>'
    + '<th class="year-column">年份</th><th>已扫描 / 共</th>'
    + '<th class="page-position">当前页 / 总页数</th><th>状态</th>'
    + '<th>说明</th></tr></thead><tbody>';
  rows.forEach(row => {
    const total = Number(row.year_total_count || 0);
    const scanned = Number(row.year_scanned || 0);
    const pct = total > 0 ? Math.min(100, Math.round(100 * scanned / total)) : 0;
    const status = row.status || 'pending';
    const safeStatus = ['pending','running','done','partial','interrupted'].includes(status)
      ? status : (status === 'skipped_no_missing' ? 'done' : 'skipped');
    const pages = (row.pages || []).map(p =>
      '第' + p.page + '页 ' + (p.crawled || 0) + '/' + (p.expected || 0)
    ).join('、');
    const reason = pages || row.message || '';
    const pageResults = row.page_results || (row.pages || []).map(p => ({
      page: p.page,
      crawled: p.crawled,
      expected: p.expected,
      complete: false
    }));
    const pageTableRows = pageResults.length
      ? pageResults.map(page => {
          const webIds = page.web_ids || [];
          const localIds = page.matched_local_ids || [];
          const missingIds = page.unmatched_ids || [];
          const detailKey = String(row.year) + ':' + String(page.page);
          const missingSet = new Set(missingIds.map(String));
          return '<tr><td class="page-index">第 <span class="tag inline-num">'
            + esc(page.page) + '</span> 页</td>'
            + '<td class="page-counts">' + esc(page.crawled || 0)
            + ' / ' + esc(page.expected || 0) + '</td>'
            + '<td class="page-status"><span class="tag ' + (page.complete ? 'tag-yes' : 'tag-failed') + '">'
            + (page.complete ? '完成' : '未完成') + '</span></td>'
            + '<td class="page-ids"><details class="page-id-details"'
            + ' data-detail-key="' + esc(detailKey) + '"'
            + (expandedPageDetails.has(detailKey) ? ' open' : '')
            + ' ontoggle="rememberPageDetail(this)">'
            + '<summary title="展开或收起编号明细">'
            + '<span>网页 <span class="tag tag-src-ccdi">' + webIds.length + '</span></span>'
            + '<span>匹配 <span class="tag tag-yes">' + localIds.length + '</span></span>'
            + '<span>未匹配 <span class="tag ' + (missingIds.length ? 'tag-failed' : 'tag-yes') + '">'
            + missingIds.length + '</span></span></summary>'
            + '<div class="page-id-box web"><span class="box-label">网页编号</span>'
            + pageIdChips(webIds, 'web', missingSet) + '</div>'
            + '<div class="page-id-box local"><span class="box-label">本地对应编号</span>'
            + pageIdChips(localIds.map(id => 'ccdi:' + id), 'local', null) + '</div>'
            + '</details></td></tr>';
        }).join('')
      : '<tr><td colspan="4" class="muted">尚未读取页面明细</td></tr>';
    const unmatchedWeb = (row.unmatched_web_ids || []);
    const yearWebIds = new Set(pageResults.flatMap(p => (p.web_ids || []).map(String)));
    const yearLocalIds = new Set(pageResults.flatMap(p => (p.matched_local_ids || []).map(String)));
    const yearUnmatchedIds = new Set([
      ...pageResults.flatMap(p => (p.unmatched_ids || []).map(String)),
      ...unmatchedWeb.map(String)
    ]);
    const webIdTotal = yearWebIds.size;
    const localIdTotal = yearLocalIds.size;
    const unmatchedIdTotal = yearUnmatchedIds.size;
    const matchSummary = '<div class="bf-tags" style="margin-top:7px">'
      + '<span class="tag">网页编号 ' + webIdTotal + '</span>'
      + '<span class="tag tag-yes">本地匹配 ' + localIdTotal + '</span>'
      + '<span class="tag ' + (unmatchedIdTotal ? 'tag-failed' : 'tag-yes') + '">未匹配 '
      + unmatchedIdTotal + '</span>'
      + '<span class="tag ' + (unmatchedIdTotal ? 'tag-failed' : 'tag-yes') + '">'
      + (unmatchedIdTotal ? '未全部匹配' : '全部匹配') + '</span></div>';
    const unmatchedHtml = unmatchedWeb.length
      ? '<div class="bf-tags" style="margin-top:7px"><span class="tag tag-failed">未匹配网页编号 '
        + unmatchedWeb.length + '</span>'
        + unmatchedWeb.map(id => '<span class="tag tag-failed">' + esc(id) + '</span>').join('')
        + '</div>'
      : '';
    const descriptionTags = '<div class="bf-tags">'
      + '<span class="tag ' + (unmatchedIdTotal ? 'tag-failed' : 'tag-yes') + '">'
      + '未匹配' + unmatchedIdTotal + '项</span></div>';
    const descriptionHtml = reason
      ? '<div class="muted" style="margin-top:5px">' + tagNumbers(reason) + '</div>'
      : '';
    html += '<tr class="year-main-row ' + (String(row.year) === currentYear ? 'current' : '')
      + '" data-year="' + esc(row.year) + '" onclick="toggleYearRow(this)">'
      + '<td class="year-column"><span class="year-arrow">'
      + (expandedYears.has(String(row.year)) ? '▾' : '▸')
      + '</span> <b>' + esc(row.year) + '</b></td>'
      + '<td class="num">' + scanned + ' / ' + (total || '—')
      + '<div class="year-progress-mini"><span style="width:' + pct + '%"></span></div></td>'
      + '<td class="num page-position">' + (row.page || '—') + ' / ' + (row.page_count || '—') + '</td>'
      + '<td><span class="tag tag-cat-' + safeStatus + '">'
      + esc(statusText[status] || status) + '</span></td>'
      + '<td class="year-description">' + descriptionTags + descriptionHtml + '</td>'
      + '</tr>'
      + '<tr class="year-page-detail" data-year-detail="' + esc(row.year) + '" style="display:'
      + (expandedYears.has(String(row.year)) ? 'table-row' : 'none') + '">'
      + '<td colspan="5"><table class="year-page-table"><colgroup>'
      + '<col style="width:140px"><col style="width:112px"><col style="width:96px"><col>'
      + '</colgroup><thead><tr>'
      + '<th class="page-index">页码</th><th class="page-counts">爬取数量 / 本页数量</th>'
      + '<th class="page-status">是否完成</th><th class="page-ids">编号明细</th>'
      + '</tr></thead><tbody>'
      + pageTableRows + '</tbody></table>'
      + matchSummary
      + unmatchedHtml + '</td></tr>';
  });
  return html + '</tbody></table></div></details>';
}

function renderUploadDetail(uploadState, parseSettings, summary) {
  const el = document.getElementById('upload_detail');
  if (!el) return;
  const prog = uploadState.progress || {};
  const queue = uploadState.parse_queue || {};
  const migration = uploadState.migration || {};
  const retry = queue.retry || [];
  const active = queue.active || [];
  const uploadStats = (summary && summary.upload_stats) || {};
  let total = 0;
  let uploaded = 0;
  ['ccdi', 'bit', 'dzb'].forEach(src => {
    const row = uploadStats[src] || {};
    total += Number(row.total || 0);
    uploaded += Number(row.uploaded || 0);
  });
  const pct = total > 0 ? Math.min(100, Math.round(100 * uploaded / total)) : 0;
  const labelMap = {ccdi: '中纪检', bit: '校纪检', dzb: '党办规范'};
  const sourceCards = ['ccdi', 'bit', 'dzb'].map(src => {
    const row = uploadStats[src] || {};
    const up = Number(row.uploaded || 0);
    const all = Number(row.total || 0);
    const pending = Number(row.pending || 0);
    const withDocId = Number(row.with_doc_id || 0);
    const noDocId = Math.max(0, up - withDocId);
    const onePct = all > 0 ? Math.min(100, Math.round(100 * up / all)) : 0;
    return '<div class="source-detail-card upload-source-card us-' + src + '">'
      + '<div class="sd-head"><span class="sd-name">' + labelMap[src] + '</span>'
      + '<span class="sd-meta">' + (pending > 0 ? '待传 ' + pending : '全部已上传') + '</span></div>'
      + '<div class="us-num">' + up + ' / ' + all + '</div>'
      + '<div class="us-sub">已上传 / 总数</div>'
      + '<div class="bar"><span style="width:' + onePct + '%"></span></div>'
      + (pending > 0 ? '<div class="us-sub" style="color:#916312;margin-top:6px">还有 ' + pending + ' 个待上传</div>' : '')
      + (noDocId > 0 ? '<div class="us-sub" style="color:#916312;margin-top:4px">其中 ' + noDocId + ' 条无知识库文档ID（历史登记）</div>' : '')
      + '</div>';
  }).join('');
  const uploadedLabel = agentConnected === false ? '本地登记已上传' : '已上传';
  let html = '<div class="card"><div class="card-head"><h2>上传任务</h2>'
    + '<span class="muted">滚动解析窗口 · 只上传每个标题族的最新版本</span></div>'
    + '<div class="stat-row"><span class="pill running">' + uploadedLabel + ' ' + uploaded + '</span>'
    + '<span class="pill pending">待上传 ' + Math.max(0, total - uploaded) + '</span>'
    + '<span class="pill ' + (retry.length ? 'failed' : 'done') + '">解析异常 ' + retry.length + '</span>'
    + (queue.wave ? '<span class="pill pending">波次 ' + queue.wave + '</span>' : '') + '</div>'
    + '<div class="bar"><span style="width:' + pct + '%"></span></div>'
    + '<div class="pc-msg">' + esc(prog.message || '暂无上传任务') + '</div>'
    + '<div class="muted" style="margin-top:10px">同时解析上限 '
    + esc(parseSettings.max_parsing_documents || 30)
    + ' 个 · 未完成持续等待 · FAIL 最多重试 '
    + esc(parseSettings.parse_retry_rounds ?? 3) + ' 次</div>';
  if (migration.status) {
    const label = {running:'迁库中', uploading:'重建完成 · 正在重传', done:'迁库完成', error:'迁库失败', interrupted:'迁库中断'}[migration.status] || migration.status;
    const cls = migration.status === 'done' ? 'done' : (migration.status === 'error' ? 'failed' : 'pending');
    html += '<div class="stat-row"><span class="pill ' + cls + '">' + esc(label) + '</span></div>';
    if (migration.error) html += '<div class="muted" style="color:#b93c3c">' + esc(migration.error) + '</div>';
  }
  html += '</div>';
  if (agentConnected === false) {
    html += '<div class="inline-error" style="display:flex">'
      + '知识库当前未连接：上面和下面的“已上传”来自本地 crawler_state.json 的历史成功记录，'
      + '不代表现在能从 RAGFlow 查到这些文件；连接恢复后可在「知识库」页刷新核对。'
      + '</div>';
  }
  html += '<div class="progress-source-grid" style="margin-top:14px">' + sourceCards + '</div>';
  if (el.dataset.sig === html) return;
  el.dataset.sig = html;
  el.innerHTML = html;
  renderAgentRetryBoxes(uploadState);
}

function renderIndexDetail(uploadState) {
  const el = document.getElementById('index_detail');
  if (!el) return;
  const indexStatus = uploadState.version_index || {};
  const indexSources = indexStatus.sources || {};
  const backfillStatus = uploadState.backfill_status || {};
  const dateProgress = uploadState.date_progress || {};
  const maintenanceFlags = uploadState.maintenance_flags || {};
  const indexBlock = (source, title) => {
    const idx = indexSources[source] || {};
    const stats = dateProgress[source] || {};
    const bf = backfillStatus[source] || {};
    const ready = !!idx.ready;
    const flag = !!maintenanceFlags[source];
    const tags = [];
    if (idx.versions !== undefined) tags.push('版本族 ' + esc(idx.versions));
    if (idx.missing_dates) tags.push('缺日期 ' + esc(idx.missing_dates));
    const dated = Number(stats.dated || 0);
    const totalDocs = Number(stats.total || 0);
    const datePct = totalDocs > 0 ? Math.min(100, Math.round(100 * dated / totalDocs)) : 0;
    let html = '<div class="source-detail-card" id="index_block_' + source + '">'
      + '<div class="sd-head"><span class="sd-name">' + esc(title) + '</span>'
      + '<span class="pill ' + (ready ? 'done' : 'pending') + '">' + (ready ? '已建立' : '待建立') + '</span>'
      + '<span class="sd-meta">' + (idx.built_at ? '建立于 ' + esc(fmtTime(idx.built_at)) : '尚未建立') + '</span></div>'
      + '<div class="bar"><span style="width:' + (ready ? 100 : 0) + '%"></span></div>'
      + '<div class="bf-tags" style="margin-top:8px">'
      + '<span class="tag ' + (flag ? 'tag-yes' : 'tag-no') + '">时效 ' + (flag ? 'true' : 'false') + '</span>'
      + tags.map(x => '<span class="tag">' + x + '</span>').join('') + '</div>'
      + '<div class="bf-msg">' + esc(idx.reason || (ready ? '索引可用于上传' : '日期补齐后自动建立')) + '</div>'
      + (idx.error ? '<div class="bf-error">报错：' + esc(idx.error) + '</div>' : '');
    if (source === 'dzb') {
      html += '<div class="bf-divider"></div>'
        + '<div class="bf-msg">发布年份直接来自目录接口，无需日期补录（'
        + esc(totalDocs) + ' 条）。</div>';
    } else {
      html += '<div class="bf-divider"></div>'
        + '<div class="bf-section-title"><span class="tag tag-cat">日期补全</span>'
        + '<span class="pill ' + (bf.status === 'error' ? 'failed' : 'done') + '">'
        + esc(bf.message || '已完成') + '</span></div>'
        + '<div class="bf-num-line"><span class="bf-num">' + dated + ' / ' + totalDocs + '</span>'
        + '<span class="muted">已有日期 / 总数</span></div>'
        + '<div class="bar"><span style="width:' + datePct + '%"></span></div>';
      if (source === 'ccdi') html += yearProgressPanel(backfillStatus.ccdi || {});
    }
    html += '</div>';
    return html;
  };
  const html = indexBlock('ccdi', '中纪检')
    + indexBlock('bit', '校纪检')
    + indexBlock('dzb', '党办规范');
  if (el.dataset.sig === html) return;
  el.dataset.sig = html;
  const oldYearTable = el.querySelector('.year-table-wrap');
  const oldYearScrollTop = oldYearTable ? oldYearTable.scrollTop : 0;
  el.innerHTML = html;
  const newYearTable = el.querySelector('.year-table-wrap');
  if (newYearTable && oldYearScrollTop > 0) newYearTable.scrollTop = oldYearScrollTop;
}

function renderAgentTaskCard(uploadState, parseSettings, summary) {
  renderUploadDetail(uploadState, parseSettings, summary || {});
  renderIndexDetail(uploadState);
}

function renderAgentRetryBoxes(uploadState) {
  const rows = (uploadState.parse_queue || {}).retry || [];
  for (const source of ['ccdi', 'bit', 'dzb']) {
    const el = document.getElementById('agent_retry_' + source);
    if (!el) continue;
    const items = rows.filter(x => x.source === source);
    const signature = items.map(x => String(x.document_id || '')).join('|');
    if (el.dataset.sig === signature) continue;
    const oldDetails = el.querySelector('details');
    const wasOpen = oldDetails ? oldDetails.open : false;
    el.dataset.sig = signature;
    if (!items.length) {
      el.innerHTML = '';
      continue;
    }
    const pending = items.filter(x => !x.exhausted).length;
    const exhausted = items.length - pending;
    el.innerHTML = '<details class="retry-box"' + (wasOpen ? ' open' : '') + '>'
      + '<summary>解析 FAIL ' + items.length + ' 个 · 待重试 ' + pending
      + (exhausted ? ' · 重试耗尽 ' + exhausted : '') + '</summary>'
      + '<div class="task-id-list">'
      + items.map(x => '<span class="tag ' + (x.exhausted ? 'tag-no' : 'tag-failed')
          + '" title="' + esc(x.file_name || x.reason || '') + '">'
          + esc(x.document_id || '') + '</span>').join('')
      + '</div></details>';
  }
}

async function refreshAgentStatus() {
  const errEl = document.getElementById('agent_error');
  const msgEl = document.getElementById('agent_msg');
  errEl.style.display = 'none';
  if (msgEl) {
    msgEl.style.display = 'block';
    msgEl.textContent = '正在刷新知识库状态…';
  }
  try {
    const res = await fetch('/api/agent_status');
    const data = await res.json();
    renderAgentStatus(data);
    if (msgEl) {
      if (data.ok) {
        msgEl.textContent = '刷新成功 · ' + new Date().toLocaleTimeString();
      } else {
        msgEl.style.display = 'none';
      }
    }
  } catch (e) {
    agentConnected = false;
    errEl.textContent = '请求知识库状态失败：' + String(e);
    errEl.style.display = 'flex';
    if (msgEl) msgEl.style.display = 'none';
  }
}

async function saveAgentConfig() {
  const apiVal = document.getElementById('agent_api_key').value.trim();
  const apiToSave = (uiMode !== 'test' && apiVal === agentMaskedApiKey) ? agentFullApiKey : apiVal;
  const body = {
    base_url: document.getElementById('agent_base_url').value.trim(),
    api_key: apiToSave,
    dataset_name_ccdi: document.getElementById('agent_name_ccdi').value.trim(),
    dataset_name_bit: document.getElementById('agent_name_bit').value.trim(),
    dataset_name_dzb: document.getElementById('agent_name_dzb').value.trim(),
  };
  const r = await api('/api/agent_config', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  });
  if (!r.ok) { setCtlStatus('保存学科智能体配置失败：' + (r.data.error || r.status), true); return; }
  setCtlStatus('学科智能体配置已保存', false);
  await refreshAgentStatus();
}

function openMigrationDialog() {
  if (uiRunning || uiStateBusy) {
    setCtlStatus('当前有任务运行，完成或终止后才能迁库', true);
    return;
  }
  document.getElementById('migration_dialog').classList.add('open');
}

function closeMigrationDialog() {
  document.getElementById('migration_dialog').classList.remove('open');
}

async function confirmMigration() {
  const btn = document.getElementById('migration_confirm_btn');
  btn.disabled = true;
  btn.textContent = '正在启动…';
  try {
    const r = await api('/api/migrate', { method: 'POST' });
    if (!r.ok) {
      setCtlStatus('启动迁库失败：' + (r.data.error || r.status), true);
      return;
    }
    closeMigrationDialog();
    setCtlStatus(r.data.message || '迁库任务已启动', false);
  } finally {
    btn.disabled = false;
    btn.textContent = '再次确认并迁库';
  }
}

async function cancelAllParsing() {
  const btn = document.getElementById('agent_cancel_parsing_btn');
  if (btn) {
    btn.disabled = true;
    btn.textContent = '正在取消…';
  }
  try {
    const r = await api('/api/cancel_parsing', { method: 'POST' });
    if (!r.ok) {
      setCtlStatus('取消解析失败：' + (r.data.error || r.status), true);
      return;
    }
    const count = Number(r.data.cancelled || 0);
    const errors = (r.data.errors || []).join('；');
    setCtlStatus(
      errors
        ? '已取消 ' + count + ' 个解析；部分失败：' + errors
        : '已取消全部解析：' + count + ' 个文件，后续上传已暂停',
      !!errors
    );
    await refreshAgentStatus();
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = '取消全部解析';
    }
  }
}

// 网址过长时只显示末尾，避免撑破卡片
function shortUrl(u) {
  const text = String(u || '');
  return text.length > 52 ? '…' + text.slice(-52) : text;
}

// 状态码小标签：2xx 绿、3xx 蓝、4xx/5xx 红
function httpTag(code) {
  const c = parseInt(code, 10) || 0;
  if (!c) return '';
  const cls = (c >= 200 && c < 300) ? 'ok' : ((c >= 300 && c < 400) ? 'redirect' : (c >= 400 ? 'bad' : ''));
  return '<span class="tag tag-http ' + cls + '">' + c + '</span> ';
}

function fmtCount(value) {
  const n = Number(value || 0);
  return n.toLocaleString('zh-CN');
}

function srcTaskRow(label, value, cls) {
  return '<div class="src-task"><span class="st-label">' + label + '</span>'
    + '<span class="st-value ' + (cls || '') + '">' + esc(value) + '</span></div>';
}

function sourceCard(source, title, p, summary, settings, today) {
  const st = p.status === 'error' ? 'error' : (p.status === 'running' ? 'running' : (p.status === 'paused' ? 'paused' : 'idle'));
  const statusText = {running: '运行中', idle: '空闲', paused: '已暂停', error: '异常中断'}[st] || '空闲';
  const total = Number(p.total || 0);
  const cur = Number(p.current || 0);
  const pct = total > 0 ? Math.min(100, Math.round(100 * cur / total)) : 0;
  const up = (summary.upload_stats || {})[source] || {total: 0, uploaded: 0, pending: 0};
  const idx = ((settings.version_index_status || {}).sources || {})[source] || {};
  const crawlValue = st === 'error' ? '异常中断'
    : (total > 0 ? fmtCount(cur) + ' / ' + fmtCount(total) + ' 条' : (p.message || '暂无任务'));
  const crawlCls = st === 'running' ? 'is-running' : (st === 'error' ? 'is-error' : '');
  const idxValue = idx.ready ? '已建立' : (settings.index_building ? '建立中' : '待建立');
  const idxCls = idx.ready ? 'is-ready' : (settings.index_building ? 'is-running' : 'is-pending');
  const upValue = Number(up.total) > 0
    ? up.uploaded + ' / ' + up.total
      + (agentConnected === false ? '（本地记录）' : ' 已上传')
      + (up.pending ? ' · 待传 ' + up.pending : '')
    : '暂无文件';
  const upCls = Number(up.pending) > 0 ? 'is-pending' : 'is-ready';
  return '<div class="src-card src-' + source + '">'
    + '<div class="src-dots"><i></i><i></i><i></i></div>'
    + '<div class="src-head"><span class="src-name">' + esc(title) + '</span>'
    + '<span class="src-status ' + st + '">' + statusText + '</span></div>'
    + '<div class="src-count">' + fmtCount(cur) + '<small>/ ' + fmtCount(total || cur) + ' 条</small></div>'
    + '<div class="src-today">今日新增 <b>' + today + '</b> 条</div>'
    + '<div class="src-tasks">'
    + srcTaskRow('爬取', crawlValue, crawlCls)
    + srcTaskRow('索引', idxValue, idxCls)
    + srcTaskRow('上传', upValue, upCls)
    + '</div>'
    + '<div class="src-bar"><span style="width:' + pct + '%"></span></div>'
    + '</div>';
}

function overviewStats(s, settings) {
  const by = s.today_by_source || {};
  const firstRun = !!settings.first_run_pending;
  const nextCrawl = settings.next_daily_crawl_at || '';
  return '<div class="ov-stat"><span class="ov-label">今日新增</span>'
    + '<span class="ov-value">' + fmtCount(s.today_new || 0) + '</span>'
    + '<span class="ov-sub">中纪检 ' + (by.ccdi || 0) + ' · 校纪检 ' + (by.bit || 0) + ' · 党办规范 ' + (by.dzb || 0) + '</span></div>'
    + '<div class="ov-stat"><span class="ov-label">文档总数</span>'
    + '<span class="ov-value">' + fmtCount(s.total_docs || 0) + '</span>'
    + '<span class="ov-sub">中纪检 ' + (s.count_ccdi || 0) + ' · 校纪检 ' + (s.count_bit || 0) + ' · 党办规范 ' + (s.count_dzb || 0) + '</span></div>'
    + '<div class="ov-stat"><span class="ov-label">执行方式</span>'
    + '<span class="ov-value" style="font-size:20px">' + (firstRun ? '首次执行' : '日常执行') + '</span>'
    + '<span class="ov-sub">' + (settings.scheduler_enabled === false ? '定时任务未启用' : '定时任务已启用') + '</span></div>'
    + '<div class="ov-stat"><span class="ov-label">下一次爬取</span>'
    + '<span class="ov-value" style="font-size:20px">' + esc(nextCrawl ? fmtTime(nextCrawl) : '未配置') + '</span>'
    + '<span class="ov-sub">任务模式：' + (TASK_MODE_LABELS[uiTaskMode] || '爬取并自动上传') + '</span></div>';
}

function stageState(s, settings) {
  const pr = s.progress || {};
  const srcs = ['ccdi', 'bit', 'dzb'];
  const percent = (p) => Number(p && p.percent || 0);
  const crawlPct = Math.round(srcs.reduce((acc, k) => acc + percent(pr[k]), 0) / srcs.length);
  const crawlRunning = srcs.some(k => (pr[k] || {}).status === 'running');
  const crawlError = srcs.some(k => (pr[k] || {}).status === 'error');
  const crawlStarted = srcs.some(k => (pr[k] || {}).last_crawl_new_count !== undefined || (pr[k] || {}).current);
  const crawlStatus = crawlRunning ? 'running' : (crawlError ? 'error' : (crawlStarted ? 'done' : 'pending'));
  const vi = (settings.version_index_status || {}).sources || {};
  const ready = srcs.filter(k => (vi[k] || {}).ready).length;
  const idxError = srcs.some(k => !!((vi[k] || {}).error));
  const idxStatus = settings.index_building ? 'running' : (idxError ? 'error' : (ready === srcs.length ? 'done' : (ready ? 'running' : 'pending')));
  const idxPct = Math.round(100 * ready / srcs.length);
  let upTotal = 0;
  let upDone = 0;
  srcs.forEach(k => {
    const row = (s.upload_stats || {})[k] || {};
    upTotal += Number(row.total || 0);
    upDone += Number(row.uploaded || 0);
  });
  const upPct = upTotal > 0 ? Math.round(100 * upDone / upTotal) : 0;
  const upRunning = (pr.upload || {}).status === 'running' || !!settings.migration_running;
  const upError = (pr.upload || {}).status === 'error';
  const upStatus = upRunning ? 'running' : (upError ? 'error' : (upTotal && upDone >= upTotal ? 'done' : (upDone ? 'running' : 'pending')));
  return [
    {key: 'crawl', label: '爬取', pct: crawlPct, status: crawlStatus,
     meta: (crawlRunning ? '运行中' : (crawlError ? '异常' : (crawlStatus === 'done' ? '已完成' : '待开始'))) + ' · ' + crawlPct + '%'},
    {key: 'index', label: '索引', pct: idxPct, status: idxStatus,
     meta: ready + '/' + srcs.length + ' 已建立'},
    {key: 'upload', label: '上传', pct: upPct, status: upStatus,
     meta: upDone + ' / ' + upTotal + ' 已上传'},
  ];
}

let stageSnapshot = [];

function renderStageNodes(stages) {
  stageSnapshot = stages;
  const el = document.getElementById('stage_nodes');
  if (!el) return;
  el.innerHTML = stages.map((stage, idx) => {
    const icon = stage.status === 'done' ? '✓' : (stage.status === 'error' ? '!' : String(idx + 1));
    return '<button type="button" class="stage-node ' + stage.status
      + (activeStage === stage.key ? ' active' : '') + '" data-stage="' + stage.key
      + '" onclick="setStage(this.dataset.stage)">'
      + '<span class="stage-dot">' + icon + '</span>'
      + '<span class="stage-text"><span class="stage-name">' + stage.label + '</span>'
      + '<span class="stage-meta">' + esc(stage.meta) + '</span></span></button>';
  }).join('');
  const active = stages.find(x => x.key === activeStage) || stages[0];
  const bar = document.getElementById('stage_bar');
  if (bar && active) bar.style.width = active.pct + '%';
}

function setStage(name) {
  activeStage = name;
  document.querySelectorAll('.stage-detail').forEach(el => {
    el.style.display = (el.getAttribute('data-stage') === name) ? 'block' : 'none';
  });
  document.querySelectorAll('.stage-node').forEach(btn => {
    btn.classList.toggle('active', btn.getAttribute('data-stage') === name);
  });
  const active = stageSnapshot.find(x => x.key === name);
  const bar = document.getElementById('stage_bar');
  if (bar && active) bar.style.width = active.pct + '%';
}

function bitPagesPanel(p) {
  const rows = p.pages || [];
  if (!rows.length) {
    return '<div class="card-head"><h2>校纪检 · 分页进度</h2></div>'
      + '<div class="muted">还没有校纪检分页数据；执行一次校纪检爬取后会按网页页码显示。</div>';
  }
  const done = rows.filter(r => r.status === 'done').length;
  const current = Number(p.current_page || 0);
  const statusText = {pending: '待爬', running: '爬取中', done: '完成', partial: '部分完成'};
  let html = '<div class="card-head"><h2>校纪检 · 分页进度</h2>'
    + '<span class="muted">完成 ' + done + '/' + rows.length + ' 页'
    + (current ? ' · 当前第 ' + current + ' 页' : '') + '</span></div>'
    + '<div class="cat-scroll"><table class="cat-table page-table"><thead><tr>'
    + '<th style="width:14%">页码</th><th style="width:26%">已爬 / 该页总数</th>'
    + '<th style="width:15%">状态</th><th>重试安排</th></tr></thead><tbody>';
  rows.forEach(r => {
    const st = statusText[r.status] ? r.status : 'pending';
    const pct = r.total ? Math.min(100, Math.round(100 * r.crawled / r.total)) : 0;
    html += '<tr class="' + (r.page === current ? 'current' : '') + '">'
      + '<td class="page-no">第 ' + r.page + ' 页</td>'
      + '<td><span class="num">' + r.crawled + ' / ' + r.total + '</span>'
      + '<div class="progress-mini"><span style="width:' + pct + '%"></span></div></td>'
      + '<td class="page-status"><span class="tag tag-cat-' + st + '">' + statusText[st] + '</span></td>'
      + '<td>' + (r.retry ? '<span class="tag tag-retry">' + r.retry + ' 条待重试</span>' : '<span class="muted">—</span>') + '</td></tr>';
  });
  html += '</tbody></table></div>';
  return html;
}

function dzbCategoriesPanel(p) {
  const rows = p.categories || [];
  if (!rows.length) {
    return '<div class="card-head"><h2>党办规范 · 文件种类进度</h2></div>'
      + '<div class="muted">还没有党办规范分类数据；执行一次党办规范爬取后显示。</div>';
  }
  const done = rows.filter(r => r.status === 'done').length;
  const current = p.current_category || '';
  const statusText = {pending: '待爬', running: '爬取中', done: '完成', partial: '部分完成'};
  let html = '<div class="card-head"><h2>党办规范 · 文件种类进度</h2>'
    + '<span class="muted">完成 ' + done + '/' + rows.length + ' 类'
    + (current ? ' · 当前：' + esc(current) : '') + '</span></div>'
    + '<div class="cat-scroll"><table class="cat-table"><thead><tr>'
    + '<th style="width:26%">文件种类</th><th style="width:26%">已爬 / 共</th>'
    + '<th style="width:16%">状态</th><th>重试安排</th></tr></thead><tbody>';
  rows.forEach(r => {
    const st = statusText[r.status] ? r.status : 'pending';
    const pct = r.total ? Math.min(100, Math.round(100 * r.crawled / r.total)) : 0;
    html += '<tr class="' + (r.name === current ? 'current' : '') + '">'
      + '<td class="cat-main">' + esc(r.name) + '</td>'
      + '<td><span class="num">' + r.crawled + ' / ' + r.total + '</span>'
      + '<div class="progress-mini"><span style="width:' + pct + '%"></span></div></td>'
      + '<td><span class="tag tag-cat-' + st + '">' + statusText[st] + '</span></td>'
      + '<td>' + (r.retry ? '<span class="tag tag-retry">' + r.retry + ' 条待重试</span>' : '<span class="muted">—</span>') + '</td></tr>';
  });
  html += '</tbody></table></div>';
  return html;
}

function renderOverview(s, settings, firstRun, schedulerOff, ccdiExtra) {
  const statsEl = document.getElementById('overview_stats');
  if (statsEl) statsEl.innerHTML = overviewStats(s, settings);
  const srcs = [['ccdi', '中纪检'], ['bit', '校纪检'], ['dzb', '党办规范']];
  const grid = document.getElementById('summary');
  if (grid) {
    grid.innerHTML = srcs.map(([key, title]) =>
      sourceCard(key, title, s.progress[key] || {}, s, settings, (s.today_by_source || {})[key] || 0)
    ).join('');
  }
  const ccdiCard = document.getElementById('crawl_card_ccdi');
  if (ccdiCard) {
    ccdiCard.innerHTML = progressCard('中纪检', s.progress.ccdi, s.last_crawl_time.ccdi, s.last_upload_time.ccdi, ccdiExtra);
  }
  const bitCard = document.getElementById('crawl_card_bit');
  if (bitCard) {
    bitCard.innerHTML = progressCard('校纪检', s.progress.bit, s.last_crawl_time.bit, s.last_upload_time.bit);
  }
  const dzbCard = document.getElementById('crawl_card_dzb');
  if (dzbCard) {
    dzbCard.innerHTML = progressCard('党办规范', s.progress.dzb, s.last_crawl_time.dzb, s.last_upload_time.dzb);
  }
  const bitPanel = document.getElementById('bit_pages_card');
  if (bitPanel) bitPanel.innerHTML = bitPagesPanel(s.progress.bit || {});
  const dzbPanel = document.getElementById('dzb_categories_card');
  if (dzbPanel) dzbPanel.innerHTML = dzbCategoriesPanel(s.progress.dzb || {});
  renderStageNodes(stageState(s, settings));
}

let replacementOpenKeys = new Set();
let replacementInitialized = false;

function rememberReplacementOpen(node) {
  if (!node || !node.dataset || !node.dataset.fkey) return;
  if (node.open) replacementOpenKeys.add(node.dataset.fkey);
  else replacementOpenKeys.delete(node.dataset.fkey);
}

const BACKUP_STATUS_LABELS = {
  pending: '待迁移', running: '准备中', uploading: '上传中',
  parsing: '解析中', done: '完成', error: '失败', stopped: '已停止',
};
let backupRunningState = false;

function backupRootValue() {
  const el = document.getElementById('backup_root');
  return el ? el.value.trim() : '';
}

function setBackupMessage(text, isError) {
  const el = document.getElementById('backup_msg');
  if (!el) return;
  el.textContent = text || '—';
  el.style.color = isError ? '#b93c3c' : '';
  el.style.background = isError ? '#fff7f7' : '';
  el.style.borderColor = isError ? '#f0cccc' : '';
}

function backupDirRows(dirs) {
  if (!dirs || !dirs.length) {
    return '<div class="muted">还没有扫描结果。</div>';
  }
  return '<div class="backup-dirs-wrap"><table class="backup-table"><thead><tr>'
    + '<th style="width:24%">目录</th><th style="width:20%">知识库</th>'
    + '<th style="width:8%">来源</th><th style="width:7%">文件</th>'
    + '<th style="width:13%">上传 / 跳过</th><th style="width:7%">解析</th>'
    + '<th style="width:6%">失败</th><th>状态</th></tr></thead><tbody>'
    + dirs.map(item => {
      const status = item.status || 'pending';
      const label = BACKUP_STATUS_LABELS[status] || status;
      const source = item.source ? (SOURCE_LABELS[item.source] || item.source) : '新建库';
      return '<tr class="' + (status === 'running' || status === 'uploading' || status === 'parsing' ? 'running' : (status === 'error' ? 'error' : '')) + '">'
        + '<td><div class="b-path">' + esc(item.rel_path) + '</div>'
        + '<div class="b-sub">' + esc(item.second || '') + '</div></td>'
        + '<td>' + esc(item.dataset_name || '—') + '</td>'
        + '<td>' + esc(source) + '</td>'
        + '<td>' + esc(item.total || 0) + '</td>'
        + '<td>' + esc(item.uploaded || 0) + ' / ' + esc(item.skipped || 0) + '</td>'
        + '<td>' + esc(item.parsed || 0) + '</td>'
        + '<td>' + esc(item.failed || 0) + '</td>'
        + '<td><span class="tag ' + (status === 'done' ? 'tag-yes' : (status === 'error' ? 'tag-no' : 'tag-time')) + '">'
        + esc(label) + '</span>'
        + (item.message ? '<div class="b-sub">' + esc(item.message) + '</div>' : '')
        + '</td></tr>';
    }).join('')
    + '</tbody></table></div>';
}

function renderBackup(status) {
  if (!status) return;
  backupRunningState = !!status.running;
  const running = !!status.running;
  const scanBtn = document.getElementById('backup_scan_btn');
  const startBtn = document.getElementById('backup_start_btn');
  const stopBtn = document.getElementById('backup_stop_btn');
  if (scanBtn) scanBtn.disabled = running;
  if (startBtn) startBtn.disabled = running;
  if (stopBtn) stopBtn.disabled = !running;

  const totalDirs = Number(status.total_dirs || 0);
  const doneDirs = Number(status.done_dirs || 0);
  const pct = totalDirs > 0 ? Math.min(100, Math.round(100 * doneDirs / totalDirs)) : 0;
  const overall = document.getElementById('backup_overall');
  if (overall) {
    overall.innerHTML = '<span class="pill ' + (running ? 'running' : (status.error ? 'failed' : 'done')) + '">'
      + (running ? '备份迁移中' : (status.error ? '异常' : '空闲')) + '</span>'
      + '<span class="pill pending">目录 ' + doneDirs + ' / ' + totalDirs + '</span>'
      + '<span class="pill pending">文件 ' + esc(status.total_files || 0) + '</span>'
      + '<span class="pill running">已上传 ' + esc(status.uploaded || 0) + '</span>'
      + '<span class="pill pending">跳过 ' + esc(status.skipped || 0) + '</span>'
      + '<span class="pill done">解析完成 ' + esc(status.parsed || 0) + '</span>'
      + '<span class="pill ' + (Number(status.active_parsing || 0) > 0 ? 'pending' : 'done') + '">解析中 '
      + esc(status.active_parsing || 0) + ' / ' + esc(status.max_parsing || 30) + '</span>'
      + '<span class="pill ' + (Number(status.failed || 0) > 0 ? 'failed' : 'done') + '">失败 '
      + esc(status.failed || 0) + '</span>';
  }
  const bar = document.querySelector('#backup_bar > span');
  if (bar) bar.style.width = pct + '%';
  if (status.message) setBackupMessage(status.message, !!status.error);

  const el = document.getElementById('backup_dirs');
  if (el) {
    const dirs = status.dirs || [];
    const sig = JSON.stringify(dirs);
    if (el.dataset.sig !== sig) {
      el.dataset.sig = sig;
      const oldWrap = el.querySelector('.backup-dirs-wrap');
      const scrollTop = oldWrap ? oldWrap.scrollTop : 0;
      el.innerHTML = backupDirRows(dirs);
      const newWrap = el.querySelector('.backup-dirs-wrap');
      if (newWrap && scrollTop) newWrap.scrollTop = scrollTop;
    }
  }
}

async function scanBackup() {
  const root = backupRootValue();
  if (!root) {
    setBackupMessage('请先填写服务器上的文件夹路径', true);
    return;
  }
  try { localStorage.setItem('backup_root', root); } catch (e) { /* ignore */ }
  setBackupMessage('正在扫描目录…', false);
  const r = await api('/api/backup/scan', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ root }),
  });
  if (!r.ok) {
    setBackupMessage('扫描失败：' + (r.data.error || r.status), true);
    return;
  }
  renderBackup({
    running: false, error: '', root: r.data.root,
    total_dirs: r.data.total_dirs, done_dirs: 0,
    total_files: r.data.total_files,
    uploaded: 0, skipped: 0, parsed: 0, failed: 0, active_parsing: 0,
    max_parsing: 30, dirs: r.data.dirs,
    message: '扫描完成：' + r.data.total_dirs + ' 个三级目录、' + r.data.total_files + ' 个文件，按文件数从少到多排列',
  });
}

async function startBackup() {
  const root = backupRootValue();
  if (!root) {
    setBackupMessage('请先填写服务器上的文件夹路径', true);
    return;
  }
  try { localStorage.setItem('backup_root', root); } catch (e) { /* ignore */ }
  setBackupMessage('正在启动备份迁移…', false);
  const r = await api('/api/backup/start', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ root }),
  });
  if (!r.ok) {
    setBackupMessage('启动失败：' + (r.data.error || r.status), true);
    return;
  }
  renderBackup(r.data);
  toast('备份迁移已启动（独立任务）', 'success');
  await refresh();
}

async function stopBackup() {
  const r = await api('/api/backup/stop', { method: 'POST' });
  if (!r.ok) {
    setBackupMessage('停止失败：' + (r.data.error || r.status), true);
    return;
  }
  renderBackup(r.data);
  toast('已请求停止备份迁移', 'info');
  await refresh();
}

async function repairLocalPaths() {
  const el = document.getElementById('repair_result');
  const dzbRoot = (document.getElementById('repair_dzb_root')?.value || '').trim();
  if (el) el.textContent = '正在扫描并修复本地路径…';
  const r = await api('/api/repair_paths', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ dzb_root: dzbRoot }),
  });
  if (!r.ok) {
    if (el) el.textContent = '修复失败：' + (r.data.error || r.status);
    return;
  }
  const bySource = r.data.by_source || {};
  const parts = Object.keys(bySource)
    .filter(k => Number(bySource[k]) > 0)
    .map(k => (SOURCE_LABELS[k] || k) + ' ' + bySource[k]);
  const message = '修复 ' + (r.data.repaired || 0) + ' 个文件'
    + (parts.length ? '（' + parts.join('、') + '）' : '')
    + (r.data.unresolved_count ? '；仍有 ' + r.data.unresolved_count + ' 个未定位' : '');
  if (el) el.textContent = message;
  toast(message, r.data.unresolved_count ? 'warning' : 'success');
  await refreshAgentStatus();
  await loadFiles();
  await refresh();
}

function renderReplacementRecords(families) {
  const el = document.getElementById('replacement_records');
  if (!el) return;
  const list = (families || []).filter(f => (f.versions || []).length > 1);
  if (!list.length) {
    el.dataset.sig = '';
    el.innerHTML = '<div class="muted">暂无多版本替换记录。同一标题出现新版本并上传后，这里会显示新版本和已被替换的旧版本。</div>';
    return;
  }
  if (!replacementInitialized) {
    const firstKey = String(list[0].version_family_key || list[0].title || '');
    if (firstKey) replacementOpenKeys.add(firstKey);
    replacementInitialized = true;
  }
  const signature = list.map(f => {
    const key = String(f.version_family_key || f.title || '');
    const versions = (f.versions || []).map(v => [
      v.version_id, v.title || '', v.publish_date || '',
      v.superseded_deleted_at || '', v.is_latest ? 1 : 0,
    ].join('~')).join(',');
    return key + ':' + (f.title || '') + ':' + versions;
  }).join(';');
  if (el.dataset.sig === signature) return;
  el.dataset.sig = signature;
  el.innerHTML = list.map(family => {
    const versions = family.versions || [];
    const fkey = String(family.version_family_key || family.title || '');
    const rows = versions.map(v => {
      const deleted = v.superseded_deleted_at
        ? ' <span class="tag tag-no">已从库删除</span>' : '';
      return '<div class="version-row' + (v.is_latest ? ' latest' : '') + '">'
        + '<div><span class="tag tag-time">' + esc(v.link_suffix || '—') + '</span></div>'
        + '<div>' + esc(displayTitle(v.title || family.title)) + deleted + '</div>'
        + '<div title="' + esc(v.location || '') + '">'
        + esc(v.location ? shortUrl(v.location) : '—') + '</div>'
        + '<div>' + esc(v.publish_date || '日期未知')
        + (v.is_latest ? ' <span class="tag badge-latest">最新</span>' : '')
        + '</div></div>';
    }).join('');
    return '<details class="version-family" data-fkey="' + esc(fkey) + '"'
      + (replacementOpenKeys.has(fkey) ? ' open' : '')
      + ' ontoggle="rememberReplacementOpen(this)">'
      + '<summary><b>' + esc(displayTitle(family.title || '')) + '</b>'
      + sourceTag(family.source)
      + '<span class="muted">共 ' + versions.length + ' 个版本</span></summary>'
      + '<div class="version-row version-head"><div>链接后缀</div><div>标题</div>'
      + '<div>位置</div><div>发布日期</div></div>'
      + rows + '</details>';
  }).join('');
}

function progressCard(title, p, lastCrawl, lastUpload, extra) {
  const sourceKey = title === '中纪检' ? 'ccdi' : (title === '校纪检' ? 'bit' : (title === '党办规范' ? 'dzb' : 'all'));
  const variant = title === '中纪检' ? ' progress-ccdi' : (title === '校纪检' ? ' progress-bit' : (title === '党办规范' ? ' progress-dzb' : ''));
  const running = p.status === 'running';
  const total = p.total || 0;
  const hasTotal = total > 0;
  const num = hasTotal
    ? (p.current + ' / ' + total + ' 条')
    : ('已处理 ' + p.current + ' 条');
  const bar = hasTotal
    ? '<div class="bar"><span style="width:' + p.percent + '%"></span></div>'
    : (running
        ? '<div class="bar indeterminate"><span></span></div>'
        : '<div class="bar"></div>');
  const stopBtn = running
    ? '<button class="icon-btn danger pc-stop" onclick="stopSource()" title="终止本任务">■</button>'
    : '';
  const note = p.note ? '<div class="note">' + esc(p.note) + '</div>' : '';
  const errorAction = p.status === 'error' && uiTaskMode !== 'upload_only'
    ? '<div class="error-actions">'
      + '<button class="btn btn-sm btn-primary" data-src="' + sourceKey + '"'
      + ' onclick="retrySource(this.dataset.src)">重试该来源</button>'
      + '</div>'
    : '';
  // 本轮活动量：即使序号暂时不动（比如在扫描已爬过的分类），也能看出程序在推进
  const scanned = p.scanned || 0;
  const loaded = p.loaded || 0;
  const activity = scanned > 0
    ? '<div class="pc-msg">本轮已扫描 ' + scanned + ' 条 · 打开详情页 ' + loaded
      + ' 个 · 新增 ' + (p.new_count || 0) + ' 个</div>'
    : '';
  // 当前正在访问的网址 + HTTP 状态码，并附上「上一个页面」（被拦时能看到是从哪一页跳过去的）
  let visit = '';
  if (p.last_url) {
    visit = '<div class="pc-msg url-line" title="' + esc(p.last_url) + '">'
      + ((p.pending && running) ? '<span class="tag running">请求中</span> ' : httpTag(p.last_status))
      + esc(shortUrl(p.last_url)) + '</div>';
    if (p.prev_url) {
      visit += '<div class="pc-msg url-line prev" title="' + esc(p.prev_url) + '">'
        + '上一个页面 ' + httpTag(p.prev_status) + esc(shortUrl(p.prev_url)) + '</div>';
    }
  }
  return '<div class="card progress-card' + variant + (p.status === 'error' ? ' is-error' : '') + '">'
    + stopBtn
    + '<div class="pc-title">' + esc(title) + '</div>'
    + '<span class="tag ' + p.status + '">'
    + ({running: '运行中', idle: '空闲', error: '异常中断'}[p.status] || p.status) + '</span>'
    + '<div class="pc-num">' + num + '</div>'
    + bar
    + (/^(完成，本次新增 0 个（目录总数仍为|无更新（|爬取任务空闲；日期补录进度见学科智能体卡片)/.test(p.message || '')
        ? '<div class="pc-msg"><span class="tag tag-noupdate">无更新</span></div>'
        : '<div class="pc-msg">' + esc(p.message || '') + '</div>')
    + activity
    + visit
    + note
    + errorAction
    + (extra || '')
    + '<div class="stat-row" style="margin-top:10px">'
    + timeTag('上次爬取', lastCrawl)
    + timeTag('上次上传', lastUpload)
    + '</div>'
    + '</div>';
}

// 中纪检子分类进度：整行可折叠表格（共 x 条 / 已爬 y 条、状态、跳过原因与重试时间）
function categoryPanel(s) {
  const rows = s.categories_ccdi || [];
  if (!rows.length) return '';
  const statusText = { pending: '待爬', running: '爬取中', done: '完成', skipped: '跳过', interrupted: '已中断', partial: '部分完成' };
  const reasons = {
    error_page: '站点限流',
    empty: '未取到列表',
    nav_error: '页面打开失败',
    page_nav_error: '翻页中断',
    verification: '人机验证',
    verification_timeout: '验证超时',
  };
  const done = rows.filter(r => r.status === 'done').length;
  const skipped = rows.filter(r => r.status === 'skipped' || r.status === 'interrupted').length;
  const current = s.current_category || '';
  const retryAt = s.skipped_retry_at ? fmtTime(s.skipped_retry_at) : '';
  let html = '<div class="card"><details class="cat-panel" open>'
    + '<summary><span class="cat-summary-title">中纪检 · 子分类进度</span>'
    + '<span class="cat-summary-meta">'
    + (current ? '当前：' + esc(current) + ' · ' : '')
    + '完成 ' + done + '/' + rows.length
    + (skipped ? ' · 跳过 ' + skipped : '')
    + '</span></summary>'
    + '<div class="cat-scroll"><table class="cat-table"><thead><tr>'
    + '<th style="width:19%">一级分类</th><th style="width:23%">二级分类</th>'
    + '<th style="width:20%">已爬 / 共</th><th style="width:14%">状态</th><th>重试安排</th></tr></thead><tbody>';
  const mainSpans = rows.map(() => 0);
  // 同一一级分类的行必须连续才能用 rowspan 合并；把「其他」等行并回各自主分类下方
  const displayRows = [];
  const seenMain = new Set();
  rows.forEach(r => {
    if (seenMain.has(r.main)) return;
    seenMain.add(r.main);
    rows.filter(x => x.main === r.main).forEach(x => displayRows.push(x));
  });
  let groupStart = 0;
  for (let i = 1; i < displayRows.length; i += 1) {
    if (displayRows[i].main !== displayRows[groupStart].main) {
      mainSpans[groupStart] = i - groupStart;
      groupStart = i;
    }
  }
  mainSpans[groupStart] = displayRows.length - groupStart;
  displayRows.forEach((r, idx) => {
    const st = statusText[r.status] ? r.status : 'pending';
    const total = (r.total == null || r.total === '') ? '—' : (r.total_estimated ? '~' + r.total : r.total);
    const reason = reasons[r.reason] || r.reason || '';
    const statusLabel = (st === 'skipped' && reason) ? '跳过·' + reason : statusText[st];
    let retry = '<span class="muted">—</span>';
    if (st === 'skipped' || st === 'interrupted') {
      if (retryAt) {
        retry = '<span class="tag tag-retry">已安排重试 · ' + esc(retryAt) + '</span>';
      } else if (s.progress.ccdi && s.progress.ccdi.status === 'running') {
        retry = '<span class="tag tag-retry-pending">爬取结束后安排重试</span>';
      } else {
        retry = '<span class="tag tag-no-retry">未安排重试</span>';
      }
    }
    html += '<tr class="' + (r.name === current ? 'current' : '') + '">'
      + (mainSpans[idx]
        ? '<td rowspan="' + mainSpans[idx] + '" class="cat-main">' + esc(r.main || '—') + '</td>'
        : '')
      + '<td class="cat-sub' + (r.sub ? '' : ' cat-sub-empty') + '">' + esc(r.sub || '—') + '</td>'
      + '<td><span class="num">' + esc(r.crawled) + ' / ' + esc(total) + '</span>'
      + '<div class="progress-mini"><span style="width:' + (r.total ? Math.min(100, Math.round(100 * r.crawled / r.total)) : 0) + '%"></span></div></td>'
      + '<td><span class="tag tag-cat-' + st + '">' + esc(statusLabel) + '</span></td>'
      + '<td>' + retry + '</td></tr>';
  });
  html += '</tbody></table></div></details></div>';
  return html;
}

function renderUploadProgress(p, running, uploadSig) {
  const box = document.getElementById('top_upload_progress');
  const barWrap = document.getElementById('top_upload_bar_wrap');
  const bar = document.getElementById('top_upload_bar');
  const text = document.getElementById('top_upload_text');
  if (!box) return;

  const clearTimer = () => {
    if (uploadHideTimer) { clearTimeout(uploadHideTimer); uploadHideTimer = null; }
  };
  const startHide = () => {
    clearTimer();
    uploadHideTimer = setTimeout(() => {
      box.style.display = 'none';
      uploadHideTimer = null;
    }, 10000);
  };

  if (running) {
    clearTimer();
    box.style.display = 'block';
    barWrap.style.display = 'block';
    const total = p.total || 0;
    const cur = p.current || 0;
    const pct = total > 0 ? Math.min(100, Math.round(100 * cur / total)) : 0;
    bar.style.width = pct + '%';
    text.textContent = p.message || ('上传中 ' + cur + '/' + (total || '—'));
    uploadSessionActive = true;
    lastUploadSig = uploadSig;
    return;
  }

  // 上传已结束：本轮看到过运行状态，或上传时间戳发生变化（上传在两轮轮询之间完成）
  const finishedBySig =
    lastUploadSig !== null && uploadSig !== null && uploadSig !== lastUploadSig;
  lastUploadSig = uploadSig;
  if (uploadSessionActive || finishedBySig) {
    uploadSessionActive = false;
    box.style.display = 'block';
    barWrap.style.display = 'none';
    bar.style.width = '100%';
    text.textContent = p.message || '上传完成';
    startHide();
  }
}

function renderAlerts(alerts) {
  const el = document.getElementById('alerts');
  if (!el) return;
  if (!alerts || alerts.length === 0) {
    el.innerHTML = '';
    return;
  }
  const order = { error: 0, warning: 1, info: 2 };
  const rows = alerts.slice().sort(
    (a, b) => (order[a.level] ?? 9) - (order[b.level] ?? 9)
  );
  const errors = rows.filter(a => a.level === 'error').length;
  const warns = rows.filter(a => a.level === 'warning').length;
  const meta = {
    error: ['严重错误', '✕'],
    warning: ['警告', '!'],
    info: ['提示', 'i'],
  };
  el.innerHTML = '<div class="alert-summary">'
    + '<span class="as-title">通知中心</span>'
    + '<span class="as-count">共 ' + rows.length + ' 条'
    + (errors ? ' · <b class="as-error">' + errors + ' 个错误</b>' : '')
    + (warns ? ' · <b class="as-warn">' + warns + ' 个警告</b>' : '')
    + '</span></div>'
    + rows.map(a => {
      const level = meta[a.level] ? a.level : 'warning';
      return '<div class="alert alert-' + level + '" data-alert-key="' + esc(a.key) + '">'
        + '<span class="alert-ico">' + meta[level][1] + '</span>'
        + '<div class="alert-body">'
        + '<div class="alert-head"><b>' + meta[level][0] + '</b>'
        + (a.time ? '<span class="alert-time">' + esc(fmtTime(a.time)) + '</span>' : '')
        + '</div>'
        + '<div class="alert-msg">' + esc(a.message) + '</div>'
        + '</div>'
        + '<button class="alert-close" onclick="dismissAlert(this)" title="关闭">×</button>'
        + '</div>';
    }).join('');
}

async function dismissAlert(btn) {
  const box = btn.closest('[data-alert-key]');
  const key = box ? box.getAttribute('data-alert-key') : '';
  btn.disabled = true;
  await api('/api/clear_alert', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ key: key }),
  });
  if (box) box.remove();
}

const SOURCE_LABELS = { ccdi: '中纪检', bit: '校纪检', dzb: '党办规范' };

function sourceTag(src) {
  const label = SOURCE_LABELS[src] || (src || '—');
  const cls = src === 'ccdi' ? 'tag-src-ccdi' : (src === 'bit' ? 'tag-src-bit' : (src === 'dzb' ? 'tag-src-dzb' : 'tag-no'));
  return '<span class="tag ' + cls + '">' + esc(label) + '</span>';
}

function updateSortArrows() {
  for (const key of ['source', 'title', 'category_path', 'crawled_at', 'uploaded']) {
    const arrow = document.getElementById('arrow_' + key);
    if (!arrow) continue;
    const th = arrow.closest('th');
    if (filesSort === key) {
      arrow.textContent = (filesDir === 'asc') ? ' ▲' : ' ▼';
      if (th) th.classList.add('active');
    } else {
      arrow.textContent = ' ↕';
      if (th) th.classList.remove('active');
    }
  }
}

function renderFiles(data) {
  filesPages = data.pages || 1;
  filesPage = data.page || 1;
  const tbody = document.getElementById('files');
  if (!data.files || data.files.length === 0) {
    tbody.innerHTML = '<tr><td colspan="5">暂无数据</td></tr>';
  } else {
    tbody.innerHTML = data.files.map(f => '<tr>'
      + '<td>' + sourceTag(f.source) + '</td>'
      + '<td>' + esc(displayTitle(f.title))
      + (f.version_count > 1
          ? ' <span class="tag ' + (f.is_latest ? 'badge-latest' : 'tag-no') + '">'
            + f.version_count + ' 个版本' + (f.is_latest ? ' · 最新' : ' · 历史') + '</span>'
          : '')
      + (f.date_source === 'filename'
          ? ' <span class="tag tag-no">文件名补日期</span>' : '')
      + '</td>'
      + '<td>' + (f.category_path ? '<span class="tag tag-cat">' + esc(f.category_path) + '</span>' : '') + '</td>'
      + '<td>' + esc(f.crawled_at ? fmtTime(f.crawled_at) : '') + '</td>'
      + '<td>' + (f.uploaded_at
          ? '<span class="tag tag-yes">是</span>'
          : '<span class="tag tag-no">否</span>') + '</td>'
      + '</tr>').join('');
  }
  document.getElementById('files_page_info').textContent =
    '第 ' + filesPage + ' / ' + filesPages + ' 页 · 共 ' + (data.total || 0) + ' 条';
  document.getElementById('files_prev').disabled = filesPage <= 1;
  document.getElementById('files_next').disabled = filesPage >= filesPages;
  renderPager();
  updateSortArrows();
  renderVersionFamilies(data.multi_versions || []);
  renderReplacementRecords(data.multi_versions || []);
}

function renderVersionFamilies(families) {
  allVersionFamilies = families || [];
  renderVersionFamilyPage();
}

function filteredVersionFamilies() {
  const query = versionQuery.trim().toLowerCase();
  return allVersionFamilies.filter(family => {
    if (versionSource !== 'all' && family.source !== versionSource) return false;
    if (!query) return true;
    const versions = family.versions || [];
    const haystack = [
      family.title || '',
      ...versions.flatMap(v => [v.title || '', v.link_suffix || '', v.location || ''])
    ].join(' ').toLowerCase();
    return haystack.includes(query);
  });
}

function renderVersionFamilyPage() {
  const el = document.getElementById('version_families');
  if (!el) return;
  const families = filteredVersionFamilies();
  const pages = Math.max(1, Math.ceil(families.length / versionPageSize));
  versionPage = Math.min(Math.max(1, versionPage), pages);
  const start = (versionPage - 1) * versionPageSize;
  const pageRows = families.slice(start, start + versionPageSize);
  if (!families.length) {
    el.innerHTML = '<div class="muted">当前没有多版本文档。</div>';
  } else {
    el.innerHTML = '<div class="muted" style="margin-bottom:6px">共 ' + families.length
      + ' 个标题族；展开可查看全部本地版本、链接后缀和位置。</div>'
      + pageRows.map((family, idx) => {
      const versions = family.versions || [];
      return '<details class="version-family"' + (versionPage === 1 && idx === 0 ? ' open' : '') + '>'
        + '<summary><b>' + esc(displayTitle(family.title)) + '</b>'
        + sourceTag(family.source)
        + '<span class="tag badge-latest">最新版本</span>'
        + '<span class="muted">共 ' + versions.length + ' 个版本</span></summary>'
        + '<div class="version-row version-head"><div>链接后缀</div><div>标题</div><div>位置</div><div>发布日期</div></div>'
        + versions.map(v =>
          '<div class="version-row' + (v.is_latest ? ' latest' : '') + '">'
          + '<div><span class="tag tag-time">' + esc(v.link_suffix || '—') + '</span></div>'
          + '<div>' + esc(displayTitle(v.title || '')) + '</div>'
          + '<div title="' + esc(v.location || '') + '">' + esc(v.location ? shortUrl(v.location) : '—') + '</div>'
          + '<div>' + esc(v.publish_date || '日期未知')
          + (v.date_source === 'filename'
              ? ' <span class="tag tag-no">文件名补年份</span>' : '')
          + (v.is_latest ? ' <span class="tag badge-latest">最新</span>' : '')
          + '</div></div>'
        ).join('')
        + '</details>';
      }).join('');
  }
  const pager = document.getElementById('version_pager');
  if (pager) {
    const wanted = new Set([1, pages, versionPage - 2, versionPage - 1, versionPage, versionPage + 1, versionPage + 2]);
    const nums = [...wanted].filter(n => n >= 1 && n <= pages).sort((a, b) => a - b);
    let html = '';
    let prev = 0;
    nums.forEach(n => {
      if (prev && n - prev > 1) html += '<span class="gap">…</span>';
      html += n === versionPage
        ? '<button class="active" disabled>' + n + '</button>'
        : '<button onclick="setVersionPage(' + n + ')">' + n + '</button>';
      prev = n;
    });
    pager.innerHTML = html;
  }
  const info = document.getElementById('version_page_info');
  if (info) info.textContent = '第 ' + versionPage + ' / ' + pages + ' 页 · 共 ' + families.length + ' 个标题族';
  const jump = document.getElementById('version_jump');
  if (jump) {
    jump.max = pages;
    jump.value = versionPage;
  }
  document.querySelectorAll('#version_source_tabs .tab').forEach(tab => {
    tab.classList.toggle('active', tab.dataset.source === versionSource);
  });
}

function toggleVersionsCard() {
  versionCardOpen = !versionCardOpen;
  const body = document.getElementById('version_card_body');
  const btn = document.getElementById('version_toggle_btn');
  if (body) body.style.display = versionCardOpen ? 'block' : 'none';
  if (btn) btn.textContent = versionCardOpen ? '▼' : '▶';
}

function changeVersionSearch(value) {
  versionQuery = value || '';
  versionPage = 1;
  renderVersionFamilyPage();
}

function setVersionSource(value) {
  versionSource = ['ccdi', 'bit', 'dzb'].includes(value) ? value : 'all';
  versionPage = 1;
  renderVersionFamilyPage();
}

function changeVersionPageSize(value) {
  versionPageSize = Math.max(1, parseInt(value, 10) || 10);
  versionPage = 1;
  renderVersionFamilyPage();
}

function setVersionPage(page) {
  const pages = Math.max(1, Math.ceil(filteredVersionFamilies().length / versionPageSize));
  versionPage = Math.min(Math.max(1, parseInt(page, 10) || 1), pages);
  renderVersionFamilyPage();
}

function jumpVersionPage(value) {
  setVersionPage(value);
}

// 历史记录里只显示标题本身，去掉可能带上的「子分类[12] 」/「[12] 」前缀
function displayTitle(title) {
  return String(title || '').replace(/^\\S{0,20}?\\[\\d+\\]\\s+/, '').trim() || String(title || '');
}

// 页码按钮：首页、末页、当前页 ±2，其余用省略号
function renderPager() {
  const box = document.getElementById('files_pager');
  if (!box) return;
  const pages = filesPages || 1;
  const cur = filesPage || 1;
  const wanted = new Set([1, pages, cur - 2, cur - 1, cur, cur + 1, cur + 2]);
  const nums = [...wanted].filter(n => n >= 1 && n <= pages).sort((a, b) => a - b);
  let html = '';
  let prev = 0;
  nums.forEach(n => {
    if (prev && n - prev > 1) html += '<span class="gap">…</span>';
    html += n === cur
      ? '<button class="active" disabled>' + n + '</button>'
      : '<button onclick="setFilesPage(' + n + ')">' + n + '</button>';
    prev = n;
  });
  box.innerHTML = html;
}

async function loadFiles() {
  try {
    const res = await fetch(
      '/api/files?page=' + filesPage + '&page_size=' + filesPageSize
      + '&sort=' + filesSort + '&dir=' + filesDir
    );
    renderFiles(await res.json());
  } catch (e) {
    /* 忽略瞬时错误，下一轮刷新会重试 */
  }
}

function setFilesPage(p) {
  if (p < 1 || p > filesPages) return;
  filesPage = p;
  loadFiles();
}

function setFilesPageSize(n) {
  filesPageSize = parseInt(n, 10) || 20;
  filesPage = 1;
  loadFiles();
}

function sortFilesBy(key) {
  if (filesSort === key) {
    filesDir = (filesDir === 'asc') ? 'desc' : 'asc';
  } else {
    filesSort = key;
    filesDir = 'asc';
  }
  filesPage = 1;
  loadFiles();
}

async function refresh() {
  let data;
  try {
    const res = await fetch('/api/status');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    data = await res.json();
    setConnBanner('');
  } catch (e) {
    setConnBanner('无法获取运行状态（' + (e && e.message ? e.message : '网络错误') + '），界面显示的是上一次的数据。');
    return;
  }
  try {
    const pr = (data.summary && data.summary.progress) || {};
    uiStateBusy = ['ccdi', 'bit', 'dzb', 'upload'].some(
      k => (pr[k] || {}).status === 'running'
    ) || !!(data.settings && (data.settings.migration_running || data.settings.index_building));
  } catch (e) {
    uiStateBusy = false;
  }
  try { if (data.settings) applySettings(data.settings); }
  catch (e) { console.error('applySettings 失败', e); }
  try { renderAlerts(data.alerts); }
  catch (e) { console.error('renderAlerts 失败', e); }
  const uploadRunning = data.settings ? !!data.settings.upload_running : false;
  const crawlRunning = data.settings ? !!data.settings.crawl_running : false;
  const migrationRunning = data.settings ? !!data.settings.migration_running : false;
  if (prevUploadRunning && !uploadRunning) refreshAgentStatus();
  const runningNow = uploadRunning || crawlRunning || migrationRunning;
  if (runningNow || prevRunningAny) loadFiles();
  prevUploadRunning = uploadRunning;
  prevRunningAny = runningNow;

  const s = data.summary;
  const settings = data.settings || {};
  lastSettings = settings;
  const firstRun = !!settings.first_run_pending;
  const schedulerOff = settings.scheduler_enabled === false;
  const curCat = s.current_category
    ? '<div class="pc-msg" style="margin-top:6px">当前分类：' + esc(s.current_category) + '</div>'
    : '';
  const throttleNext = settings.next_throttle_retry_at
    ? '<div class="pc-msg" style="margin-top:6px">限流自动重试：'
      + esc(fmtTime(settings.next_throttle_retry_at)) + '</div>'
    : '';

  try {
    renderOverview(s, settings, firstRun, schedulerOff, curCat + throttleNext);
  } catch (e) { console.error('renderOverview 失败', e); }

  try {
    renderAgentTaskCard(
      {
        progress: s.progress.upload,
        parse_queue: s.parse_queue || {},
        migration: s.dataset_migration || {},
        version_index: settings.version_index_status || {},
        backfill_status: s.backfill_status || {},
        date_progress: s.date_progress || {},
        maintenance_flags: settings.maintenance_flags || {}
      },
      settings.parse_settings || {},
      s
    );
  } catch (e) { console.error('renderAgentTaskCard 失败', e); }

  try { renderBackup(data.backup); }
  catch (e) { console.error('renderBackup 失败', e); }

  try {
    renderUploadProgress(
      s.progress.upload,
      uploadRunning || migrationRunning,
      JSON.stringify(s.last_upload_time || {})
    );
  } catch (e) { console.error('renderUploadProgress 失败', e); }

  const panel = document.getElementById('category_panel');
  if (panel) renderCategoryPanel(panel, categoryPanel(s));
  const rangeCard = document.getElementById('range_card');
  if (rangeCard) {
    rangeCard.innerHTML = '<div class="side-title">上次区间 / 有效编号</div>'
      + (ccdiRangeInfo(s.id_walk_ccdi) || '<div class="pc-msg">暂无记录</div>');
  }
  const failedCard = document.getElementById('failed_card');
  if (failedCard) failedCard.innerHTML = failedCardHtml(settings);
}

// 子分类面板每秒都会刷新：内容没变就不重建；要重建时保留滚动位置与折叠状态，
// 否则用户往下滑的时候会被拉回开头。
function renderCategoryPanel(panel, html) {
  const oldScroll = panel.querySelector('.cat-scroll');
  const oldTop = oldScroll ? oldScroll.scrollTop : 0;
  const oldDetails = panel.querySelector('details');
  const wasOpen = oldDetails ? oldDetails.open : true;
  if (panel.dataset.sig === html) return;
  panel.dataset.sig = html;
  panel.innerHTML = html;
  const scroll = panel.querySelector('.cat-scroll');
  if (scroll && oldTop > 0) scroll.scrollTop = oldTop;
  const details = panel.querySelector('details');
  if (details && !wasOpen) details.open = false;
}
// 任务运行中 1 秒刷新一次（进度条更跟手），空闲时 5 秒
async function refreshLoop() {
  try { await refresh(); } catch (e) { /* 忽略瞬时错误 */ }
  setTimeout(refreshLoop, (uiRunning || backupRunningState) ? 1000 : 5000);
}
refreshLoop();
try {
  const savedPanel = localStorage.getItem('dsh_panel');
  if (savedPanel && PANEL_META[savedPanel]) showPanel(savedPanel);
} catch (e) { /* 隐私模式下 localStorage 不可用 */ }
try {
  const savedBackupRoot = localStorage.getItem('backup_root');
  if (savedBackupRoot) document.getElementById('backup_root').value = savedBackupRoot;
} catch (e) { /* ignore */ }
refreshAgentStatus();
loadFiles();
setInterval(refreshAgentStatus, 30000);
</script>
</body>
</html>
"""


def create_monitor_app(controller) -> Flask:
    app = Flask(__name__)
    backup_controller = BackupMigrationController(controller)

    @app.get("/")
    def index():
        return render_template_string(
            HTML_TEMPLATE, output_dir=str(controller.output_dir)
        )

    @app.get("/api/status")
    @_safe_api("status")
    def api_status():
        state = controller.state
        # 终端里跑的单次任务会写同一个状态文件，这里先热重载以保证 UI 实时同步
        state.reload()
        snap = state.snapshot()
        docs = list(snap.get("documents", {}).values())
        today = date.today().isoformat()
        daily = snap.get("daily_new_count", {})

        def prog_percent(prog: dict) -> float:
            total = prog.get("total") or 0
            cur = prog.get("current") or 0
            if total <= 0:
                return 0.0
            return min(100.0, round(100.0 * cur / total, 1))

        progress = snap.get("progress", {})
        for key in ("ccdi", "bit", "dzb", "upload"):
            progress.setdefault(
                key, {"status": "idle", "current": 0, "total": 0, "message": ""}
            )
            progress[key]["percent"] = prog_percent(progress[key])

        # 每个来源的上传进度与今日新增（供总览卡片的三行子状态使用）
        upload_stats: dict[str, dict[str, int]] = {}
        today_by_source: dict[str, int] = {}
        for source in ("ccdi", "bit", "dzb"):
            rows = [d for d in docs if d.get("source") == source]
            uploaded = sum(1 for d in rows if d.get("uploaded_at"))
            with_doc_id = sum(
                1
                for d in rows
                if d.get("uploaded_at") and d.get("ragflow_document_id")
            )
            upload_stats[source] = {
                "total": len(rows),
                "uploaded": uploaded,
                "with_doc_id": with_doc_id,
                "pending": max(0, len(rows) - uploaded),
            }
            today_by_source[source] = sum(
                1
                for d in rows
                if str(d.get("crawled_at") or "").startswith(today)
            )

        settings = controller.get_settings()

        return jsonify(
            {
                "summary": {
                    "last_crawl_time": snap.get("last_crawl_time", {}),
                    "last_upload_time": snap.get("last_upload_time", {}),
                    "today_new": daily.get(today, 0),
                    "today_by_source": today_by_source,
                    "upload_stats": upload_stats,
                    "total_docs": len(docs),
                    "count_ccdi": sum(1 for d in docs if d.get("source") == "ccdi"),
                    "count_bit": sum(1 for d in docs if d.get("source") == "bit"),
                    "count_dzb": sum(1 for d in docs if d.get("source") == "dzb"),
                    "progress": progress,
                    # 中纪检被跳过的子分类（界面标识 + 自动重试时间）
                    "skipped_ccdi": controller.skipped_categories(),
                    "skipped_retry_at": controller.next_skipped_retry_at(),
                    "categories_ccdi": _ccdi_category_rows(snap),
                    "current_category": progress["ccdi"].get("category", ""),
                    # 中纪检上次各区间爬到哪（正向边界 / 倒爬起点与游标 / 最大有效编号）
                    "id_walk_ccdi": (snap.get("id_walk", {}) or {}).get("ccdi", {}) or {},
                    "parse_queue": snap.get("parse_queue", {}),
                    "dataset_migration": snap.get("dataset_migration", {}),
                    "backfill_status": snap.get("backfill_status", {}),
                    "date_progress": controller.date_source_stats(snap),
                    "version_index": snap.get("version_index_meta", {}),
                },
                "settings": settings,
                "alerts": state.list_alerts(),
                "backup": backup_controller.status(),
            }
        )

    @app.get("/api/files")
    @_safe_api("files")
    def api_files():
        """爬取文件列表：支持分页、按列排序。"""
        controller.state.reload()
        docs = controller.state.list_documents()
        sort_key = request.args.get("sort", "crawled_at")
        direction = "asc" if request.args.get("dir") == "asc" else "desc"
        try:
            page = max(1, int(request.args.get("page", 1)))
            page_size = max(1, min(500, int(request.args.get("page_size", 20))))
        except (TypeError, ValueError):
            page, page_size = 1, 20

        keyfuncs = {
            "source": lambda d: d.get("source") or "",
            "title": lambda d: d.get("title") or "",
            "category_path": lambda d: d.get("category_path") or "",
            "crawled_at": lambda d: d.get("crawled_at") or "",
            "uploaded": lambda d: 1 if d.get("uploaded_at") else 0,
        }
        keyfunc = keyfuncs.get(sort_key, keyfuncs["crawled_at"])
        docs.sort(key=keyfunc, reverse=(direction == "desc"))
        version_index = controller.state.snapshot().get("version_index", {})
        family_by_doc: dict[str, dict] = {}
        for family in version_index.values():
            versions = family.get("versions", []) if isinstance(family, dict) else []
            for version in versions:
                doc_key = str(version.get("document_key") or "")
                if doc_key:
                    family_by_doc[doc_key] = family

        total = len(docs)
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        start = (page - 1) * page_size
        rows = []
        for doc in docs[start : start + page_size]:
            family = family_by_doc.get(str(doc.get("doc_key") or ""), {})
            versions = family.get("versions") or []
            rows.append(
                {
                    "source": doc.get("source"),
                    "title": doc.get("title"),
                    "category_path": doc.get("category_path"),
                    "crawled_at": doc.get("crawled_at"),
                    "publish_date": doc.get("publish_date"),
                    "date_source": doc.get("date_source"),
                    "uploaded_at": doc.get("uploaded_at"),
                    "url": doc.get("url"),
                    "version_id": doc.get("version_id"),
                    "version_family_key": doc.get("version_family_key"),
                    "version_count": len(versions),
                    "is_latest": bool(
                        family.get("latest_version_id")
                        and family.get("latest_version_id") == doc.get("version_id")
                    ),
                }
            )
        return jsonify(
            {
                "total": total,
                "page": page,
                "page_size": page_size,
                "pages": pages,
                "sort": sort_key,
                "dir": direction,
                "files": rows,
                "multi_versions": controller.state.version_families(multi_only=True),
            }
        )

    @app.post("/api/settings")
    def api_settings():
        payload = request.get_json(silent=True) or {}
        try:
            settings = controller.set_settings(
                mode=payload.get("mode"),
                test_count=payload.get("test_count"),
                test_source=payload.get("test_source"),
                test_scope=payload.get("test_scope"),
                test_sources=payload.get("test_sources"),
                upload_scope=payload.get("upload_scope"),
                upload_sources=payload.get("upload_sources"),
                full_test=payload.get("full_test"),
                test_schedule_mode=payload.get("test_schedule_mode"),
                upload_mode=payload.get("upload_mode"),
                task_mode=payload.get("task_mode"),
                parallel=payload.get("parallel"),
                crawl_interval_minutes=payload.get("crawl_interval_minutes"),
                upload_interval_minutes=payload.get("upload_interval_minutes"),
                crawl_time=payload.get("crawl_time"),
                upload_time=payload.get("upload_time"),
                pdf_scale_bit=payload.get("pdf_scale_bit"),
                upload_interval_days=payload.get("upload_interval_days"),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"settings": settings})

    @app.post("/api/output_dir")
    def api_output_dir():
        payload = request.get_json(silent=True) or {}
        try:
            settings = controller.set_output_dir(payload.get("output_dir", ""))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        return jsonify({"settings": settings})

    @app.post("/api/crawl")
    def api_crawl():
        payload = request.get_json(silent=True) or {}
        sources = payload.get("sources")
        try:
            if sources is not None:
                if not isinstance(sources, list):
                    return jsonify({"error": "sources 必须是来源数组"}), 400
                cleaned = [
                    name for name in ("ccdi", "bit", "dzb") if name in sources
                ]
                if not cleaned:
                    return jsonify({"error": "请至少勾选一个要爬取的来源"}), 400
                return jsonify(controller.start_crawl(sources=cleaned))
            source = payload.get("source", "all")
            if source not in ("all", "ccdi", "bit", "dzb"):
                return jsonify({"error": "source 必须为 all/ccdi/bit/dzb"}), 400
            return jsonify(controller.start_crawl(source))
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.post("/api/repair_paths")
    def api_repair_paths():
        payload = request.get_json(silent=True) or {}
        roots: dict[str, list[str]] = {}
        dzb_root = str(payload.get("dzb_root") or "").strip()
        if dzb_root:
            roots["dzb"] = [dzb_root]
        try:
            return jsonify(controller.repair_local_paths(roots))
        except Exception as exc:  # noqa: BLE001
            logger.exception("修复本地文件路径失败")
            return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    @app.get("/api/backup")
    def api_backup_status():
        return jsonify(backup_controller.status())

    @app.post("/api/backup/scan")
    def api_backup_scan():
        payload = request.get_json(silent=True) or {}
        try:
            return jsonify(backup_controller.scan(payload.get("root")))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        except Exception as exc:  # noqa: BLE001
            logger.exception("扫描备份目录失败")
            return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    @app.post("/api/backup/start")
    def api_backup_start():
        payload = request.get_json(silent=True) or {}
        try:
            return jsonify(backup_controller.start(payload.get("root")))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        except Exception as exc:  # noqa: BLE001
            logger.exception("启动备份目录迁移失败")
            return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    @app.post("/api/backup/stop")
    def api_backup_stop():
        try:
            return jsonify(backup_controller.stop())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    @app.post("/api/upload")
    def api_upload():
        payload = request.get_json(silent=True) or {}
        sources = payload.get("sources")
        try:
            if sources is not None:
                if not isinstance(sources, list):
                    return jsonify({"error": "sources 必须是来源数组"}), 400
                cleaned = [
                    name for name in ("ccdi", "bit", "dzb") if name in sources
                ]
                if not cleaned:
                    return jsonify({"error": "请至少勾选一个要上传的来源"}), 400
                return jsonify(controller.start_upload(sources=cleaned))
            return jsonify(controller.start_upload())
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/migrate")
    def api_migrate():
        try:
            return jsonify(controller.start_dataset_migration())
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/cancel_parsing")
    def api_cancel_parsing():
        try:
            return jsonify(controller.cancel_all_parsing())
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/stop")
    @_safe_api("stop")
    def api_stop():
        return jsonify(controller.stop_all())

    @app.post("/api/retry_failed")
    @_safe_api("retry_failed")
    def api_retry_failed():
        try:
            return jsonify(controller.start_failed_retry_now())
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/pause")
    def api_pause():
        return jsonify(controller.pause())

    @app.post("/api/resume")
    def api_resume():
        return jsonify(controller.resume())

    @app.post("/api/clear_alert")
    def api_clear_alert():
        payload = request.get_json(silent=True) or {}
        key = payload.get("key")
        if key:
            controller.state.clear_alert(str(key))
        return jsonify({"cleared": bool(key)})

    @app.get("/api/agent_status")
    @_safe_api("agent_status")
    def api_agent_status():
        return jsonify(controller.agent_status())

    @app.post("/api/agent_config")
    def api_agent_config():
        payload = request.get_json(silent=True) or {}
        try:
            return jsonify(
                controller.set_agent_config(
                    base_url=payload.get("base_url", ""),
                    api_key=payload.get("api_key", ""),
                    dataset_name_ccdi=payload.get("dataset_name_ccdi", ""),
                    dataset_name_bit=payload.get("dataset_name_bit", ""),
                    dataset_name_dzb=payload.get("dataset_name_dzb", ""),
                )
            )
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    return app


def run_monitor_server(controller, host: str, port: int) -> None:
    """监控 Web 服务：跑在独立线程里，崩了自动重建，永远不影响爬取/上传。"""
    app = create_monitor_app(controller)
    while True:
        try:
            app.run(host=host, port=port, threaded=True, use_reloader=False)
            logger.warning("监控 UI 服务已退出，30 秒后重新启动")
        except SystemExit:
            raise
        except OSError as exc:
            logger.error(
                "监控 UI 启动失败：%s:%s 无法监听（%s）。"
                "很可能已有一个旧进程占着这个端口（用 `ss -ltnp | grep %s` 查一下），"
                "先结束旧进程；本进程会继续按定时任务运行，30 秒后自动重试监听。",
                host,
                port,
                exc,
                port,
            )
        except Exception:  # noqa: BLE001
            logger.exception("监控 UI 异常退出，30 秒后重启（爬取/上传不受影响）")
        time.sleep(30)
