---
name: statute-compare
description: Research company, foreign-investment and related statutory questions from the local law-graph records. Let the Agent search the catalog, search literal source keywords, read provision windows and verify sources while preserving the full question and jurisdiction. Distinguish raw leads from reviewed extracts; report gaps and never present source checks as legal review. Use for 法条、公司法、股东权益对比、外商投资、条文对照、溯源 and related case research, not contract drafting or legislation news.
---

# 商事法律对照

只使用仓库脚本返回的材料。Agent 判断研究方向和是否切题；工具负责检索、读取和来源核对。机械核对不证明法律含义、适用条件、完整性或版本有效性，不生成确定性法律意见。

## 执行环境

在仓库根目录运行 `skill/statute-compare/scripts/` 中的脚本。安装副本不带数据库；数据库和原文根需按仓库说明另行取得。无需读取脚本或直接查数据库来回答法律问题。

脚本使用 `python3`；在 Windows 上如果 `python3` 不可用，改用本机 Python 3 的解释器路径。文件路径用仓库相对路径，不写死某台机器的绝对路径。

数据库默认读 `data/pilot.sqlite`；案例库取同一目录的 `cases.sqlite`。若项目包含 `data/demo.json`，请由用户先按 README 安装示例库。示例仅有中越两部法律的 9 条节选和 q5、q15、q29，不含案例、研究概括或完整静态目录；以 `retrieve.py catalog` 的实际返回为准。要使用当前研究预览（含新法和草稿），在命令前加 `LAW_GRAPH_DB=data/preview/pilot.sqlite`；也可用 `LAW_GRAPH_CASES` 指定案例库。预览库含待审草稿，不能当作已审定结论。

## 分步研究

每次调用都把完整原话原样传给 `--question`，不得截断或改写。关键词是检索视图，可以由 Agent 提取、翻译和细化，但不能替代原问题、改变主体或丢失排除项。保留法域、公司形式、日期及每个争点；有一项命中不表示全题已回答。

1. **搜目录**。用少量实质主题词检索候选，或不带关键词分页浏览。目录是导航，不是依据，也不自动指定题号。静态目录 `wiki/_index.md` 是可选快照，可能与当前库不同，以 `retrieve.py catalog` 为准。不要用相似标题替换用户的原话。缺少法域检索词时，`query.py` 可能返回 `match_basis=summary_cited_span` 的材料，即该题待审研究概括实际引用的原文摘录。必须核对它是否回答用户的具体问题，不能把概括当成审校结论。材料不足时，用完整原话和该法域原文关键词继续 `search`，不要把未命中解释成没有法律规定。

```bash
python3 skill/statute-compare/scripts/retrieve.py catalog --question "用户的完整原话" --keyword "专利" --limit 8
```

2. **搜原文**。按实际来源语言选完整字面短语；同一个请求可重复 `--keyword`，默认任一命中，`--match all` 要求全部命中。过长短语无结果时可细化关键词，再以原问题重新检索，不反复猜相邻题号。不得搜索用户排除的话题或法域。

```bash
python3 skill/statute-compare/scripts/retrieve.py search --question "用户的完整原话" --keyword "专利" --keyword "patent" --limit 8
```

3. **读条文**。候选片段不能提交为证据。宽泛词可能命中同部法律的行政条文，应按研究维度细化关键词，核对各法域是否讨论同一事项；不能直接采用排名第一条。先检查法律名称、条号和主题是否切题，再用候选的 `provision_id` 读取连续原文窗口。不得把专门银行规则当作一般公司法，不得把法律名或词法得分当作适用性结论。

```bash
python3 skill/statute-compare/scripts/retrieve.py get --question "用户的完整原话" --provision-id "返回的条文ID" --start 0 --length 2000
```

读取 `pagination.next_start` 继续读相邻窗口；需要上下文、条件及例外时先续读，再选择要核对的单次完整窗口。每个窗口单独保存与核对，不能跨页拼接。`search`/`catalog` 使用 `pagination.next_offset` 续页；保持原请求和筛选不变，只改 `--offset`。每页独立只读快照，来源变化时重新查询。

三个操作均支持 `--args` 内联 JSON、文件或 `-` 标准输入；字段见 [references/citation.md](references/citation.md)。默认每页12项、65536 UTF-8字节；最多50项、16个关键词，每词最多200字符；窗口最多8000 Unicode字符，offset最多10000。预算不足明确报错，不截短原话或引文；减小页数/窗口或显式增大预算。

### 范围和状态

先读 `scope`、`scope_coverage` 和 `intents`。`scope.raw_searched` 是原文检索法域；`scope.resolved` 是既有问题摘录流程的法域，两者不同。原句未点名法域时默认七法域；核对 `scope.requested` 是否包含用户点名的全部法域，未识别的国家不能默许替换成默认七国。显式法域与原句冲突会阻塞，不能静默覆盖。重复 `--side` 或逗号列表可显式限定，但不得为求结果删除未支持法域。

问题摘录流程支持 `cn kr in sa mm th vn`；原文收录范围更广。美国等 `raw_only` 法域可用分步原文检索，不能据此宣称已有对应审定解释或已经完成跨法域比较。美国公司权益问题还须核实州别、公司形式和版本；资料不足就说明缺口。

`--company-type` 和 `--as-of` 保留用户条件，不自动筛出有效历史版本。`candidates_available` 只表示目录/词法候选；`raw_material_available` 只表示取得原文窗口。`task_coverage` 的语义、条件例外和版本均未核验，`publishable` 为 false。`no_match` 不表示该法域没有规定，`needs_clarification` 不得补写规则。材料不足时说明实际检索词和缺口，并针对必要条件询问用户，不要求先选目录题才能研究。

## 完整开发预览库示例（演示包仅适用第一例）

示例只演示工具调用顺序；问题原话、主体、公司类型和日期要换成用户实际的表述。

1. 中越股东会、董事会权限：

```bash
python3 skill/statute-compare/scripts/query.py \
  --question "中国和越南的股东会和董事会分别决定哪些事项？" --id q5 --side cn --side vn
```

2. 韩国个人信息出境条件：

```bash
python3 skill/statute-compare/scripts/retrieve.py search \
  --question "韩国把个人信息提供给境外，处理者必须先满足什么条件？" \
  --keyword "개인정보" --keyword "국외" --side kr --limit 8
```

3. 越南和泰国有限公司股东责任：

```bash
python3 skill/statute-compare/scripts/query.py \
  --question "越南和泰国的有限责任公司股东对公司的债务承担什么责任？" --id q29 --side vn --side th
```

每次检索后都用 `retrieve.py get` 读取连续原文窗口；提交引用前用 `check.py` 按完整查询结果核对。没有切题原文时报告缺口，不补写规则，不把原文命中写成法律结论。

## 原文来源核对

保存一次 `get` 的完整 stdout 为 `query.json`，包括 `request`、范围和全部元数据。每项原文 claim 逐字复制同一次窗口，不允许裁剪、移动坐标或跨次拼入材料。

```json
{
  "claims": [
    {
      "provision_id": "此次get返回的条文ID",
      "quote": "逐字复制完整hits.quote",
      "quote_start": 0,
      "quote_end": 20,
      "body_sha256": "逐字复制hits.body_sha256"
    }
  ]
}
```

示例坐标须替换为实际返回值。原文 claim 不带题号或 finding_id；它没有审定问题关联。`catalog`/`search` 结果不能通过该核对流程。可选 `statement` 只作为待审草稿，核对器不输出它。

```bash
python3 skill/statute-compare/scripts/check.py --query query.json --draft draft.json
python3 skill/statute-compare/scripts/check.py --query query.json --draft draft.json --format json
python3 skill/statute-compare/scripts/check.py --bundle bundle.json
```

`bundle.json` 为 `{"query": <完整查询结果>, "claims": [...]}`。核对器按完整请求重新读取可信原文，不信调用方标签、来源或范围；不要删除 request 绕过核对。只展示 stdout 中保留的引文及其来源、原文状态和覆盖说明；被拦截内容不能重述为法律结论。stderr 是诊断，不作为回答。

退出码0仅表示提交引文的来源机械核对通过；2表示部分、拦截或空草稿；1表示输入或运行错误。任何退出码都不表示专业法律审校完成。

## 既有标注摘录入口

用户点名题号，或研究确定需要查该目录题的标注材料时，可用旧入口；仍保留原话和法域。题号冲突、未识别争点和未支持法域不能因显式题号而消失。

```bash
python3 skill/statute-compare/scripts/query.py --question "用户的完整原话"
python3 skill/statute-compare/scripts/query.py --id q29 --question "用户的完整原话" --side cn --side kr
```

旧入口只查题目预关联摘录；自然问句无结果时用分步检索，不换相邻题充数。宽泛股东权益、公司治理问题可能返回 `overviews`：按固定目录维度组织已返回材料，保留逐维度、逐法域缺口；目录维度不是完整权利清单，利润分配前补亏、公积金不能冒充一般分红权。

旧结果 claim 必须有 `question_id`、`provision_id` 和完整 `quote`，只复制同一页 `hits` 的已关联摘录，再运行同一个核对器。`--accepted-only` 只取已审定摘录；待审摘录和案例不能提升状态。每题每法域最多五条，默认每页最多50项，案例共用预算；按 `pagination.next_cursor` 续取，保留完整原请求，不改游标、不跨页拼入引文。失效时重新查询首页。

### 预览库综合概括

预览查询的 `research_summaries` 是逐目录题、逐法域的模型研究草稿，不是完整用户问题的法律结论。按返回的题号与法域读取声明和连续原文证据；不得把概括文字当作原文交给 `check.py`。

```bash
LAW_GRAPH_DB=data/preview/pilot.sqlite python3 skill/statute-compare/scripts/summary.py --id q29 --side cn --limit 10
```

按 `pagination.next_cursor` 用 `--cursor` 续读，保持题号、法域和预算不变。来源或目录范围改变时游标失效；`unavailable` 只表示没有当前可用概括，不表示没有规定。整体按 UTF-8 字节预算返回完整声明及证据，不截短原文。`--accepted-only` 查询不消费这些草稿。案例的模型争点关系同样不是事实可比性或适用性审定。

## 材料边界

案例保持数据库审核状态，不能替代法条；不补造案号、不把旧条号直接对应现行公司法。缺材料只使用工具返回的缺口说明，不推断法律不存在。跨法域不比较效力高低，`q8` 不在目录对照范围内。

用户要求起草、改写或审查合同、章程、决议时，不生成条款；仅返回与原话实际相关且通过来源核对的研究材料。未取得切题原文时不补写规则，主体、日期及适用条件不足时明示待复核。
