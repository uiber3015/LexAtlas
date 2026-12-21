# 法域经纬 · LexAtlas

<a id="readme-language-switch"></a>

[中文](#user-content-chinese-readme) · [English](#user-content-english-readme)

<details name="readme-language" open>
<summary>中文</summary>

<a id="chinese-readme"></a>

LexAtlas 是一款在本机运行的跨法域商事法律研究工具。企业法务和研究人员可以围绕同一个问题并排阅读不同法域的条文，沿摘录核对原文，把查到的依据和仍需补查的事项交给下一位复核人。

[观看演示](#演示视频) · [快速运行](#运行) · [跟着截图试一次](#三步演示) · [Agent 与命令行](#agent-与命令行) · [使用说明](docs/使用说明.md) · [资料来源](SOURCES.md)

![法域经纬首页，右侧展示中越两国股东责任的对照样例](docs/screenshots/home.png)

## 场景：总部批了，越南子公司就能签约吗？

一家中国企业准备为越南子公司采购生产线。总部已经批准预算，当地团队问：“签合同之前，子公司还要开什么会？”

法务首先要分清总部的内部审批和子公司自己的决策程序。即使两份材料都提到董事会，也要看条文针对哪种公司、章程有没有另作安排，以及签约当天适用哪个版本。下面用这项任务演示如何整理依据，**不是客户案例或法律结论**。

## 演示视频

**3 分 10 秒 · 中文配音与字幕。** 从越南子公司的内部审批问题开始，演示检索、中越条文对照、原文核对和研究草稿导出。

https://github.com/user-attachments/assets/a3627e80-8296-45c1-a1fb-49e7376cdea1

[下载视频](docs/video/LexAtlas-demo-online.mp4?raw=true) · [高清原片](docs/video/LexAtlas-demo-1080p.mp4?raw=true) · [中文字幕](docs/video/LexAtlas-demo.zh-CN.srt?raw=true)

## 运行

需要 **Python 3.10 或更高版本**和现代浏览器。网页和本地检索脚本只用 Python 标准库，不需要安装第三方包、注册账号或配置模型密钥。

下载并解压仓库，或克隆后进入项目根目录：

```bash
git clone https://github.com/uiber3015/LexAtlas.git
cd LexAtlas
```

第一次运行以下两条命令，安装随仓库提供的完整法规库和案例库。请预留至少 350 MB 可用空间。Windows 可将 `python3` 换成 `python`。

```bash
python3 tools/install_demo.py
python3 app/viewer.py
```

打开 [本机首页](http://127.0.0.1:8092/) 点击「开始研究」，或直接进入 [研究工作台](http://127.0.0.1:8092/workspace)。运行期间保持终端打开，按 `Ctrl+C` 停止。以后只需运行第二条命令。

打开[法规原文](http://127.0.0.1:8092/library)，应看到 **21 个法域、380 份法律文件、94,256 条原文**。快照另含 158 道研究问题（157 道在用）和 225 条案例记录；问题对照覆盖其中七个法域。收录不代表法规已齐全、现行有效或已审定。

首页、工作台和隐私政策支持中英文切换。研究问题和标注保持原样，建议用中文提问，用源语言检索法条。

<details>
<summary>安装失败，或者只显示中国和越南？</summary>

- 默认安装读取 `data/pilot.full.xz` 和 `data/cases.full.xz`，校验后恢复两份 SQLite 文件。缺少任一压缩包或校验失败时会报错，不会改装成样本。
- 安装程序不会覆盖已有数据库。从旧样本版升级时，请在新克隆或新解压的目录安装，再从新目录启动；不要删除原库。
- 确认没有设置 `LAW_GRAPH_DB`、`LAW_GRAPH_CASES`，以免读到其他数据库。阅读器仅供本机使用，不要直接暴露到公网。固定中越样本保留给测试，也可在独立目录执行 `python3 tools/install_demo.py --sample` 复现下方截图。

</details>

## 三步演示

截图取自中越样本，操作方式与完整库一致，但完整库可能返回更多材料。

1. **输入问题，记录已知条件。** 在工作台保留“中国”和“越南”，输入下面的问题。展开「补充范围与条件（选填）」，填写公司类型“有限责任公司”和查明日期 `2026-12-20`，点击「查找对照材料」。

   > 中国和越南的股东会和董事会分别决定哪些事项？

   ![工作台中已填写完整问题、公司类型和查明日期，右侧选择中国与越南](docs/screenshots/workspace.png)

2. **对照材料，检查公司类型。** 找到中国《公司法》第五十九条，点击该条下方的「收藏资料」，再点击问题标题中的「查看法域对照」。

   左侧是中国《公司法》第五十九条、第六十七条，右侧是越南《企业法》第 138、153 条。留意右栏的中文提示：**这里收录的是越南股份公司条文，不能直接用于本例的有限责任公司。** 公司类型和日期只作为检索条件记录，不会自动筛出适用版本。

   ![条文对照页，中国第五十九条和越南第 138 条并排显示，越南一栏提示公司类型限制](docs/screenshots/compare.png)

   点击第五十九条下方的「查看原文与出处」，黄色高亮标出摘录在库内原文中的位置。核对上下文后，仍须根据[来源记录](SOURCES.md)核实官方文本和版本。

   <details>
   <summary>查看原文定位截图</summary>

   ![中国公司法第五十九条原文页，黄色高亮显示引用范围](docs/screenshots/article.png)

   </details>

3. **打开资料夹，导出研究草稿。** 在顶部导航点击「资料夹」。首次试用时应显示刚才收藏的第五十九条。选 Markdown 方便同事阅读，选 JSON 方便后续程序处理。

   ![资料夹中已选一条证据，可查看原文与定位，或导出 Markdown 和 JSON 草稿](docs/screenshots/export.png)

   打开导出文件，检查原始问题、公司类型、日期和条文编号 `cn-company-59` 是否保留。建议从检索结果页收藏，这样能一并记录当时的范围和缺口；如果从其他入口收藏，未记录的条件可能显示为“未知”。

**交接时可以这样写：** 已定位中国《公司法》第五十九条，供核对股东会职权。越南侧现有摘录针对股份公司，尚不能回答该子公司的审批问题。请补查适用于该公司类型的越南法规、子公司章程及采购授权文件，再由当地专业人员复核。

这是研究人员补写的交接示例。导出文件保留页面记录，即使其中的缺口列表为空，也不表示已经解决了公司类型不符的问题。

## 实际能力

| 想做什么 | 从哪里开始 | 可以核对什么 |
| --- | --- | --- |
| 比较决策权限 | 问题目录 `q5` | 股东会与董事会的相关条文、公司类型提示 |
| 继续查表决程序 | 问题目录 `q15` | 出席与表决要件的相关摘录 |
| 换一个问题试用 | 问题目录 `q29` | 股东对公司债务承担责任的相关材料 |
| 追查引文 | 法规原文、条文图谱 | 引用位置、相邻文本和已记录的关联 |
| 交接研究 | 资料夹 | Markdown / JSON 草稿、原始问题及待复核事项 |

<details>
<summary>从条文图谱浏览中国《公司法》</summary>

打开「条文图谱」，选择「中国」，点击「公司法」节点。图中可查看样本收录的四条原文及相关问题。连线用于导航，不代表两国制度等价。

![条文图谱中的中国公司法、四条样本条文和三个研究问题](docs/screenshots/map.png)

</details>

## Agent 与命令行

安装数据库后，不启动网页也能运行 `statute-compare`。在项目根目录执行：

```bash
python3 skill/statute-compare/scripts/query.py --question "中国和越南的股东会和董事会分别决定哪些事项？" --id q5 --side cn --side vn
```

输出为 JSON。可用 `provision_id` 定位条文，用 `quote`、`quote_start` 和 `quote_end` 核对原文片段。`materials_available` 只表示取得了材料。

要接入 Agent，请打开本机页面的「Agent / Skill」，或查看 [Skill 操作说明](skill/statute-compare/SKILL.md) 和 [引文核对格式](skill/statute-compare/references/citation.md)。安装 Skill 不会复制数据库。若使用云端模型，请先确认服务商的数据处理规则，再决定是否提供研究材料。

## 研究资料与成果交接

- **多法域研究入口。** 法规原文覆盖 21 个法域，问题对照支持中国、韩国、印度、沙特、缅甸、泰国和越南。
- **引文与原文相互衔接。** 从问题摘录直接查看条文原文、引用位置和来源记录，方便核对上下文，为进一步研究和专业复核整理依据。
- **研究成果便于交接。** 在本机资料夹集中收藏材料，导出 Markdown 或 JSON 研究草稿，保留问题背景与条文定位，方便同事接续研究。

<details>
<summary>查看数据范围与研究使用说明</summary>

样本范围和来源版本分别见[数据说明](data/README.md)与[来源记录](SOURCES.md)；法律适用与复核要求见[研究使用边界](LIMITATIONS.md)。

资料夹保存在当前浏览器，清理浏览器数据前请先导出。导出草稿中的本机链接需要接收方运行相同资料库才能打开。

</details>

## 目录

| 路径 | 用途 |
| --- | --- |
| `app/` | 网页阅读器、检索、条文图谱与资料夹 |
| `data/` | 完整法规与案例库归档、固定中越样本和数据说明 |
| `skill/statute-compare/` | Agent 操作说明、命令行检索及引文核对 |
| `tools/` | 完整库与样本安装；源码包还包含独立打包工具 |
| `docs/` | [使用说明](docs/使用说明.md)和界面截图 |
| `tests/` | 源码包中的公开回归测试 |

<details>
<summary>开发者：运行测试和重新打包</summary>

在含 `tests/` 的源码包根目录执行。JavaScript 测试另外需要 Node.js，运行网页无需 Node.js。

```bash
python3 -B -m unittest discover -s tests -q
node --test tests/test_map.js tests/test_research.js
```

公开测试会在临时目录安装中越样本，检验检索和引文核对。运行 `python3 -B tools/stage_demo.py --source` 可在 `data/staging/` 下生成独立源码目录；省略 `--source` 则不附带测试和打包脚本。两种包均包含完整库归档和固定样本，不复制解压后的数据库、开发目录或 Git 历史。

</details>

## 许可与联系

代码采用 [MIT 许可](LICENSE)，派生标注采用 [CC BY 4.0](LICENSE-DATA)。法律文本适用各自发布方的条款，详见[来源与许可说明](SOURCES.md)。

问题反馈和使用场景交流：[202383015@uibe.edu.cn](mailto:202383015@uibe.edu.cn)。请勿在公开反馈中附上客户资料或未经脱敏的研究草稿。

[回到语言选择](#user-content-readme-language-switch)

</details>

<details name="readme-language">
<summary>English</summary>

<a id="english-readme"></a>

## Cross-border business law research

LexAtlas is a local research workspace for in-house counsel and legal researchers. Compare materials across jurisdictions, trace excerpts to the original provisions, and share a research draft that shows what you found and what still needs checking.

[Watch the demo](#demo-video) · [Quick start](#quick-start) · [Try the sample](#three-step-walkthrough) · [Agent and command line](#agent-and-command-line)

![LexAtlas English homepage with the Chinese and English language switch in the header](docs/screenshots/home.en.png)

### A practical question: Headquarters approved the purchase. Can the Vietnamese subsidiary sign?

A Chinese manufacturer is buying a production line for its Vietnamese subsidiary. Headquarters has approved the budget. The local team still needs to know who approves the contract, how they vote, and who can sign.

Use LexAtlas to find the relevant provisions in each jurisdiction, check which company types they cover, and tell local counsel what still needs verification. This is an illustrative scenario, not a client case or a legal conclusion.

### Demo video

**3 minutes 10 seconds, with English narration and captions.** Follow the Vietnamese subsidiary example in the English workspace, from the first search to a research draft for local counsel. The legal texts stay in their original languages.

https://github.com/user-attachments/assets/f15e437d-9b1b-4c66-9919-c8cb73f1e73a

[Download the video](docs/video/LexAtlas-demo.en-online.mp4?raw=true) · [English captions (SRT)](docs/video/LexAtlas-demo.en.srt)

### Quick start

You need **Python 3.10 or later** and a modern browser. The local application uses the Python standard library. You do not need a model account or API key.

```bash
git clone https://github.com/uiber3015/LexAtlas.git
cd LexAtlas
python3 tools/install_demo.py
python3 app/viewer.py
```

On Windows, use `python` if `python3` is not available. The installer restores the full statute and case databases from the archives in `data/`. Allow at least 350 MB of free space. It won't replace an existing database, including the previous two-jurisdiction sample. To upgrade from that sample, run the commands in a fresh checkout or extracted archive.

Open the [English homepage](http://127.0.0.1:8092/en) or the [Chinese homepage](http://127.0.0.1:8092/). Use the language link in the header to switch. Keep the terminal open while using the viewer; press `Ctrl+C` to stop it.

### Languages and data in V1

The homepage, [research workspace](http://127.0.0.1:8092/en/workspace), and privacy policy are available in English and Chinese. Use Chinese for research questions and source-language keywords for provision search. The underlying records have not been translated or reannotated.

The [source library](http://127.0.0.1:8092/en/library) should show **21 jurisdictions, 380 legal instruments, and 94,256 provision records**. The snapshot also contains 158 research questions (157 active) and 225 case records. Question-based comparison covers seven jurisdictions. See the [dataset notes](data/README.md) and [source records](SOURCES.md) for scope and known limitations.

### Three-step walkthrough

The screenshot uses the small China and Vietnam sample. The same workflow works with the full databases, which may return more materials. To reproduce the sample in a separate clean copy, run `python3 tools/install_demo.py --sample` instead of the default installation.

1. **Find the materials.** In the workspace, keep China and Vietnam selected. Enter `中国和越南的股东会和董事会分别决定哪些事项？` (Which matters are decided by the shareholders’ meeting and the board of directors in China and Vietnam?). Under **Scope and conditions (optional)**, enter `Limited liability company` and set the research date to `2026-12-20`. Select **Find comparison materials**.
2. **Compare the provisions.** Use **Save evidence** under China’s Company Law Article 59, then select **Open jurisdiction comparison**. The Vietnamese excerpts concern joint-stock companies and do not resolve the approval question for a Vietnamese limited liability company. Select **View original text and source** under Article 59 to locate the excerpt in the original text. The recorded company type and date do not filter the law by applicability or version.
3. **Hand off the research.** Open **Saved materials** and export your selection as Markdown or JSON. Check that the draft includes the original question, company type, date, and `cn-company-59`. Record what still needs checking: the Vietnamese rules for the actual company type, the subsidiary’s charter, and any purchasing authorization.

![China and Vietnam comparison in the English interface, with legal texts in their original languages](docs/screenshots/compare.en.png)

### Agent and command line

After installing the databases, run the following from the project root. The viewer does not need to be running.

```bash
python3 skill/statute-compare/scripts/query.py --id q5 --side cn --side vn
```

Each hit identifies the provision and the location of the quote. `materials_available` means the tool found materials; it does not mean a legal conclusion has been verified. See the [local Skill instructions](skill/statute-compare/SKILL.md) and [citation check format](skill/statute-compare/references/citation.md) (in Chinese).

### License and contact

The code is licensed under [MIT](LICENSE), and derived annotations under [CC BY 4.0](LICENSE-DATA). See [source and license notes](SOURCES.md) for the legal texts and [research limitations](LIMITATIONS.md) before relying on the materials.

For feedback, email [202383015@uibe.edu.cn](mailto:202383015@uibe.edu.cn). Please keep client material and unredacted research drafts out of public reports.

[Back to language selection](#user-content-readme-language-switch)

</details>
