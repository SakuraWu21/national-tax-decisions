#!/usr/bin/env python3
"""持续更新关键保障的可重复故障与幂等测试。"""

from __future__ import annotations

import copy
import gzip
import json
import struct
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import update_tax_decisions as updater
import cache_official_attachments as attachment_cache


class ContinuousUpdateTests(unittest.TestCase):
    def test_direct_official_file_uses_total_and_signature_date(self):
        url = "https://hunan.chinatax.gov.cn/files/publicfile/ewebeditor/20261230145238644.doc"
        body = ("国家税务总局衡阳市税务局第三稽查局\n税务处理决定书\n衡税三稽处〔2026〕31号\n"
                "测试示例有限公司：\n追缴企业所得税120元。\n综上所述，处理意见如下：\n"
                "1.追缴税款150元，其中：印花税30元，企业所得税120元；\n限你缴纳。\n2026年12月11日")
        fetched = updater.FetchResult(url, url, True, 200, "application/msword", b"", body, "税务处理决定书", "正常")
        rows, _ = updater.parse_fetch(updater.SearchHit(url), fetched, date(2026, 1, 1), True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["追缴税款金额"], 150)
        self.assertEqual(rows[0]["决定书作出日期"], "2026-12-11")
        self.assertIn("印花税30元", rows[0]["处理或处罚结果"])

    def test_reference_only_and_third_party_search_results(self):
        number = "南市税三稽罚〔2026〕40号"
        for title in ("纳税信用修复告知书", "催告书（行政强制执行适用）"):
            other = {"label": number, "text": title + "\n就税务行政处罚决定书" + number}
            self.assertIsNone(updater.attachment_for_doc([other], "税务行政处罚决定书", number))
        self.assertFalse(updater.relevant_candidate(updater.SearchHit(
            "https://example.org/post", "税务稽查流程", "Bing RSS")))

    def test_city_indexes_extract_three_layouts_without_executing_javascript(self):
        day = "2026-12-29"
        title = "税务处理决定书送达公告"
        for city, href, markup in (
            ("quanzhou", "./202612/t20261229_1.htm",
             '''<script>{"docreltime": '2026-12-29',"doctitle": '税务处理决定书送达公告',"docpuburl": './202612/t20261229_1.htm'}</script>'''),
            ("guang-an", "/gasrmzfw/tzgg/pc/content/1.html", "articleList: " + json.dumps([
                {"title": title, "pubDate": day, "urls": json.dumps({"pc": "/gasrmzfw/tzgg/pc/content/1.html"})}])),
            ("zhengzhou", "/news6/1.jhtml",
             '<div><a href="/news6/1.jhtml" title="税务处理决定书送达公告">通知<em>2026-12-29</em></a>'
             '<a href="https://example.org/" title="税务处理决定书">2026-12-28</a>'
             '<a href="/news6/2.jhtml" title="其他部门行政处罚">2026-12-28</a>'
             '<a href="/news6/3.jhtml" title="税务处理决定书">2025-12-28</a></div>'),
        ):
            url = next(k for k in updater.CITY_INDEXES if city in k)
            session = Mock()
            session.get.return_value = Mock(status_code=200, url=url, text=markup, content=markup.encode())
            with patch.object(updater, "TODAY", date(2027, 1, 1)):
                hits = updater.discover_city_index(session, url, {})
            self.assertEqual([h.url for h in hits], [updater.urljoin(url, href)])
            self.assertEqual(hits[0].title, title)

    def test_municipal_listing_does_not_clear_a_tax_failure(self):
        url = next(iter(updater.CITY_INDEXES))
        audits = [{"provider": updater.CITY_PROVIDER, "query": url, "url": url,
                   "page_state": "栏目可读", "status_code": 200},
                  {"url": "https://fujian.chinatax.gov.cn/test", "status_code": 403}]
        cov = updater.build_search_coverage(audits, {}, "scheduled")
        self.assertEqual((cov["coverageStatus"], cov["readableIndexes"], cov["readableMunicipalIndexes"]),
                         ("partial", 0, 1))
        with tempfile.TemporaryDirectory() as folder, patch.object(updater, "PUBLIC_SOURCE_HEALTH_PATH", Path(folder)/"h.json"), patch.object(updater, "load_retry_queue", return_value={}):
            sources = updater.write_source_health(audits)[0]["sources"]
            fj = next(row for row in sources if row["source"] == "福建省")
            self.assertEqual((fj["status"], fj["municipalIndexesReadable"]), ("unreachable", 1))

    def test_order_retries_preserves_all_urls_and_prioritizes_recent_cases(self):
        hits = [updater.SearchHit(f"https://{h}/{y}/12-20/1.html", query="retry-queue")
                for h in reversed(updater.PRIORITY_TAX_HOSTS) for y in [2025, 2026]]
        hits.append(updater.SearchHit("https://www.gov.cn/"))
        result = updater.order_retries(hits)
        self.assertCountEqual([h.url for h in result], [h.url for h in hits])
        self.assertEqual([h.url for h in result[:5]], [f"https://{h}/2026/12-20/1.html" for h in updater.PRIORITY_TAX_HOSTS])

    def test_signed_chinese_date_beats_inspection_date(self) -> None:
        parse = updater.extract_decision_date
        for footer, expected in [("二〇二六年十一月二十日", "2026-11-20"),
                                 ("二Ｏ二六年七月十五日", "2026-07-15"),
                                 ("二〇二六年十二月十五日*", "2026-12-15"),
                                 ("二〇二六年二月三十一日", ""),
                                 ("二〇二七年一月一日", "")]:
            self.assertEqual(parse("检查至2026年5月8日。\n" + footer, "", "2026-12-29"), expected)

    def test_read_old_word_text_only_when_piece_bounds_are_valid(self) -> None:
        text = "附件\r修订后的税务执法文书式样\r目录\r税务处理决定书"
        word = bytearray(512)
        word[:2] = b"\xec\xa5"
        struct.pack_into("<I", word, 76, len(text))
        struct.pack_into("<II", word, 418, 0, 21)
        word.extend(text.encode("utf-16le"))
        clx = struct.pack("<BIIIHIH", 2, 16, 0, len(text), 0, 512, 0)
        body = updater.word_unicode_body(word, clx)
        self.assertEqual(body, text.replace("\r", "\n"))
        self.assertEqual(updater.word_unicode_body(word[:-2], clx), "")
        self.assertEqual(updater.word_unicode_body(word, clx[:-2]), "")
        word[512:522] = "12××号".encode("utf-16le")
        self.assertEqual(updater.word_unicode_body(word, clx), "")
        invalid = "202625年612月2212日".encode("utf-16le")
        word[512:512 + len(invalid)] = invalid
        self.assertEqual(updater.word_unicode_body(word, clx), "")
        url = "https://www.yuxi.gov.cn/example.doc"
        result = updater.FetchResult(url, url, True, 200, "application/msword", b"", body, "", "正常")
        rows, audit = updater.parse_fetch(updater.SearchHit(url), result, date(2026, 1, 1), False)
        self.assertEqual(rows, [])
        self.assertIn("式样", audit["skip_reason"])

    def test_prefer_attachment_header_over_cross_reference(self) -> None:
        number = "南市税三稽处〔2026〕58号"
        other = {"label": number, "text": "税务行政处罚决定书\n南市税三稽罚〔2026〕45号\n参照" + number}
        target = {"text": "税务处理决定书\n" + number}
        self.assertIsNone(updater.attachment_for_doc([other], "税务处理决定书", number))
        self.assertIs(updater.attachment_for_doc([other, target], "税务处理决定书", number), target)

    def test_correct_stale_attachment_only_for_verified_party_and_number(self) -> None:
        old = {"当事人名称": "测试有限公司", "决定书文号": "南市税三稽处〔2026〕58号",
               "来源级别": "税务机关官网", "附件链接": "https://guangxi.chinatax.gov.cn/old.doc"}
        new = {**old, "附件链接": "https://guangxi.chinatax.gov.cn/new.doc"}
        self.assertEqual(updater.merge_record(old, new)[0]["附件链接"], old["附件链接"])
        new["_matched_attachment"] = True
        self.assertEqual(updater.merge_record(old, new)[0]["附件链接"], new["附件链接"])
        new["当事人名称"] = "其他有限公司"
        self.assertEqual(updater.merge_record(old, new)[0]["附件链接"], old["附件链接"])

    def test_http_not_found_cannot_be_rescued_by_unrelated_attachment(self) -> None:
        url = "https://www.chinatax.gov.cn/removed"
        response = Mock(url=url, status_code=404, ok=False, headers={"Content-Type": "text/html"},
                        content=b'<a href="other.pdf">PDF</a>')
        with patch.object(updater, "new_session") as session, patch.object(updater, "fetch_attachment") as get_file:
            session.return_value.get.return_value = response
            result = updater.fetch_candidate(updater.SearchHit(url))
        self.assertEqual(result.state, "页面已删除")
        get_file.assert_not_called()

    def test_batch_filenames_bind_documents_to_their_own_recipients(self) -> None:
        labels = [f"企业{i}有限公司(徐税稽处〔2026〕{i}号).pdf" for i in range(1, 24)]
        body = "公告送达《税务处理决定书》\n" + "\n".join(labels)
        self.assertEqual(len(updater.delivery_table_blocks(body)), 23)
        attachments = [{"label": s, "ok": True, "text": "税务处理决定书"} for s in labels[:12]]
        self.assertIsNone(updater.attachment_for_doc(attachments, "税务处理决定书", "徐税稽处〔2026〕23号"))
        matched = updater.attachment_for_doc(attachments, "税务处理决定书", "徐税稽处〔2026〕2号")
        self.assertEqual(matched["label"], labels[1])

    def test_split_html_salutation_does_not_assign_an_unlabeled_party(self) -> None:
        body = "某某商贸有限公司\n(\n统一社会信用代码\n:\n91321204MA1MXG6Y91\n):"
        self.assertEqual(updater.candidate_subjects("", body), ["某某商贸有限公司"])
        self.assertEqual(updater.candidate_subjects("", "甲方有限公司、乙方有限公司:"), [])

    def test_numbered_delivery_list_with_parenthesized_id(self) -> None:
        text = "公告送达名单\n1.甲方商贸有限公司(91321204MA1MXG6Y91)(泰税二稽处〔2026〕103号)"
        self.assertEqual(updater.candidate_subjects("送达公告", text), ["甲方商贸有限公司"])

    def test_repeated_recipient_rows_keep_processing_and_penalty_separate(self) -> None:
        body = "发布日期:2026-12-29\n公告送达《税务处理决定书》《不予税务行政处罚决定书》《税务行政处罚决定书》\n"
        body += "序号\n纳税人名称\n纳税人识别号\n文书字轨号\n"
        for n, name, no in [(1, "甲方有限公司", "处〔2026〕160号"), (2, "甲方有限公司", "不罚〔2026〕13号"),
                            (3, "乙方有限公司", "处〔2026〕161号"), (4, "乙方有限公司", "罚〔2026〕89号")]:
            body += f"{n}\n{name}\n91210211MA10L8LX9N\n大税三稽{no}\n"
        url = "https://dalian.chinatax.gov.cn/example.html"
        fetched = updater.FetchResult(url, url, True, 200, "text/html", b"", body, "送达公告", "正常")
        rows, _ = updater.parse_fetch(updater.SearchHit(url), fetched, date(2026, 12, 20), False)
        self.assertEqual({(r["当事人名称"], r["决定书文号"]) for r in rows},
                         {("甲方有限公司", "大税三稽处〔2026〕160号"), ("乙方有限公司", "大税三稽处〔2026〕161号"),
                          ("乙方有限公司", "大税三稽罚〔2026〕89号")})

    def test_keep_official_host_and_directory_when_normalizing(self) -> None:
        url = "https://www.chinatax.gov.cn/chinatax/"
        self.assertEqual(updater.normalize_url(url + "?utm_source=demo"), url)
        legacy = updater.SearchHit("https://chinatax.gov.cn/chinatax/", query="retry-queue")
        self.assertEqual(updater.retry_target(legacy), url)
        self.assertEqual(updater.retry_target(updater.SearchHit(url)), url)
        self.assertEqual(updater.retry_target(updater.SearchHit("https://jiangsu.chinatax.gov.cn/", query="retry-queue")),
                         "https://jiangsu.chinatax.gov.cn/")

    def test_column_reads_embedded_rows_and_ignores_stale_entries(self) -> None:
        session = Mock()
        url = "https://jiangsu.chinatax.gov.cn/col/col9280/index.html"
        session.get.return_value = Mock(status_code=200, url=url, text="""
            <script type="text/xml"><record><![CDATA[<li>
            <a title="税务处理决定书送达公告" href="/art/2026/12/30/art_9280_1.html">...</a>
            </li>]]></record><record><![CDATA[<li>
            <a href="/art/2025/12/30/art_9280_2.html">税务处理决定书</a>
            </li>]]></record></script>""")
        evidence = {}
        with patch.object(updater, "TODAY", date(2027, 1, 1)):
            hits = updater.discover_official_index(session, url, evidence)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].title, "税务处理决定书送达公告")
        self.assertEqual(evidence["status_code"], 200)
        session.get.return_value.text = "<html><title>通知公告</title><body></body></html>"
        with self.assertRaises(ValueError):
            updater.discover_official_index(session, url)

    def test_index_retry_has_one_result_and_keeps_history_on_failure(self) -> None:
        old = "https://guangxi.chinatax.gov.cn/nanning/xxgk/swjcgg"
        queue = {old: {"url": old, "failureCount": 4}}
        audit = {"url": old + "/", "page_state": "暂时无法访问", "status_code": 412}
        self.assertEqual(updater.separate_index_retries(updater.retry_queue_hits(queue), [audit]), [])
        with tempfile.TemporaryDirectory() as folder, patch.object(updater, "RETRY_QUEUE_PATH", Path(folder)/"queue.json"):
            failed = updater.update_retry_queue(queue, [audit])
            self.assertEqual(list(failed), [old + "/"])
            self.assertEqual(failed[old + "/"]["failureCount"], 5)
            audit.update(page_state="栏目可读", status_code=200)
            self.assertEqual(updater.update_retry_queue(failed, [audit]), {})

    def test_reject_false_positive_responses(self) -> None:
        for value in ("", "  ", "您的访问请求可能对网站造成安全威胁，请求已被阻断。", "403 Forbidden"):
            self.assertTrue(updater.blocked_body(value))
        self.assertFalse(updater.blocked_body("国家税务总局某市税务局税务处理决定书"))
        self.assertTrue(updater.transient_access_failure({"status_code": 400}))
        self.assertFalse(updater.transient_access_failure({"status_code": 404}))

    def test_ignore_unrelated_search_results_without_suppressing_backlog(self) -> None:
        url = "https://www.gov.cn/example.html"
        self.assertFalse(updater.relevant_candidate(updater.SearchHit(url, "天气预报", "Bing HTML")))
        self.assertTrue(updater.relevant_candidate(updater.SearchHit(url, "关于送达税务 处理决定书的公告", "Bing RSS")))
        self.assertTrue(updater.relevant_candidate(updater.SearchHit(url, "待确认", "持久化失败重试", "retry-queue")))

    def test_audit_rotation_preserves_utf8_and_order_across_runs(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "candidate_audit.jsonl"
            entries = [{"title": f"审计{i}"} for i in range(10)]
            line = (json.dumps(entries[0], ensure_ascii=False) + "\n").encode()
            with patch.object(updater, "AUDIT_PATH", path), patch.object(updater, "AUDIT_PART_BYTES", len(line) * 2):
                updater.append_audit(entries[:2])
                self.assertEqual(path.stat().st_size, len(line) * 2)
                self.assertFalse(path.with_suffix("").exists())
                updater.append_audit(entries[2:7])
                updater.append_audit(entries[7:])
                updater.append_audit([])
            parts = sorted(path.with_suffix("").glob("part-*.jsonl.gz"))
            self.assertEqual(len(parts), 4)
            blocks = [gzip.decompress(p.read_bytes()) for p in parts] + [path.read_bytes()]
            self.assertTrue(all(len(b) <= len(line) * 2 and b.endswith(b"\n") for b in blocks))
            self.assertEqual([json.loads(row) for row in b"".join(blocks).splitlines()], entries)

    def test_failed_audit_rotation_retains_original_and_retries_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "candidate_audit.jsonl"
            original = b'{"n": 1}\n' * 3
            path.write_bytes(original)
            with patch.object(updater, "AUDIT_PATH", path), patch.object(updater, "AUDIT_PART_BYTES", 10):
                with patch.object(updater.os, "replace", side_effect=OSError("write failed")):
                    with self.assertRaises(OSError):
                        updater.append_audit([])
                self.assertEqual(path.read_bytes(), original)
                self.assertFalse(list(path.with_suffix("").iterdir()))
                updater.append_audit([])
                with self.assertRaises(ValueError):
                    updater.append_audit([{"long": "x" * 20}])
                self.assertEqual(path.read_bytes(), original[:9])
                self.assertEqual(len(list(path.with_suffix("").iterdir())), 2)

    def test_merging_stored_copies_does_not_claim_a_new_verification(self) -> None:
        record = {"文书唯一ID": "DOC-history", "当事人名称": "测试有限公司", "文书类型": "税务处理决定书",
                  "决定书文号": "测税稽处〔2026〕1号", "最后核验日期": "2026-08-20"}
        rows, _ = updater.merge_all([record], [dict(record)], [])
        self.assertEqual(rows[0]["最后核验日期"], "2026-08-20")
        merged, _ = updater.merge_record(record, {**record, "最后核验日期": "2026-08-27"})
        self.assertEqual(merged["最后核验日期"], "2026-08-27")

    def test_standalone_company_salutation_recovers_aug27_pair(self) -> None:
        url = "https://zhejiang.chinatax.gov.cn/art/2026/8/27/art_9048_659252.html"
        title = "国家税务总局台州市税务局稽查局税务文书送达公告（台州博翔运输有限公司）台税稽告〔2026〕19号"
        body = (
            "发布时间：2026-08-27\n台州博翔运输有限公司：\n"
            "你单位在工商登记注册地址与生产经营地址均无办公地点。"
            "《税务处理决定书》（台税稽处〔2026〕12号）、"
            "《税务行政处罚决定书》（台税稽罚〔2026〕18号）、"
            "《纳税缴费信用修复告知书》（2026年第15号）予以公告送达。"
        )
        fetched = updater.FetchResult(url, url, True, 200, "text/html", b"", body, title, "正常")
        rows, audit = updater.parse_fetch(updater.SearchHit(url), fetched, date(2026, 8, 20), False)
        self.assertEqual(audit["records"], 2)
        self.assertEqual({row["当事人名称"] for row in rows}, {"台州博翔运输有限公司"})
        self.assertEqual({row["决定书文号"] for row in rows}, {"台税稽处〔2026〕12号", "台税稽罚〔2026〕18号"})
        self.assertEqual(len({row["案件组ID"] for row in rows}), 1)
        agency, inspection = updater.extract_agency("国家税务总局浙江省税务局 通知公告 " + title, body)
        self.assertEqual(agency, "国家税务总局台州市税务局稽查局")
        self.assertEqual(inspection, agency)
        for row in rows:
            updater.sanitize_record(row)
            self.assertEqual(row["公开完整度"], "仅公告送达/仅文号线索")
            self.assertFalse(row["主要违法事实"])
            self.assertIsNone(row["罚款金额"])

    def test_unparsed_official_party_is_queued_until_parser_recovers(self) -> None:
        url = "https://zhejiang.chinatax.gov.cn/art/2026/8/27/art_9048_659252.html"
        audit = {"url": url, "status_code": 200, "page_state": "正常", "skip_reason": "无法确认当事人", "records": 0}
        with tempfile.TemporaryDirectory() as directory, patch.object(updater, "RETRY_QUEUE_PATH", Path(directory) / "retry.json"):
            queue = updater.update_retry_queue({}, [audit])
            self.assertIn(url, queue)
            self.assertEqual(updater.retry_queue_hits(queue)[0].query, "retry-queue")
            recovered = {**audit, "skip_reason": "", "records": 2}
            self.assertEqual(updater.update_retry_queue(queue, [recovered]), {})

    def test_partial_recovery_does_not_claim_complete_coverage(self) -> None:
        good = {"status_code": 200, "page_state": "正常"}
        bad = {"status_code": None, "page_state": "暂时无法访问", "error": "timeout"}
        status = updater.build_search_coverage([good, bad], {}, "scheduled")
        self.assertEqual(status["coverageStatus"], "partial")
        self.assertEqual(status["accessiblePages"], 1)
        self.assertEqual(status["failedPages"], 1)
        self.assertEqual(updater.build_search_coverage([good], {}, "targeted")["coverageStatus"], "partial")
        self.assertEqual(updater.build_search_coverage([good], {}, "scheduled")["coverageStatus"], "complete")
        self.assertEqual(updater.build_search_coverage([], {}, "scheduled")["coverageStatus"], "unavailable")

    def test_pending_links_have_only_unverified_date_hints(self) -> None:
        url = "https://jiangsu.chinatax.gov.cn/art/2026/8/27/art_9432_1777559.html"
        with patch.object(updater, "TODAY", date(2026, 8, 29)):
            status = updater.build_search_coverage([], {url: {"title": "税务文书送达公告", "lastError": "timeout"}}, "targeted")
        self.assertEqual(status["pendingCandidates"][0]["dateHint"], "2026-08-27")
        self.assertNotIn("officialPublishDate", status["pendingCandidates"][0])
        with patch.object(updater, "TODAY", date(2026, 8, 29)):
            collected = updater.build_search_coverage([], {url: {}}, "targeted", [{"官方原文链接": url}])
        self.assertEqual(collected["pendingCandidates"], [])
        self.assertEqual(collected["retryQueueSize"], 1)

    def test_attachment_cache_clock_is_fixed_to_project_timezone(self) -> None:
        now = attachment_cache.now_in_project_timezone()
        self.assertEqual(str(now.tzinfo), attachment_cache.TZ_NAME)
        self.assertEqual(now.utcoffset().total_seconds(), 8 * 60 * 60)

    def test_runtime_clock_is_fixed_to_project_timezone(self) -> None:
        self.assertEqual(str(updater.RUN_NOW.tzinfo), updater.TZ_NAME)
        self.assertEqual(updater.RUN_NOW.utcoffset().total_seconds(), 8 * 60 * 60)

    def test_clue_record_does_not_keep_inferred_case_details(self) -> None:
        record = {field: "" for field in updater.FIELDS}
        record.update({
            "当事人名称": "景洪市瑞运机动车经营部",
            "文书类型": "税务处理决定书",
            "决定书文号": "西税稽处〔2026〕38号",
            "公开完整度": "仅公告送达/仅文号线索",
            "主要违法事实": "公告模板误提取内容",
            "涉及税种": "增值税",
            "追缴税款金额": 100,
            "处理或处罚结果": "26〕38号)予以公告送达。",
        })
        updater.sanitize_record(record)
        self.assertEqual(record["主要违法事实"], "")
        self.assertEqual(record["涉及税种"], "")
        self.assertIsNone(record["追缴税款金额"])
        self.assertEqual(record["处理或处罚结果"], "")

    def test_legal_representative_rejects_notice_template_text(self) -> None:
        self.assertEqual(updater.find_legal_rep("法定代表人：张三"), "张三")
        self.assertEqual(
            updater.find_legal_rep("法定代表人或委托代理人持单位公章等材料办理"),
            "",
        )
        self.assertEqual(updater.find_legal_rep("法定代表人或者股东的个人账户"), "")

    def test_subject_parser_prefers_labeled_party_over_contextual_company(self) -> None:
        text = """广西苒炙机械设备有限公司：（纳税人识别号：91451202MAK718N46N）
        国家税务总局河池市税务局第二稽查局税务处理决定书 河市税二稽处〔2026〕12号
        同时，该地址也是广西槟咪科技有限公司（纳税人识别号：91451202MAK5F6YF55）登记注册地址。"""
        self.assertEqual(updater.candidate_subjects("税务文书送达公告", text), ["广西苒炙机械设备有限公司"])

    def test_subject_parser_collapses_duplicated_company_suffix(self) -> None:
        title = "关于送达福州濠鸿泰贸易有限公司《税务处理决定书》和《税务行政处罚决定书》的公告"
        text = "福州濠鸿泰贸易有限公司公司（统一社会信用代码：91350100MA12345678）"
        self.assertEqual(updater.candidate_subjects(title, text), ["福州濠鸿泰贸易有限公司"])

    def test_single_party_page_merges_document_numbers_across_sections(self) -> None:
        url = "https://fujian.chinatax.gov.cn/example/202608/t20260817_1.htm"
        title = "关于送达福州濠鸿泰贸易有限公司《税务处理决定书》和《税务行政处罚决定书》的公告"
        body = (
            "福州濠鸿泰贸易有限公司：税务处理决定书榕税稽处〔2025〕233号。"
            + ("正文" * 500)
            + "税务行政处罚决定书榕税稽罚〔2026〕30号。"
        )
        fetched = updater.FetchResult(
            url=url,
            final_url=url,
            ok=True,
            status_code=200,
            content_type="text/html",
            content=b"",
            text=body,
            title=title,
            state="正常",
        )
        rows, _ = updater.parse_fetch(
            updater.SearchHit(url=url, provider="test", query="test"),
            fetched,
            date(2026, 8, 13),
            False,
        )
        self.assertEqual(
            {(row["文书类型"], row["决定书文号"]) for row in rows},
            {
                ("税务处理决定书", "榕税稽处〔2025〕233号"),
                ("税务行政处罚决定书", "榕税稽罚〔2026〕30号"),
            },
        )

    def test_same_page_pair_uses_one_case_group_across_document_years(self) -> None:
        url = "https://fujian.chinatax.gov.cn/example/pair.htm"
        processing = {field: "" for field in updater.FIELDS}
        processing.update({
            "序号": 108,
            "案件组ID": "CASE-new",
            "当事人名称": "福州濠鸿泰贸易有限公司",
            "文书类型": "税务处理决定书",
            "决定书文号": "榕税稽处〔2025〕233号",
            "官方原文链接": url,
        })
        penalty = dict(processing)
        penalty.update({
            "序号": 77,
            "案件组ID": "CASE-old",
            "文书类型": "税务行政处罚决定书",
            "决定书文号": "榕税稽罚〔2026〕30号",
        })
        updater.relink_case_groups([processing, penalty])
        self.assertEqual(processing["案件组ID"], penalty["案件组ID"])
        self.assertEqual(processing["关联处罚决定书文号"], "榕税稽罚〔2026〕30号")
        self.assertEqual(penalty["关联处理决定书文号"], "榕税稽处〔2025〕233号")

    def test_suspicious_subject_is_revalidated_and_replaced(self) -> None:
        old = {
            "当事人名称": "同时,该地址也是广西槟咪科技有限公司",
            "官方原文链接": "https://guangxi.chinatax.gov.cn/example.html",
            "核验状态": "已核验",
            "页面当前状态": "正常",
        }
        hits = updater.historical_revalidation_hits([old])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].provider, "历史记录复核")

        existing = {field: "" for field in updater.FIELDS}
        existing.update(old)
        incoming = dict(existing)
        incoming["当事人名称"] = "广西苒炙机械设备有限公司"
        merged, changed = updater.merge_record(existing, incoming)
        self.assertTrue(changed)
        self.assertEqual(merged["当事人名称"], "广西苒炙机械设备有限公司")

    def test_undated_old_document_is_outside_collection_period(self) -> None:
        record = {field: "" for field in updater.FIELDS}
        record.update({
            "决定书文号": "常税稽一处〔2025〕35号",
            "首次发现日期": updater.TODAY.isoformat(),
        })
        self.assertEqual(updater.document_number_year(record["决定书文号"]), 2025)
        self.assertTrue(updater.provisional_out_of_scope(record))
        record["官方发布日期"] = "2026-08-16"
        self.assertFalse(updater.provisional_out_of_scope(record))

    def test_tax_matter_notice_does_not_republish_referenced_decisions(self) -> None:
        notice_title = "关于送达《税务事项通知书(责令限期缴纳税款)》税务文书的公告"
        self.assertTrue(updater.excluded_only_title(notice_title))
        self.assertFalse(
            updater.excluded_only_title(
                "关于送达《税务处理决定书》和《税务事项通知书》的公告"
            )
        )
        record = {field: "" for field in updater.FIELDS}
        record.update({
            "页面标题": notice_title,
            "文书类型": "税务处理决定书",
            "决定书文号": "来市税一稽处〔2025〕16号",
            "官方发布日期": "2026-06-25",
        })
        self.assertTrue(updater.provisional_out_of_scope(record))

    def test_fine_amount_after_action_verb_is_extracted(self) -> None:
        amounts = updater.extract_amounts("对你公司虚开发票的行为处以200,000.00元的罚款。")
        self.assertEqual(amounts["罚款金额"], 200000.0)

    def test_http_retries_three_times_with_backoff(self) -> None:
        session = updater.new_session()
        retries = session.get_adapter("https://").max_retries
        self.assertEqual(retries.total, 3)
        self.assertEqual(retries.connect, 3)
        self.assertEqual(retries.read, 3)
        self.assertEqual(retries.backoff_factor, 1.0)
        self.assertNotIn("TaxDecisionResearchBot", session.headers["User-Agent"])

    def test_waf_responses_are_persisted_as_temporary_failures(self) -> None:
        for status_code in (403, 408, 412, 425, 429):
            with self.subTest(status_code=status_code):
                self.assertEqual(updater.detect_page_state(status_code, "访问被拦截", ""), "暂时无法访问")
                self.assertTrue(updater.transient_access_failure({
                    "status_code": status_code,
                    "page_state": "暂时无法访问",
                    "error": "",
                }))
        self.assertEqual(updater.detect_page_state(404, "", ""), "页面已删除")

    def test_attachment_identifier_supplies_publication_date(self) -> None:
        url = "https://fujian.chinatax.gov.cn/example/202509/P020250901344584682810.pdf"
        self.assertEqual(updater.extract_publication_date("", url), "2025-09-01")

    def test_official_delivery_table_extracts_multiple_parties(self) -> None:
        text = """关于送达税务处理决定书的公告（无锡奋西利科技有限公司、无锡强强运输有限公司、无锡市一川钢业有限公司）
        国家税务总局无锡市税务局稽查局《税务处理决定书》公告送达名单
        序号 纳税人名称 纳税人识别号 税务处理决定书文号
        1 无锡奋西利科技有限公司 91320205MAK1LYB36M 锡税稽处〔2026〕88号
        2 无锡强强运输有限公司 91320206089317767Y 锡税稽处〔2026〕89号
        3 无锡市一川钢业有限公司 320200590045750 锡税稽处〔2026〕92号
        """
        self.assertEqual(
            updater.candidate_subjects("税务处理决定书公告", text),
            ["无锡奋西利科技有限公司", "无锡强强运输有限公司", "无锡市一川钢业有限公司"],
        )
        block = updater.subject_block(text, "无锡奋西利科技有限公司", updater.candidate_subjects("", text))
        self.assertEqual(updater.find_uscc(block, "无锡奋西利科技有限公司"), "91320205MAK1LYB36M")
        self.assertEqual(updater.extract_doc_numbers(block), [("税务处理决定书", "锡税稽处〔2026〕88号")])

    def test_historical_failure_priority_cannot_be_overwritten(self) -> None:
        url = "https://fujian.chinatax.gov.cn/example.html"
        merged = updater.merge_search_hits(
            [updater.SearchHit(url, "搜索结果", "Bing HTML", "query")],
            [updater.SearchHit(url, "历史记录", "历史记录复核", "pending-or-invalid")],
        )
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].provider, "历史记录复核")

    def test_retry_queue_persists_then_clears_after_recovery(self) -> None:
        original_path = updater.RETRY_QUEUE_PATH
        with tempfile.TemporaryDirectory() as directory:
            updater.RETRY_QUEUE_PATH = Path(directory) / "retry_queue.json"
            url = "https://henan.chinatax.gov.cn/example.html"
            failed = {
                "url": url,
                "provider": "税务机关公告栏目",
                "query": url,
                "title": "测试栏目",
                "status_code": 503,
                "page_state": "暂时无法访问",
                "error": "模拟超时",
            }
            queued = updater.update_retry_queue({}, [failed])
            self.assertIn(url, queued)
            saved = json.loads(updater.RETRY_QUEUE_PATH.read_text(encoding="utf-8"))
            self.assertEqual(saved["items"][0]["failureCount"], 1)

            recovered = {**failed, "status_code": 200, "page_state": "正常", "error": ""}
            self.assertEqual(updater.update_retry_queue(queued, [recovered]), {})
        updater.RETRY_QUEUE_PATH = original_path

    def test_one_official_timeout_does_not_block_other_result(self) -> None:
        failed_hit = updater.SearchHit(
            "https://guizhou.chinatax.gov.cn/timeout.html", provider="税务机关公告栏目"
        )
        good_hit = updater.SearchHit(
            "https://jiangsu.chinatax.gov.cn/good.html", provider="税务机关公告栏目"
        )

        def fake_fetch(hit: updater.SearchHit) -> updater.FetchResult:
            if hit is failed_hit:
                raise TimeoutError("模拟官网超时")
            return updater.FetchResult(
                hit.url, hit.url, True, 200, "text/html", b"", "有效正文", "有效文书", "正常"
            )

        def fake_parse(hit: updater.SearchHit, fetched: updater.FetchResult, *_: object) -> tuple[list[dict], dict]:
            return ([{"文书唯一ID": "测试文书"}], {
                "url": hit.url,
                "provider": hit.provider,
                "status_code": fetched.status_code,
                "page_state": fetched.state,
                "error": "",
                "records": 1,
            })

        with patch.object(updater, "fetch_candidate", side_effect=fake_fetch), patch.object(
            updater, "parse_fetch", side_effect=fake_parse
        ):
            records, audits = updater.process_hits([failed_hit, good_hit], date(2026, 1, 1), False)
        self.assertEqual(len(records), 1)
        self.assertEqual(len(audits), 2)
        self.assertTrue(any(audit.get("error") for audit in audits))

    def test_duplicate_trigger_merge_is_idempotent(self) -> None:
        existing = updater.read_csv_records(updater.CSV_PATH)
        once, _ = updater.merge_all(copy.deepcopy(existing), [], copy.deepcopy(existing))
        twice, stats = updater.merge_all(copy.deepcopy(once), [], copy.deepcopy(existing))
        self.assertEqual(len(once), len(twice))
        self.assertEqual(len({record["文书唯一ID"] for record in twice}), len(twice))
        self.assertEqual(stats["new_full"] + stats["new_clue"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
