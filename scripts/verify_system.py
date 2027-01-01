#!/usr/bin/env python3
"""对交付物执行结构、去重、关联、数量和格式完整性检查。"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
from pathlib import Path

from jsonschema import Draft202012Validator
from openpyxl import load_workbook


ROOT = Path(__file__).resolve().parents[1]
XLSX = ROOT / "data" / "全国税务处理及行政处罚决定书汇总.xlsx"
CSV = ROOT / "data" / "全国税务处理及行政处罚决定书汇总.csv"
SHEETS = ["文书汇总", "完整文书", "公告送达及文号线索", "待核验记录", "失效链接", "每日运行日志"]
PUBLIC_JSON = ROOT / "public" / "data" / "tax-decisions.json"
PUBLIC_STATUS = ROOT / "public" / "data" / "update-status.json"
PUBLIC_SOURCE_HEALTH = ROOT / "public" / "data" / "source-health.json"
PUBLIC_LINK_FALLBACKS = ROOT / "public" / "data" / "link-fallbacks.json"
RETRY_QUEUE = ROOT / "data" / "retry_queue.json"
PUBLIC_XLSX = ROOT / "public" / "downloads" / XLSX.name
PUBLIC_CSV = ROOT / "public" / "downloads" / CSV.name
SCHEMA = ROOT / "config" / "tax-decisions.schema.json"


def fail(message: str) -> None:
    raise AssertionError(message)


def main() -> int:
    if not XLSX.exists() or not CSV.exists():
        fail("Excel 或 CSV 不存在")
    workbook = load_workbook(XLSX, read_only=False, data_only=False)
    if workbook.sheetnames != SHEETS:
        fail(f"工作表不正确：{workbook.sheetnames}")
    summary = workbook["文书汇总"]
    headers = [cell.value for cell in summary[1]]
    records = []
    for row in summary.iter_rows(min_row=2):
        if not any(cell.value not in (None, "") for cell in row):
            continue
        item = {}
        for index, header in enumerate(headers):
            cell = row[index]
            value = cell.hyperlink.target if cell.hyperlink else cell.value
            item[header] = value if value is not None else ""
        records.append(item)

    with CSV.open("r", encoding="utf-8-sig", newline="") as handle:
        csv_rows = list(csv.DictReader(handle))
    if len(records) != len(csv_rows):
        fail(f"Excel/CSV 数量不一致：{len(records)} != {len(csv_rows)}")
    for path in (
        PUBLIC_JSON, PUBLIC_STATUS, PUBLIC_SOURCE_HEALTH, PUBLIC_LINK_FALLBACKS,
        RETRY_QUEUE, PUBLIC_XLSX, PUBLIC_CSV, SCHEMA,
    ):
        if not path.exists():
            fail(f"前端交付文件不存在：{path}")
    public_rows = json.loads(PUBLIC_JSON.read_text(encoding="utf-8"))
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    schema_errors = sorted(Draft202012Validator(schema).iter_errors(public_rows), key=lambda item: list(item.path))
    if schema_errors:
        fail(f"JSON Schema 校验失败：{schema_errors[0].message}")
    if len(public_rows) != len(records):
        fail(f"JSON/Excel 数量不一致：{len(public_rows)} != {len(records)}")
    public_ids = [str(record["id"]) for record in public_rows]
    if len(public_ids) != len(set(public_ids)):
        fail("前端 JSON 存在重复文书唯一ID")
    status = json.loads(PUBLIC_STATUS.read_text(encoding="utf-8"))
    if status.get("total") != len(public_rows):
        fail("update-status.json 总数与记录数量不一致")
    required_status_fields = {
        "lastRunStartedAt", "lastRunCompletedAt", "lastSuccessfulRunAt", "lastDataChangeAt",
        "sourceCommit", "workflowRunId", "searchedPages", "newRecords", "updatedRecords",
        "failedSources", "deploymentStatus",
    }
    missing_status_fields = required_status_fields - set(status)
    if missing_status_fields:
        fail(f"update-status.json 缺少字段：{sorted(missing_status_fields)}")
    if status.get("deploymentStatus") not in {"pending", "deployed", "local"}:
        fail("update-status.json deploymentStatus 不合法")
    if not isinstance(status.get("failedSources"), list):
        fail("update-status.json failedSources 必须是数组")
    if PUBLIC_XLSX.read_bytes() != XLSX.read_bytes() or PUBLIC_CSV.read_bytes() != CSV.read_bytes():
        fail("公开下载文件与数据源文件不一致")

    retry_payload = json.loads(RETRY_QUEUE.read_text(encoding="utf-8"))
    retry_items = retry_payload.get("items", [])
    if not isinstance(retry_items, list):
        fail("retry_queue.json items 必须是数组")
    retry_urls = [str(item.get("url", "")) for item in retry_items]
    if len(retry_urls) != len(set(retry_urls)):
        fail("retry_queue.json 存在重复链接")
    if any(not url.startswith(("http://", "https://")) for url in retry_urls):
        fail("retry_queue.json 包含无效链接")

    source_health = json.loads(PUBLIC_SOURCE_HEALTH.read_text(encoding="utf-8"))
    health_sources = source_health.get("sources", [])
    required_sources = {"福建省", "河南省", "贵州省", "广西壮族自治区", "广东省", "江苏省", "浙江省"}
    if "municipalIndexes" in status:
        required_sources.update({"湖南省", "安徽省", "四川省"})
        for metric, field in [("municipalIndexes", "municipalIndexesChecked"),
                              ("readableMunicipalIndexes", "municipalIndexesReadable")]:
            if sum(row.get(field, 0) for row in health_sources) != status[metric]:
                fail(f"市政府公告栏目统计不一致 {metric}")
    actual_sources = {item.get("source") for item in health_sources if isinstance(item, dict)}
    if not required_sources <= actual_sources:
        fail(f"source-health.json 缺少来源：{sorted(required_sources - actual_sources)}")

    fallback_manifest = json.loads(PUBLIC_LINK_FALLBACKS.read_text(encoding="utf-8"))
    fallback_entries = fallback_manifest.get("attachments", {})
    if not isinstance(fallback_entries, dict):
        fail("link-fallbacks.json 格式不正确")
    unknown_fallback_ids = set(fallback_entries) - set(public_ids)
    if unknown_fallback_ids:
        fail(f"附件备份清单包含未知文书ID：{sorted(unknown_fallback_ids)[:3]}")
    cached_fallbacks = 0
    for record_id, entry in fallback_entries.items():
        cached_url = entry.get("cachedUrl")
        if not cached_url:
            continue
        if not str(cached_url).startswith("/official-attachments/"):
            fail(f"附件备份路径不安全：{record_id}")
        cached_path = ROOT / "public" / str(cached_url).removeprefix("/")
        if not cached_path.is_file():
            fail(f"附件备份文件不存在：{cached_path}")
        content = cached_path.read_bytes()
        if entry.get("bytes") != len(content):
            fail(f"附件备份大小不一致：{record_id}")
        if entry.get("sha256") != hashlib.sha256(content).hexdigest():
            fail(f"附件备份校验值不一致：{record_id}")
        cached_fallbacks += 1

    ids = [str(record["文书唯一ID"]) for record in records]
    if len(ids) != len(set(ids)):
        fail("存在重复文书唯一ID")
    type_numbers = [
        (str(record["文书类型"]), str(record["决定书文号"]).replace(" ", ""))
        for record in records if record["决定书文号"]
    ]
    if len(type_numbers) != len(set(type_numbers)):
        fail("存在重复的文书类型+决定书文号")
    redundant_conflict = re.compile(
        r"字段“[^”]+”存在冲突:保留原值“(?P<old>.*?)”[，,]新值“(?P<new>.*?)”未静默覆盖。",
        re.S,
    )
    for record in records:
        for match in redundant_conflict.finditer(str(record.get("备注", ""))):
            old = re.sub(r"\s+", " ", match.group("old")).strip()
            new = re.sub(r"\s+", " ", match.group("new")).strip()
            if old == new:
                fail(f"存在仅由空白差异产生的伪冲突备注：{record['文书唯一ID']}")

    grouped: dict[str, list[dict]] = {}
    for record in records:
        grouped.setdefault(str(record["案件组ID"]), []).append(record)
    paired_groups = 0
    for group in grouped.values():
        types = {record["文书类型"] for record in group}
        if {"税务处理决定书", "税务行政处罚决定书"} <= types:
            paired_groups += 1
            if len({record["案件组ID"] for record in group}) != 1:
                fail("关联文书案件组ID不一致")
            if not all(record["关联处理决定书文号"] and record["关联处罚决定书文号"] for record in group):
                fail("关联文号未双向写入")

    if summary.freeze_panes != "A2":
        fail("文书汇总未冻结首行")
    if not summary.auto_filter.ref:
        fail("文书汇总未开启筛选")
    for sheet_name in SHEETS:
        sheet = workbook[sheet_name]
        if sheet.max_row < 1 or sheet["A1"].value in (None, ""):
            fail(f"{sheet_name} 缺少表头")
    log_sheet = workbook["每日运行日志"]
    if log_sheet.max_row < 2:
        fail("每日运行日志为空")

    last_log = {log_sheet.cell(1, col).value: log_sheet.cell(log_sheet.max_row, col).value for col in range(1, log_sheet.max_column + 1)}
    if last_log.get("运行是否成功") != "成功":
        fail("最后一次运行日志未标记成功")
    report = {
        "xlsx_opened": True,
        "excel_records": len(records),
        "csv_records": len(csv_rows),
        "unique_ids": len(set(ids)),
        "json_records": len(public_rows),
        "json_schema_valid": True,
        "download_files_match": True,
        "link_fallback_records": len(fallback_entries),
        "cached_official_files": cached_fallbacks,
        "paired_case_groups": paired_groups,
        "retry_queue_records": len(retry_items),
        "source_health_records": len(health_sources),
        "pending_records": sum(1 for record in records if record["核验状态"] == "待核验"),
        "invalid_link_records": sum(1 for record in records if record["页面当前状态"] not in ("正常", "附件正常")),
        "log_rows": log_sheet.max_row - 1,
        "last_run_success": last_log.get("运行是否成功"),
        "all_required_sheets": True,
        "freeze_and_filter": True,
    }
    workbook.close()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"VERIFICATION FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
