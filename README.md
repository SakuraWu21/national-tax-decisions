# 全国税务决定书查询平台

公开查询全国已检索并核验的《税务处理决定书》和《税务行政处罚决定书》。网站使用 Next.js App Router，数据由 Python 3.12 采集程序生成，并由 GitHub Actions 在北京时间每天 12:07 增量更新。定时任务避开 GitHub Actions 整点拥堵，提交数据后会继续核验 Vercel 生产站点是否已经显示本次版本。

## 本地网站

```powershell
npm install
npm run dev
```

浏览器打开 `http://localhost:3000`。生产页面读取：

- `public/data/tax-decisions.json`
- `public/data/update-status.json`
- `public/downloads/全国税务处理及行政处罚决定书汇总.xlsx`
- `public/downloads/全国税务处理及行政处罚决定书汇总.csv`

## 本地更新数据

```powershell
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe scripts\update_tax_decisions.py
.venv\Scripts\python.exe scripts\verify_system.py
```

首次没有历史文件时自动从 2026-01-01 回溯。后续默认回溯 14 天，与官方栏目发现窗口一致，并重新核验历史待核验记录和失效链接。也可手动强制全量回溯。

固定公告栏目见 `config/official_indexes.txt`。扫描包括 HTML 链接和内嵌 XML 公告行。同一栏目在重试队列和直扫任务中只计一次。总局官网只返回脚本时，采集器会尝试使用已安装的 Chrome 读取页面。未读到正文、访问受限或浏览器不可用时保留重试记录。

优先复测福建、河南、湖南、安徽、四川五个税务站点，按站点交错检查，站内优先处理日期较近的候选。另从福州、泉州、三明、郑州、周口、怀化、淮北、广安市政府公告栏目查找税务决定书和送达公告。栏目清单在 `scripts/update_tax_decisions.py` 的 `CITY_INDEXES`，扫描各栏目首页可见列表并补做站点限定搜索。公告标题只用于发现候选，入库前需读取官方正文或附件。

市政府栏目数量与可读数量在 `update-status.json` 中分别记为 `municipalIndexes` 和 `readableMunicipalIndexes`，逐省状态见 `source-health.json`。栏目可读只说明已取得带日期的公告行。原税务网址的失败仍单独记录和重试。

```powershell
python scripts/update_tax_decisions.py --force-full
```

检索采用 Bing RSS、Bing HTML、百度 HTML、固定官方入口和已知税务机关公告栏目直扫，并逐条访问原页面及附件核验。程序会从历史官方原文自动扩展可直扫栏目，降低搜索引擎延迟收录造成的遗漏。第三方页面只作线索，无法找到官方原文时进入“待核验记录”。历史 Excel、CSV 与 JSON 始终增量合并，不清空旧记录。

## 候选链接审计日志

每次运行将候选链接核验记录追加到 `data/candidate_audit.jsonl`。超过 16 MiB 时，程序按完整行分卷，压缩并回读校验后写入 `data/candidate_audit/part-*.jsonl.gz`。读取全部历史时，先按文件名升序解压各卷，再读取当前 JSONL。工作流会一起提交新增分卷和当前日志。

## 验证

```powershell
npm run lint
npm run typecheck
npm run build
.venv\Scripts\python.exe scripts\verify_system.py
```

验证脚本检查 Excel 可打开、CSV/Excel/JSON 数量一致、唯一 ID 无重复、JSON Schema 有效以及公开下载文件与数据源一致。
