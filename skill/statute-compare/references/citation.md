# 查询与核对契约

`query.py` 只读 `LAW_GRAPH_DB` 指定的库（默认 `data/pilot.sqlite`）；案例库默认取主库同目录的 `cases.sqlite`，可用 `LAW_GRAPH_CASES` 指定。问题目录由数据库生成，不是独立事实来源。

| 字段 | 含义 |
| --- | --- |
| `status` | 调用是否成功；不能用它判断问题已回答 |
| `outcome` | `materials_available`、`partial`、`no_match`、`unsupported_scope` 或 `needs_clarification`；均不表示法律任务已完成 |
| `request` | 完整原话、编号、显式法域、已审定筛选、include_cases、max_hits、byte_budget 和 cursor；核对时必需，旧结果需重新查询 |
| `material_coverage` | 完整检索选取的摘录和案例数量，不受当前页裁剪影响 |
| `task_coverage` | 语义、条件例外和版本均未核验；完整法律回答及可发布标志为 false |
| `pagination` | 当前页数量、后续数量、预算、next_cursor；摘录与案例共用条数和 UTF-8 字节预算 |
| `scope` | 请求、实际检索、未支持、排除的法域及参数冲突 |
| `scope_coverage` | 逐法域的流程支持、原文法律/条文与存储摘录计数、状态及阻塞说明；存储数不表示本题有可用或审定材料 |
| `overviews` | 原话、intent_index、主题、标题及固定目录 dimensions；每维度保留 question_id/title/question 和逐法域 coverage 的材料数、状态、缺口说明，计数按完整检索而非当前页 |
| `intents` | 原文片段、字符范围、对应问题及各项处理状态；retrieval_mode=overview 表示按固定目录维度组织材料，不表示已完成宽泛法律任务 |
| `clarifications` | 待细化意图的 intent_index、原话、原因和目录选项；选项含 question_id、title、question，不计作命中或证据 |
| `questions` | 本次归入的功能问题；未匹配不等于没有相关法律 |
| `hits` | 连续原文核对通过的摘录，每题每法域最多五条 |
| `hits.quote` | 草稿须逐字复制的完整已关联摘录，不按字符上限裁剪；完整摘录仍不代表完整条文或完整法律规则 |
| `hits.quote_start/quote_end` | Python Unicode 字符坐标，左闭右开；不是 UTF-8 字节或 JavaScript UTF-16 索引 |
| `hits.body_sha256` | 条文正文的 UTF-8 SHA-256；来源变化后应重新核对 |
| `hits.status/status_label` | 数据库审核状态，不可由调用方提升 |
| `hits.match_basis` | 标为 `summary_cited_span` 的摘录来自同题、同法域的待审概括所引用的完整摘录；只在未配置该法域检索词、词法未命中时补充。来源指纹和摘录均须匹配，不代表专业审校，不用于 `--accepted-only` |
| `hits.in_force_label/limitation` | 版本描述及资料限制；不能据此推断未知日期的适用性 |
| `hits.source_url` | 带 `start`、`end` 的原文地址 |
| `hits.map_url/cites` | 图谱定位及同一法律内已解析的引用 |
| `gaps` | 所查范围内的缺口；使用其 `sentence`，不推断法律不存在 |
| `cases` | 按检索范围匹配的待审案例，不能替代法条依据 |
| `trace/message` | 可解释的检索过程及结果说明 |
| `catalog` | 静态目录的题目指纹与当前题库一致时返回相对路径，否则为 null。指纹不校验摘录状态；最新材料以实际查询为准 |

核对器必须重取题目关联、来源、状态、哈希及字符范围，并复现当前页及其预算。引文及坐标须与保存的完整关联摘录一致，不允许裁剪后的子片段；这不认证原摘录已涵盖完整条文、条件或例外。`question_id` 必填；旧结果缺少完整 request 字段时重新查询，不可跨页或跨次拼入摘录、改写标签或伪造案例。案例的材料类型、完整性信号、来源线索和词法关联均需另外复核。

核对结果区分 `passed`、`partial`、`blocked`、`no_claims`。`passed` 只表示来源和引文机械核对通过，结论草稿仍未完成语义、条件及版本审校。退出码分别为通过 `0`，部分/拦截/空草稿 `2`，输入或运行错误 `1`。`--format json` 供程序读取，默认 Markdown 供阅读；诊断写入 stderr。

## 分步原文协议

`retrieve.py` 提供 `catalog`、`search`、`get`，均只读当前选定的法条库，不自动生成索引。目录采用 BM25 词法候选排名；原文搜索采用限定法域的完整字面短语匹配，仅取当前页正文；读取按条文ID直取窗口。候选得分不认证法律相关性。

完整 `request` 精确包含 `tool="retrieve"`、`operation`、完整 `question`、`keywords`、`sides`、`provision_id`、`start`、`length`、`limit`、`offset`、`match`、`company_type`、`as_of` 和 `byte_budget`。`sides` 可为 null，其他字段始终保留；公司类型和日期只作研究条件，不自动核验版本。三个操作均支持 `--args` JSON、文件或stdin，CLI与JSON冲突明确报错。

`scope.raw_searched` 是实际原文检索法域，`scope.resolved` 是问题摘录流程支持法域。`scope_coverage.raw_flow_supported` 表示本库登记有该法域法律来源，可使用原文入口，不表示当前条文存在、切题、审定或完整；分步入口仅统计较小的法律来源表，`raw_provision_count` 和 `stored_extract_count` 为 null、`counts_status=provisions_and_extracts_not_counted`，不在每次读取时扫描全库计数；`raw_only` 可以读原文，但不能宣称已覆盖标注问答。显式法域与原话冲突或关键词落在排除话题时阻塞，不扩大范围。

`catalog` 的 `questions` 是导航候选，`search` 的 `hits.material_type` 为 `raw_candidate`，只含来源定位片段。`get` 的材料为 `raw_provision`，`question_id=null`、`status=raw`、`status_label=原文（非审定解释）`、`cites=[]`；不带finding关联、不返回审定解释。连续窗口采用Python Unicode字符坐标，保留完整 `quote`、`quote_start`、`quote_end` 及实际核对过的 `body_sha256`。

`search`/`catalog` 通过 `pagination.next_offset` 续页，`get` 通过 `next_start` 续读；保持原请求其余字段不变。每页独立快照，不提供跨页来源不变的保证，更新后重新查询。默认12项、65536 UTF-8字节，最多50项；最多16个关键词，每词200字符；窗口1..8000字符、offset 0..10000。预算不足不截断原话、来源或账本，明确报错。

只有 `get` 完整结果可送原文来源核对。原文 claim 必须有 `provision_id`、完整 `quote`、`quote_start`、`quote_end`、`body_sha256`，全部等于同一次get的完整窗口；不得带非空 `question_id` 或 `finding_id`。核对器重新读取完整request，再直接核对源正文、法域、窗口及哈希；目录/搜索候选、子片段、移动窗口、改坐标、改范围和伪造标签均不能冒充证据。结果沿用 `status=ok` 加 `outcome=passed|partial|blocked|no_claims`；保留材料在 `extracts[].hit`，调用方statement不输出，所有专业审校和发布标志仍未通过。

原文阅读器地址为 `http://127.0.0.1:8092`，需先启动。研究预览可显示明确标记的草稿；`/read` 只显示已审定派生内容。原文检索命中本身不赋予法律结论发布资格。
