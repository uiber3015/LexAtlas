"""Commercial product homepage with read-only collection statistics."""
from __future__ import annotations

import html
import sqlite3


CONTACT_EMAIL = "202383015@uibe.edu.cn"

# Product question-comparison scope, not the broader original-text collection.
QUESTION_JURISDICTIONS = (
    ("cn", "中国"), ("kr", "韩国"), ("in", "印度"), ("sa", "沙特"),
    ("mm", "缅甸"), ("th", "泰国"), ("vn", "越南"),
)
TASKS = (
    ("q5", "内部决策权限", "提交事项前，先查股东会与董事会的权限依据。"),
    ("q15", "股东表决机制", "围绕出席与表决要件，整理需要核对的条文。"),
    ("q17", "管理人员关联交易", "查找董事、高管与公司交易的批准依据。"),
    ("q21", "代表与签署权限", "签署前，核对代表权限及行为后果的研究材料。"),
)


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


ENGLISH_TASKS = {
    "q5": ("Decision-making authority", "What does the shareholders’ meeting decide, and what does the board decide?",
           "Find the provisions that allocate authority before submitting a proposal."),
    "q15": ("Shareholder voting", "What are the quorum and voting requirements?",
            "Identify the provisions governing attendance and votes."),
    "q17": ("Related-party transactions", "Who approves transactions involving directors or executives?",
            "Find the approval rules for transactions between the company and its officers."),
    "q21": ("Representation and signing", "Who can represent the company and sign on its behalf?",
            "Find the rules on authority and the consequences of acting on the company’s behalf."),
}
ENGLISH_COUNTRIES = ("China", "South Korea", "India", "Saudi Arabia", "Myanmar", "Thailand", "Vietnam")


def landing(conn: sqlite3.Connection, *, english: bool = False) -> str:
    """Return complete HTML using SELECTs only; do not close or mutate conn."""
    jurisdictions, instruments = conn.execute(
        "SELECT count(DISTINCT jurisdiction), count(*) FROM instrument"
    ).fetchone()
    provisions = conn.execute("SELECT count(*) FROM provision").fetchone()[0]
    questions = conn.execute(
        "SELECT count(*) FROM question WHERE id != ?", ("q8",)
    ).fetchone()[0]
    question_texts = dict(conn.execute(
        "SELECT id, text FROM question WHERE id IN (?, ?, ?, ?, ?)",
        ("q29", "q5", "q15", "q17", "q21"),
    ).fetchall())
    has_sample = "q29" in question_texts
    sample_href = "/q/q29?a=cn&amp;b=vn" if has_sample else "/workspace"
    no_sample = "暂无对照样例，先进入研究工作台"
    scenes = [("compare", sample_href, "股东要为公司债务负责吗？" if has_sample else "从研究问题到原文证据",
               "打开法域对照" if has_sample else no_sample)]
    if conn.execute("SELECT 1 FROM provision WHERE id = 'cn-company-4'").fetchone():
        scenes.append(("article", "/p/cn-company-4", "核对股东出资责任的原文", "查看《公司法》第四条"))
    if conn.execute("SELECT 1 FROM instrument i JOIN provision p ON p.instrument_id = i.id "
                    "WHERE i.jurisdiction = 'vn' LIMIT 1").fetchone():
        scenes.append(("library", "/realm/vn", "设立越南子公司，要查哪些法规？", "浏览越南法规"))
    if english:
        scene_copy = {
            "compare": ("Are shareholders liable for company debts?", "Open the comparison") if has_sample
                       else ("From a research question to source material", "Open the workspace"),
            "article": ("Check the original wording on shareholder liability", "Open Article 4"),
            "library": ("Which laws should you consult when setting up a Vietnamese subsidiary?", "Browse Vietnamese laws"),
        }
        scenes = [(kind, href, *scene_copy[kind]) for kind, href, _, _ in scenes]
    loading = "Loading workspace preview…" if english else "正在加载工作台预览…"
    scene_label = "Scene" if english else "场景"
    scene_colon = ": " if english else "："
    slides = "".join(
        f'<div class="lg-slide lg-slide-{kind}" id="scene-{index}" role="group" aria-label="{index} / {len(scenes)}">'
        '<div class="lg-screen" aria-hidden="true" inert><div class="lg-screen-frame">'
        f'<span>{loading}</span></div></div>'
        f'<a class="lg-scene-link" href="{href}" draggable="false"><strong>{title}</strong>'
        f'<span>{action} <span aria-hidden="true">↗</span></span></a></div>'
        for index, (kind, href, title, action) in enumerate(scenes, 1)
    )
    pagination = "".join(
        f'<button type="button" aria-controls="scene-{index}" aria-label="{scene_label} {index}{scene_colon}{_esc(title)}"></button>'
        for index, (_, _, title, _) in enumerate(scenes, 1)
    )
    comparison_count = _esc(len(QUESTION_JURISDICTIONS))
    stats = (
        ("jurisdictions", jurisdictions, "个法域", "原文资料收录", "Jurisdictions with source texts"),
        ("instruments", instruments, "份文件", "法律文件", "Legal instruments"),
        ("provisions", provisions, "条记录", "可定位的原文", "Source text records"),
        ("questions", questions, "个问题", "已整理的问题入口", "Research questions"),
    )
    statistics = "".join(
        f'<div class="lg-stat"><dt><span data-count="{key}">{value:,}</span>'
        f'<span class="lg-stat-unit">{unit if not english else ""}</span></dt>'
        f'<dd>{label_en if english else label_zh}</dd></div>'
        for key, value, unit, label_zh, label_en in stats
    )
    if english:
        return _english_landing(slides, pagination, statistics, sample_href, question_texts)
    task_links = "".join(
        f'<a class="lg-task" href="/q/{_esc(qid)}?a=cn&amp;b=vn">'
        f'<span class="lg-task-number">{_esc(format(index, "02d"))}</span>'
        f'<span class="lg-task-content"><span class="lg-task-label">{_esc(title)}</span>'
        f'<h3>{_esc(question_texts[qid])}</h3><p>{_esc(description)}</p>'
        '<span class="lg-task-scope">打开问题 · 可切换对照法域</span></span>'
        '<span class="lg-task-arrow" aria-hidden="true">↗</span></a>'
        for index, (qid, title, description) in enumerate(TASKS, 1)
        if qid in question_texts
    )
    scenario_entries = []
    for qid, title, _ in (TASKS[0], TASKS[1], TASKS[3]):
        if qid in question_texts:
            href, label = f"/q/{qid}?a=cn&amp;b=vn", question_texts[qid]
        else:
            href, label = "/workspace", "目录暂无该问题，进入工作台查找资料"
        scenario_entries.append(
            '<li>'
            f'<span class="lg-scenario-topic">{_esc(title)}</span>'
            f'<a class="lg-text-link" href="{href}"><span class="lg-link-label">{_esc(label)}</span>'
            '<span aria-hidden="true">→</span></a></li>'
        )
    scenario_links = "".join(scenario_entries)
    countries = "".join(
        f'<li><span class="lg-country-code" aria-hidden="true">{_esc(code.upper())}</span>'
        f'<span>{_esc(name)}</span></li>'
        for code, name in QUESTION_JURISDICTIONS
    )
    return f'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="法域经纬 · LexAtlas，面向出海法务与法规研究的商事法律对照服务。在研究工作台对照多法域资料、追溯原文，或通过 statute-compare Skill 接入 Agent，检索条文并核对引用来源。">
<meta name="theme-color" content="#173447">
<title>法域经纬 · LexAtlas · 面向研究者与 Agent 的商事法律对照</title>
<link rel="icon" href="/icon.png" type="image/png">
<link rel="alternate" hreflang="en" href="/en">
<link rel="stylesheet" href="/landing.css">
<script src="/landing.js" defer></script>
</head>
<body class="lg-landing">
<a class="lg-skip" href="#main">跳到主要内容</a>
<header class="lg-header">
  <div class="lg-container lg-header-inner">
    <a class="lg-brand" href="/" aria-label="法域经纬 LexAtlas 首页">
      <img src="/icon.png" width="40" height="40" alt="">
      <span>法域经纬<small>LexAtlas</small></span>
    </a>
    <div class="lg-languages" role="group" aria-label="界面语言">
      <span class="lg-language-current" aria-current="page">中文</span>
      <a class="lg-language" href="/en" lang="en" hreflang="en">English</a>
    </div>
    <button class="lg-menu-toggle" type="button" aria-expanded="false" aria-controls="landing-nav" hidden>
      <span>导航</span><span class="lg-menu-lines" aria-hidden="true"></span>
    </button>
    <nav id="landing-nav" class="lg-nav" aria-label="主导航">
      <a href="#scenario">使用场景</a>
      <a href="#capabilities">产品能力</a>
      <a href="/guide/agents">Agent / Skill</a>
      <a href="#coverage">数据范围</a>
      <a class="lg-button lg-button-small" href="/workspace">进入工作台 <span aria-hidden="true">↗</span></a>
    </nav>
  </div>
</header>
<main id="main" tabindex="-1">
  <section class="lg-hero" aria-labelledby="hero-title">
    <div class="lg-container lg-hero-grid">
      <div class="lg-hero-copy">
        <p class="lg-eyebrow"><span aria-hidden="true"></span> 面向出海法务与法规研究</p>
        <h1 id="hero-title"><span class="lg-title-line">跨法域商事法律对照</span><span class="lg-highlight">让研究有据可查。</span></h1>
        <div class="lg-hero-description"><p>围绕同一商事问题，对照多法域资料，追溯原文依据。</p><p>你可以在工作台独立研究，也可以通过 Skill 接入 Agent，完成资料检索与引用来源核对。</p></div>
        <div class="lg-hero-modes" aria-label="两种使用方式"><span>个人研究工作台</span><a href="/guide/agents">Agent + Skill <span aria-hidden="true">↗</span></a></div>
        <div class="lg-actions">
          <a class="lg-button" href="/workspace">开始研究 <span aria-hidden="true">↗</span></a>
          <a class="lg-text-link" href="{sample_href}">{'查看样例' if has_sample else no_sample} <span aria-hidden="true">→</span></a>
        </div>
        <p class="lg-hero-note">本机研究预览 · 资料与模型草稿须经专业复核</p>
      </div>
      <section id="scene-preview" class="lg-product-preview" aria-label="工作台使用场景" aria-roledescription="轮播">
        <div class="lg-slides">{slides}</div>
        <div class="lg-scene-controls" hidden>
          {pagination}
        </div>
      </section>
    </div>
  </section>
  <section class="lg-data-strip" aria-label="当前资料库规模">
    <div class="lg-container">
      <dl class="lg-statistics">{statistics}</dl>
      <p class="lg-data-note">按当前资料库实际记录统计。原文收录范围与七法域问题对照范围不同，不代表法规完整覆盖或内容已审定。</p>
    </div>
  </section>
  <section id="scenario" class="lg-section lg-scenario" aria-labelledby="scenario-title" tabindex="-1">
    <div class="lg-container">
      <div class="lg-section-heading"><div><p class="lg-eyebrow">IN PRACTICE / 出海法务的一项具体工作</p><h2 id="scenario-title"><span>海外工厂买生产线，</span><span>总部批了，就能签吗？</span></h2></div><p>难点不只是找到一条法律，而是分清总部的内部审批与当地公司的法定程序。</p></div>
      <div class="lg-scenario-grid">
        <div class="lg-scenario-story">
          <p class="lg-scenario-lede">中国制造企业的越南子公司要采购生产线。总部已批预算，供应商希望下周签约，业务负责人问法务：</p>
          <blockquote class="lg-scenario-brief">“当地公司由谁批准、如何表决、谁来签署？请在周五前列出依据和需当地律师确认的事项。”</blockquote>
          <p>只拿总部的审批模板，无法确认当地程序；只看一份中文译文，又难以核对条文条件与例外。公司类型、章程安排和所问日期，都需要结合原文上下文确认。</p>
          <ul class="lg-scenario-links" aria-label="采购事项需要分别核对的研究问题">{scenario_links}</ul>
          <p class="lg-scenario-entry-note">示例从中越材料开始，可在问题页切换法域。问题目录不是完整尽调清单，合同、章程与交易事实仍须另行核对。</p>
          <p class="lg-scenario-disclaimer">使用场景示意，不是客户案例或法律结论。</p>
        </div>
        <aside class="lg-scenario-delivery" aria-labelledby="scenario-delivery-title">
          <p class="lg-eyebrow">RESEARCH OUTPUT / 交付的不只是一句回答</p>
          <h3 id="scenario-delivery-title">给负责人和当地律师的<br>依据与待核事项清单</h3>
          <dl>
            <div><dt><span>01</span> 把事项拆成可查的问题</dt><dd>分别查决策权限、表决机制与签署权限，不把总部批准视为当地程序已经完成。</dd></div>
            <div><dt><span>02</span> 每份材料能回到原文</dt><dd>对照相关法域的摘录与原文，保留条文位置、来源与原记录审核状态，减少只有译文、没有出处的判断。</dd></div>
            <div><dt><span>03</span> 没有查明的，明确留下</dt><dd>记录公司类型与查明日期；保留页面已记录的材料缺口。章程要求、具体权限及版本适用性，交由当地专业人员复核。</dd></div>
          </dl>
          <p class="lg-scenario-delivery-note">从检索结果加入证据，可保留完整问题、已填写条件与页面记录的缺口；直接从问题页或原文页加入，可能没有完整检索上下文。未记录的上下文标为未知，导出为 Markdown / JSON 研究草稿。</p>
          <a class="lg-text-link" href="/workspace">开始整理这项研究 <span aria-hidden="true">→</span></a>
        </aside>
      </div>
    </div>
  </section>
  <section id="capabilities" class="lg-section lg-capabilities" aria-labelledby="capabilities-title" tabindex="-1">
    <div class="lg-container">
      <div class="lg-section-heading"><div><p class="lg-eyebrow">PRODUCT / 产品能力</p><h2 id="capabilities-title"><span>不止搜到法条，</span><span>更要看清问题与依据。</span></h2></div><p>将研究问题、跨法域材料与原文位置连接起来。你和 Agent 都能沿来源继续核对，而不是止步于一段没有出处的回答。</p></div>
      <div class="lg-capability-layout">
        <div class="lg-feature-list">
          <article class="lg-feature"><span class="lg-feature-number">01</span><div><h3>完整问题与范围识别</h3><p>保留完整输入，分项查看问题和识别法域；不支持的范围与待确认项明确显示。</p></div></article>
          <article class="lg-feature"><span class="lg-feature-number">02</span><div><h3>七法域问题对照</h3><p>围绕同一问题查看不同法域的研究材料，区分已有摘录、待审内容与材料缺口。</p></div></article>
          <article class="lg-feature"><span class="lg-feature-number">03</span><div><h3>原文定位与版本限制</h3><p>从摘录进入对应条文，核对高亮位置；同时查看资料来源与已知版本限制。</p></div></article>
          <article class="lg-feature"><span class="lg-feature-number">04</span><div><h3>关系图谱辅助阅读</h3><p>查看法律文件与条文的包含、引用关系，沿相关条文继续阅读，不将关联推断为法律结论。</p></div></article>
          <article class="lg-feature"><span class="lg-feature-number">05</span><div><h3>资料夹清单与本地导出</h3><p>把证据加入资料夹，保留原文定位与待审状态，导出 Markdown / JSON 供后续复核。</p></div></article>
          <article class="lg-feature"><span class="lg-feature-number">06</span><div><h3>Agent Skill 接入</h3><p>通过本地 Skill 搜目录、检索原文、读取条文窗口并核对引用来源；返回结构化材料、范围与缺口。</p></div></article>
        </div>
        <div class="lg-evidence-board">
          <div class="lg-board-head"><span class="lg-eyebrow">EVIDENCE FIRST</span><h3>从问题到证据，每一步都能回看。</h3></div>
          <div class="lg-source-path"><span>研究问题</span><span>法域与法律文件</span><span>条款与原文位置</span></div>
          <div class="lg-source-detail"><span class="lg-ui-label">保留定位结构</span><dl><div><dt>来源</dt><dd>法域 / 法律文件 / 条款</dd></div><div><dt>位置</dt><dd>原文起止位置 / 摘录</dd></div><div><dt>限制</dt><dd>资料版本 / 审核状态</dd></div></dl></div>
          <div class="lg-graph-demo">
            <svg viewBox="0 40 420 72" role="img" aria-labelledby="lg-graph-title lg-graph-desc">
              <title id="lg-graph-title">包含与引用关系示意</title><desc id="lg-graph-desc">法律文件包含条文，条文可以引用其他条文；示意不对应具体法律规则。</desc>
              <path d="M110 76H196M272 76H346" fill="none" stroke="currentColor" stroke-width="1.5"/>
              <path d="M188 72l8 4-8 4M338 72l8 4-8 4" fill="none" stroke="currentColor" stroke-width="1.5"/>
              <rect x="8" y="51" width="102" height="50" rx="5"/><rect x="196" y="51" width="76" height="50" rx="5"/><rect x="346" y="51" width="66" height="50" rx="5"/>
              <text x="59" y="81">法律文件</text><text x="234" y="81">条文</text><text x="379" y="81">条文</text><text class="lg-graph-relation" x="153" y="59">包含</text><text class="lg-graph-relation" x="309" y="59">引用</text>
            </svg><p>关系结构示意，不表示制度等价或法律适用。</p>
          </div>
          <div class="lg-board-bottom"><span>整理后交给主管或当地专业人员复核</span><span class="lg-file-types">MD <span>/</span> JSON</span></div>
        </div>
      </div>
    </div>
  </section>
  <section id="agents" class="lg-section lg-agents" aria-labelledby="agents-title" tabindex="-1">
    <div class="lg-container">
      <div class="lg-section-heading"><div><p class="lg-eyebrow">FOR PEOPLE &amp; AGENTS / 两种使用方式</p><h2 id="agents-title"><span>亲自研究，或交给 Agent。</span><span>依据都能回到原文。</span></h2></div><p>在工作台阅读与取证，或通过 Skill 调用研究工具。两种方式，共用一套可核对的原文资料。</p></div>
      <div class="lg-access-grid">
        <article class="lg-access-card"><span class="lg-access-label">01 / 给研究者</span><h3>在工作台中对照与取证</h3><p>输入研究问题，选择法域与条件。打开问题材料、查看原文，把需要的证据收进资料夹。</p><ul><li>按问题查看多法域材料与缺口</li><li>从摘录定位条文和来源</li><li>导出 Markdown / JSON 研究草稿</li></ul><a class="lg-text-link" href="/workspace">进入研究工作台 <span aria-hidden="true">→</span></a></article>
        <article class="lg-access-card lg-access-agent"><span class="lg-access-label">02 / 给 Agent</span><h3>让 Agent 检索与核对</h3><p>通过 statute-compare Skill 调用本地研究工具，保留完整问题、法域与条件。</p><ol class="lg-agent-steps"><li><code>catalog / search</code><span>找问题目录与原文线索</span></li><li><code>get</code><span>读取带位置的原文窗口</span></li><li><code>check</code><span>核对引文与原文是否匹配</span></li></ol><a class="lg-text-link" href="/guide/agents">查看接入方式 <span aria-hidden="true">↓</span></a></article>
      </div>
      <div id="agent-setup" class="lg-agent-setup" tabindex="-1" aria-labelledby="agent-setup-title">
        <div><p class="lg-eyebrow">LOCAL SKILL / 本地接入</p><h3 id="agent-setup-title">把研究工具交给你的 Agent</h3><p>准备项目、Python 3.10+ 和数据库。加载 <code>skill/statute-compare/SKILL.md</code>，允许 Agent 在项目根目录执行脚本。</p><p>示例读取默认库；使用其他资料库时，在同一终端设置 <code>LAW_GRAPH_DB</code>。Skill 不自带数据库，也不是已托管的在线 API。</p></div>
        <div class="lg-agent-example"><div class="lg-code-heading"><span>原文检索示例</span><span>项目根目录 / Shell</span></div><pre><code>python3 skill/statute-compare/scripts/retrieve.py search \\
  --question "中国公司的董事会有哪些决策权限？" \\
  --keyword "董事会" --side cn --limit 5</code></pre><p>检索结果是线索；继续用 <code>get</code> 读原文，再用 <code>check.py</code> 核对引用。Agent 不代替法律审校。</p></div>
      </div>
    </div>
  </section>
  <section id="workflow" class="lg-workflow" aria-labelledby="workflow-title" tabindex="-1">
    <div class="lg-container">
      <div class="lg-section-heading"><div><p class="lg-eyebrow">WORKFLOW / 研究流程</p><h2 id="workflow-title">从业务问题出发，<br>回到可以核对的依据。</h2></div><p>无论亲自查阅还是借助 Agent，先明确研究范围，再核对材料。证据和未解决的问题，都留在研究记录里。</p></div>
      <ol class="lg-workflow-steps">
        <li><span class="lg-step-number" aria-hidden="true">01</span><h3>明确问题与范围</h3><p>输入完整事项，查看识别的问题与法域；把公司类型、资料日期等适用条件列入后续核对。</p><span class="lg-step-output">起点：范围清楚的研究问题</span></li>
        <li><span class="lg-step-number" aria-hidden="true">02</span><h3>对照材料，回查原文</h3><p>打开相关问题的法域对照，沿摘录定位原文。核对上下文、版本限制和仍需补查的材料。</p><span class="lg-step-output">过程：可定位的依据与缺口</span></li>
        <li><span class="lg-step-number" aria-hidden="true">03</span><h3>整理清单，交给复核人</h3><p>把所需证据加入资料夹，导出 Markdown 或 JSON。交接时一并说明研究范围与待审状态。</p><span class="lg-step-output">交付：本地研究清单</span></li>
      </ol>
      <a class="lg-text-link" href="/workspace">进入工作区开始研究 <span aria-hidden="true">→</span></a>
    </div>
  </section>
  <section class="lg-section lg-tasks" aria-labelledby="tasks-title">
    <div class="lg-container">
      <div class="lg-section-heading"><div><p class="lg-eyebrow">START WITH A QUESTION / 从一个问题开始</p><h2 id="tasks-title">公司治理中的这些问题，<br>先把依据查清楚。</h2></div><p>打开已有问题材料，再按研究需要切换法域。在全法域总览中找到依据，再进入具体条文。</p></div>
      <div class="lg-task-list">{task_links}</div>
      <a class="lg-text-link lg-all-tasks" href="/workspace">查看全部研究问题 <span aria-hidden="true">→</span></a>
    </div>
  </section>
  <section id="coverage" class="lg-section lg-coverage" aria-labelledby="coverage-title" tabindex="-1">
    <div class="lg-container lg-coverage-grid">
      <div><p class="lg-eyebrow">COVERAGE / 数据范围</p><h2 id="coverage-title">知道收录了什么，<br>也知道研究的边界。</h2><p class="lg-coverage-intro">原文资料库与问题对照是两个层次。收录某法域的文件，不等于已经整理了该法域的问题答案。</p><a class="lg-text-link" href="/workspace">进入工作区查看资料 <span aria-hidden="true">→</span></a></div>
      <div class="lg-coverage-detail">
        <div class="lg-coverage-level"><span class="lg-coverage-number">{_esc(jurisdictions)}</span><div><h3>法域原文资料</h3><p>当前收录 {_esc(format(int(instruments), ','))} 份法律文件、{_esc(format(int(provisions), ','))} 条原文记录。各法域收录深度不同，资料不保证为最新有效版本。</p></div></div>
        <div class="lg-coverage-level"><span class="lg-coverage-number">{comparison_count}</span><div><h3>法域问题对照</h3><p>问题对照限于以下七个法域。不同问题的材料完整性和审核状态需逐项查看。</p></div></div>
        <ul class="lg-countries" aria-label="问题对照的七个法域">{countries}</ul>
        <p class="lg-coverage-footnote">当前可用问题入口共 {_esc(questions)} 项，不含已停用问题。收录量不是回答完整率；原文匹配也不等于法律含义或时效已获确认。模型草稿与已审定内容须按记录状态区分。</p>
      </div>
    </div>
  </section>
  <section class="lg-section lg-faq" aria-labelledby="faq-title">
    <div class="lg-container lg-faq-grid">
      <div><p class="lg-eyebrow">QUESTIONS / 使用前了解</p><h2 id="faq-title">开始使用前，你可能想了解</h2></div>
      <div class="lg-faq-list">
        <details><summary>这里能直接给出具体事项的法律意见吗？<span aria-hidden="true">+</span></summary><p>不能。产品用于法规研究、证据定位和材料整理。公司类型、具体事实、例外与所问日期都可能影响适用，最终判断应交由熟悉当地法的专业人员复核。</p></details>
        <details><summary>接入 Skill，就能让任何 Agent 自动使用吗？<span aria-hidden="true">+</span></summary><p>需要 Agent 支持加载本地 Skill，并具备在项目环境中执行 Python 脚本的权限。按该 Agent 的配置方式接入 statute-compare，同时准备好数据库；并非只填写一个网址即可调用的在线服务。</p></details>
        <details><summary>研究清单与 Agent 数据如何保存？<span aria-hidden="true">+</span></summary><p>工作台的资料夹清单暂存在当前浏览器本地，无云端团队同步；清理浏览器可能丢失清单，请及时导出 Markdown / JSON。Skill 脚本读取本地数据库，但如果接入使用云端模型的 Agent，返回材料可能发送给其模型服务，请按所用 Agent 的数据政策和权限配置确认。</p></details>
        <details><summary>为什么有原文，仍然需要复核？<span aria-hidden="true">+</span></summary><p>原文定位只能帮助核对引用位置。它不能单独证明翻译准确、结论受到支持或版本仍然有效。待审内容与资料版本限制应随研究材料一同交接。</p></details>
      </div>
    </div>
  </section>
  <section class="lg-final-cta" aria-labelledby="final-cta-title">
    <div class="lg-container lg-final-inner"><div><p class="lg-eyebrow">START YOUR RESEARCH</p><h2 id="final-cta-title">下一项跨法域研究，<br>从有出处的材料开始。</h2><p>为你的判断提供依据，也为 Agent 提供可核对的来源。</p></div><div class="lg-final-actions"><a class="lg-button lg-button-light" href="/workspace">进入研究工作台 <span aria-hidden="true">↗</span></a><a class="lg-text-link" href="/guide/agents">通过 Skill 接入 Agent <span aria-hidden="true">→</span></a><a class="lg-text-link" href="{sample_href}">{'查看样例' if has_sample else no_sample} <span aria-hidden="true">→</span></a></div></div>
  </section>
</main>
<footer class="lg-footer">
  <div class="lg-container">
    <div class="lg-footer-top"><a class="lg-brand" href="/" aria-label="法域经纬 LexAtlas 首页"><img src="/icon.png" width="36" height="36" alt=""><span>法域经纬<small>LexAtlas</small></span></a><nav aria-label="页脚导航"><a href="/workspace">研究工作台</a><a href="/guide/agents">Agent / Skill</a><a href="#coverage">数据范围</a><a href="#workflow">研究流程</a></nav></div>
    <p id="usage-notice" class="lg-footer-disclaimer">使用声明：中文释义、摘要、对照笔记及条文关联含 AI 辅助整理，尚未完成全面专业审校，仅供法规研究和资料参考，不构成法律意见。资料不保证完整、实时更新或适用于指定日期；用于业务决策前，请核对原文、适用条件与官方版本，并由熟悉当地法的专业人员复核。</p>
    <div class="lg-footer-bottom">
      <span>法域经纬 · LexAtlas · 商事法律对照服务</span>
      <div class="lg-footer-links" role="group" aria-label="联系与隐私">
        <a href="/privacy">隐私政策</a>
        <a href="https://github.com/uiber3015/LexAtlas" target="_blank" rel="noopener noreferrer" aria-label="GitHub（新窗口打开）">
          <svg width="19" height="19" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 .8a11.5 11.5 0 0 0-3.64 22.41c.58.1.79-.25.79-.56v-2.18c-3.2.69-3.88-1.36-3.88-1.36-.52-1.33-1.28-1.68-1.28-1.68-1.04-.71.08-.7.08-.7 1.15.08 1.76 1.19 1.76 1.19 1.03 1.76 2.69 1.25 3.35.95.1-.74.4-1.25.73-1.53-2.55-.29-5.23-1.28-5.23-5.68 0-1.25.45-2.28 1.18-3.08-.12-.29-.51-1.46.11-3.04 0 0 .97-.31 3.16 1.18a11 11 0 0 1 5.76 0c2.2-1.49 3.16-1.18 3.16-1.18.63 1.58.23 2.75.12 3.04.73.8 1.18 1.83 1.18 3.08 0 4.41-2.69 5.38-5.25 5.67.42.36.78 1.06.78 2.14v3.18c0 .31.21.67.79.56A11.5 11.5 0 0 0 12 .8Z"/></svg>GitHub
        </a>
        <details class="lg-contact">
          <summary><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="4.5" width="20" height="15" rx="2"/><path d="m3 6 9 7 9-7"/></svg>联系方式</summary>
          <span>{CONTACT_EMAIL}</span>
        </details>
      </div>
    </div>
  </div>
</footer>
</body>
</html>'''


def _english_landing(slides: str, pagination: str, statistics: str, sample_href: str,
                     question_texts: dict[str, str]) -> str:
    cards = "".join(
        f'<a class="lg-task" href="/q/{qid}?a=cn&amp;b=vn">'
        f'<span class="lg-task-number">{index:02d}</span><span class="lg-task-content">'
        f'<span class="lg-task-label">{label}</span><h3>{question}</h3><p>{description}</p>'
        '<span class="lg-task-scope">Open research materials</span></span>'
        '<span class="lg-task-arrow" aria-hidden="true">↗</span></a>'
        for index, (qid, (label, question, description)) in enumerate(ENGLISH_TASKS.items(), 1)
        if qid in question_texts
    )
    countries = "".join(
        f'<li><span class="lg-country-code" aria-hidden="true">{code.upper()}</span><span>{name}</span></li>'
        for (code, _), name in zip(QUESTION_JURISDICTIONS, ENGLISH_COUNTRIES)
    )
    sample_link = (f'<a class="lg-text-link" href="{sample_href}">View a sample comparison <span aria-hidden="true">→</span></a>'
                   if "q29" in question_texts else '')
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="LexAtlas is a local research workspace for comparing business law across jurisdictions and tracing findings back to the original provisions.">
<meta name="theme-color" content="#173447">
<title>LexAtlas | Cross-border business law research</title>
<link rel="icon" href="/icon.png" type="image/png">
<link rel="alternate" hreflang="zh-CN" href="/">
<link rel="stylesheet" href="/landing.css">
<script src="/landing.js" defer></script>
</head>
<body class="lg-landing">
<a class="lg-skip" href="#main">Skip to main content</a>
<header class="lg-header">
  <div class="lg-container lg-header-inner">
    <a class="lg-brand" href="/en" aria-label="LexAtlas home"><img src="/icon.png" width="40" height="40" alt=""><span>LexAtlas</span></a>
    <div class="lg-languages" role="group" aria-label="Interface language">
      <a class="lg-language" href="/" lang="zh-CN" hreflang="zh-CN">中文</a>
      <span class="lg-language-current" aria-current="page">English</span>
    </div>
    <button class="lg-menu-toggle" type="button" aria-expanded="false" aria-controls="landing-nav" hidden><span>Menu</span><span class="lg-menu-lines" aria-hidden="true"></span></button>
    <nav id="landing-nav" class="lg-nav" aria-label="Main navigation">
      <a href="#scenario">Use case</a><a href="#capabilities">Features</a><a href="#agents">Agent / Skill</a><a href="#coverage">Coverage</a>
      <a class="lg-button lg-button-small" href="/workspace">Open workspace <span aria-hidden="true">↗</span></a>
    </nav>
  </div>
</header>
<main id="main" tabindex="-1">
  <section class="lg-hero" aria-labelledby="hero-title">
    <div class="lg-container lg-hero-grid">
      <div class="lg-hero-copy">
        <p class="lg-eyebrow"><span aria-hidden="true"></span> For in-house counsel and legal researchers</p>
        <h1 id="hero-title"><span class="lg-title-line">Cross-border business law research.</span><span class="lg-highlight">Start with the source.</span></h1>
        <div class="lg-hero-description"><p>Compare legal materials for the same business question across jurisdictions, trace excerpts to the original provisions, and leave a record for the next reviewer.</p></div>
        <div class="lg-hero-modes" aria-label="Ways to use LexAtlas"><span>Local research workspace</span><a href="#agents">Agent + Skill <span aria-hidden="true">↗</span></a></div>
        <div class="lg-actions"><a class="lg-button" href="/workspace">Open workspace <span aria-hidden="true">↗</span></a>{sample_link}</div>
        <p class="lg-hero-note">Use the workspace in English or Chinese. Research questions and annotations remain in Chinese. Source texts stay in their original languages.</p>
      </div>
      <section id="scene-preview" class="lg-product-preview" aria-label="Workspace previews" aria-roledescription="carousel" data-preview-error="Preview unavailable. Open the page directly instead.">
        <div class="lg-slides">{slides}</div><div class="lg-scene-controls" hidden>{pagination}</div>
      </section>
    </div>
  </section>
  <section class="lg-data-strip" aria-label="Current collection at a glance">
    <div class="lg-container"><dl class="lg-statistics">{statistics}</dl><p class="lg-data-note">Counts reflect the local collection. They do not indicate complete coverage or professional review.</p></div>
  </section>
  <section id="scenario" class="lg-section lg-scenario" aria-labelledby="scenario-title" tabindex="-1">
    <div class="lg-container">
      <div class="lg-section-heading"><div><p class="lg-eyebrow">IN PRACTICE</p><h2 id="scenario-title">Headquarters approved the purchase. Can the Vietnamese subsidiary sign?</h2></div><p>Start by separating headquarters’ budget approval from the subsidiary’s own decision-making process.</p></div>
      <div class="lg-scenario-grid">
        <div class="lg-scenario-story">
          <p class="lg-scenario-lede">A Chinese manufacturer’s Vietnamese subsidiary is buying a production line. The supplier wants to sign next week, and the local team needs a clear answer on what must happen first.</p>
          <blockquote class="lg-scenario-brief">“Who approves the purchase, how do they vote, and who can sign? By Friday, please give us the sources and a list of questions for local counsel.”</blockquote>
          <p>Compare the relevant provisions, then check which company type each one covers. Rules for a Vietnamese joint-stock company cannot be applied directly to a limited liability company.</p>
          <p class="lg-scenario-disclaimer">Illustrative scenario, not a client case or a legal conclusion.</p>
        </div>
        <aside class="lg-scenario-delivery" aria-labelledby="scenario-delivery-title">
          <p class="lg-eyebrow">RESEARCH HANDOFF</p><h3 id="scenario-delivery-title">What to send to local counsel</h3>
          <dl><div><dt><span>01</span> Questions to resolve</dt><dd>Separate approval authority, voting procedure, and signing authority.</dd></div><div><dt><span>02</span> Sources to verify</dt><dd>Save the provision and the original text location so the reviewer can read it in context.</dd></div><div><dt><span>03</span> Open issues</dt><dd>Record the company type and research date. Flag the company charter, transaction facts, and applicable law version for follow-up.</dd></div></dl>
          <p class="lg-scenario-delivery-note">Export selected evidence as Markdown or JSON. Save from search results to retain the recorded scope and gaps with your evidence.</p>
        </aside>
      </div>
    </div>
  </section>
  <section id="capabilities" class="lg-section lg-capabilities" aria-labelledby="capabilities-title" tabindex="-1">
    <div class="lg-container">
      <div class="lg-section-heading"><div><p class="lg-eyebrow">FEATURES</p><h2 id="capabilities-title">Follow each excerpt back to the law.</h2></div><p>See which materials are available for a question and what still needs checking before you rely on them.</p></div>
      <div class="lg-capability-layout">
        <div class="lg-feature-list">
          <article class="lg-feature"><span class="lg-feature-number">01</span><div><h3>Set the research scope</h3><p>Keep the original question and record the jurisdictions, company type, and research date.</p></div></article>
          <article class="lg-feature"><span class="lg-feature-number">02</span><div><h3>Compare jurisdictions</h3><p>Read available excerpts side by side and identify gaps in the collection.</p></div></article>
          <article class="lg-feature"><span class="lg-feature-number">03</span><div><h3>Verify the source</h3><p>Find the highlighted passage in the original text, then check its context and version.</p></div></article>
          <article class="lg-feature"><span class="lg-feature-number">04</span><div><h3>Explore related provisions</h3><p>Use the relationship map to follow links within the collection.</p></div></article>
        </div>
        <div class="lg-evidence-board">
          <div class="lg-board-head"><span class="lg-eyebrow">EVIDENCE TRAIL</span><h3>Give the next reviewer a place to start.</h3></div>
          <div class="lg-source-path"><span>Research question</span><span>Jurisdiction and instrument</span><span>Original provision</span></div>
          <div class="lg-source-detail"><span class="lg-ui-label">WHAT THE RESEARCH RECORD KEEPS</span><dl><div><dt>Source</dt><dd>Jurisdiction, instrument, and provision</dd></div><div><dt>Location</dt><dd>Excerpt and its position in the source text</dd></div><div><dt>Status</dt><dd>Recorded version and review status</dd></div></dl></div>
          <div class="lg-board-bottom"><span>Save evidence locally and export a research draft</span><span class="lg-file-types">MD <span>/</span> JSON</span></div>
        </div>
      </div>
    </div>
  </section>
  <section id="agents" class="lg-section lg-agents" aria-labelledby="agents-title" tabindex="-1">
    <div class="lg-container">
      <div class="lg-section-heading"><div><p class="lg-eyebrow">FOR PEOPLE AND AGENTS</p><h2 id="agents-title">Use the workspace or connect an agent.</h2></div><p>Both use the same local collection. The workspace is available in English, while research questions, annotations, and source texts remain in their original languages.</p></div>
      <div class="lg-access-grid">
        <article class="lg-access-card"><span class="lg-access-label">01 / FOR RESEARCHERS</span><h3>Work in your browser</h3><p>Open a comparison, read the original text, and save useful excerpts to your evidence folder. Export the folder before clearing browser data.</p><a class="lg-text-link" href="/workspace">Open workspace <span aria-hidden="true">→</span></a></article>
        <article class="lg-access-card lg-access-agent"><span class="lg-access-label">02 / FOR AGENTS</span><h3>Connect the local Skill</h3><p>The <code>statute-compare</code> Skill can search the collection, retrieve source passages, and verify quotes. It needs the local database and permission to run Python scripts.</p><a class="lg-text-link" href="/guide/agents">Read the setup guide <span aria-hidden="true">→</span></a></article>
      </div>
    </div>
  </section>
  <section id="questions" class="lg-section lg-tasks" aria-labelledby="tasks-title" tabindex="-1">
    <div class="lg-container">
      <div class="lg-section-heading"><div><p class="lg-eyebrow">START WITH A QUESTION</p><h2 id="tasks-title">Explore corporate governance materials.</h2></div><p>Open a question from your current collection and switch jurisdictions in the research workspace.</p></div>
      <div class="lg-task-list">{cards}</div>
      <a class="lg-text-link lg-all-tasks" href="/workspace">Browse the question catalog <span aria-hidden="true">→</span></a>
    </div>
  </section>
  <section id="coverage" class="lg-section lg-coverage" aria-labelledby="coverage-title" tabindex="-1">
    <div class="lg-container lg-coverage-grid">
      <div><p class="lg-eyebrow">DATA COVERAGE</p><h2 id="coverage-title">Know what is in the collection.</h2><p class="lg-coverage-intro">The public demo includes 9 excerpts from China’s Company Law and Vietnam’s Law on Enterprises, plus 3 research questions. It does not include the full research collection or a case law database.</p></div>
      <div class="lg-coverage-detail">
        <div class="lg-coverage-level"><span class="lg-coverage-number">{len(QUESTION_JURISDICTIONS)}</span><div><h3>Jurisdictions in the comparison interface</h3><p>The interface offers these jurisdictions. Available materials vary by question and by the installed collection.</p></div></div>
        <ul class="lg-countries" aria-label="Jurisdictions available for comparison">{countries}</ul>
        <p class="lg-coverage-footnote">Check the source and its applicability date before relying on a provision. A verified text match only confirms where a quotation appears.</p>
      </div>
    </div>
  </section>
  <section class="lg-section lg-faq" aria-labelledby="faq-title">
    <div class="lg-container lg-faq-grid">
      <div><p class="lg-eyebrow">BEFORE YOU START</p><h2 id="faq-title">Common questions</h2></div>
      <div class="lg-faq-list">
        <details><summary>Does LexAtlas give legal advice?<span aria-hidden="true">+</span></summary><p>No. It helps you find and organize sources. Ask a qualified local professional to verify applicability, exceptions, and conclusions.</p></details>
        <details><summary>Where are saved materials stored?<span aria-hidden="true">+</span></summary><p>The evidence folder stays in the current browser. There is no automatic team sync. If you use a cloud-based agent, check how that service handles any research materials you share with it.</p></details>
        <details><summary>Is the legal collection translated into English?<span aria-hidden="true">+</span></summary><p>V1 keeps the existing collection. Research questions and annotations are in Chinese. The demo excerpts retain their original languages: Chinese for China’s Company Law and Vietnamese for Vietnam’s Law on Enterprises. Use Chinese queries in the workspace.</p></details>
      </div>
    </div>
  </section>
  <section class="lg-final-cta" aria-labelledby="final-cta-title">
    <div class="lg-container lg-final-inner"><div><p class="lg-eyebrow">START YOUR RESEARCH</p><h2 id="final-cta-title">Bring an answer back to its source.</h2></div><div class="lg-final-actions"><a class="lg-button lg-button-light" href="/workspace">Open workspace <span aria-hidden="true">↗</span></a>{sample_link}</div></div>
  </section>
</main>
<footer class="lg-footer">
  <div class="lg-container">
    <div class="lg-footer-top"><a class="lg-brand" href="/en" aria-label="LexAtlas home"><img src="/icon.png" width="36" height="36" alt=""><span>LexAtlas</span></a><nav aria-label="Footer navigation"><a href="#scenario">Use case</a><a href="#agents">Agent / Skill</a><a href="#coverage">Coverage</a></nav></div>
    <p id="usage-notice" class="lg-footer-disclaimer">LexAtlas is for research and reference. Annotations and summaries may be AI-assisted and have not undergone comprehensive legal review. Verify original sources, versions, and conditions with a qualified professional before making a business decision.</p>
    <div class="lg-footer-bottom"><span>LexAtlas · Cross-border business law research</span><div class="lg-footer-links" role="group" aria-label="Contact and privacy"><a href="/privacy">Privacy policy</a><a href="https://github.com/uiber3015/LexAtlas" target="_blank" rel="noopener noreferrer" aria-label="GitHub (opens in a new window)">GitHub</a><details class="lg-contact"><summary>Contact</summary><span>{CONTACT_EMAIL}</span></details></div></div>
  </div>
</footer>
</body>
</html>'''


def privacy_page(*, english: bool = False) -> str:
    if english:
        return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Privacy policy · LexAtlas</title>
<link rel="icon" href="/icon.png" type="image/png">
<link rel="stylesheet" href="/landing.css">
</head>
<body class="lg-landing">
<header class="lg-header"><div class="lg-container lg-header-inner">
  <a class="lg-brand" href="/en" aria-label="LexAtlas home"><img src="/icon.png" width="40" height="40" alt=""><span>LexAtlas</span></a>
  <a class="lg-text-link" href="/en">Back to homepage</a>
  <a class="lg-text-link locale-switch" href="?ui-language" hreflang="zh-CN" lang="zh-CN">中文</a>
</div></header>
<main class="lg-container lg-privacy">
  <h1>Privacy policy</h1>
  <p class="lg-policy-date">Local edition · Updated <time datetime="2026-12-20">December 20, 2026</time></p>
  <p>This policy applies to the LexAtlas reader when you run it on your own computer with its default settings. You can read laws, search for questions, and verify quotations without an account or a cloud model. The reader does not automatically send your searches or saved materials to the project maintainer.</p>
  <h2>What does a search leave behind?</h2>
  <p>Your browser sends the question, keywords, selected jurisdictions, company type, and research date to your local reader to find and display materials. These details can appear in URLs, browser history, and copied links. Check an address before sharing it and clear the relevant history if necessary.</p>
  <p>The reader logs the requesting address and a request notice in its terminal. This log does not include questions, sign-in tokens, or cookies. Your local environment determines how long terminal logs are retained.</p>
  <h2>Saved materials and exports</h2>
  <p>Your selected evidence, source references, questions, and research conditions stay in the current browser's local storage. They are not automatically synced to the cloud and usually remain after you close the page. Anyone using the same browser profile on a shared computer may see them.</p>
  <p>Open <a href="/research">Saved materials</a> to remove evidence one item at a time or choose “Clear saved materials” and confirm. Clearing this site's browser data also removes saved items. Export anything you want to keep first.</p>
  <p>You are responsible for downloaded Markdown and JSON files. Clearing saved materials does not delete downloaded, backed-up, or shared copies. Remove those separately where they are stored.</p>
  <h2>What is stored when review is enabled?</h2>
  <p>When you sign in to review, the browser uses a cookie to maintain your sign-in. The local service keeps the session in memory for up to eight hours. Signing out or restarting the service ends the session.</p>
  <p>When you submit a decision, the local database records the reviewer identifier, time, materials snapshot, status change, and reason. Signing out does not delete this record. Contact the database administrator to access, correct, or delete these records.</p>
  <h2>When are third-party services involved?</h2>
  <p>GitHub and official source sites receive a request when you open them. A third-party agent or model may send your questions, quotations, and tool results to its provider. Check its settings and privacy policy before use, and avoid sharing client identities, unpublished contracts, or other confidential material.</p>
  <h2>Updates and contact</h2>
  <p>If the local edition changes how it handles data, the maintainer will update this page and its date with the new release. Third-party modified or hosted copies may follow different practices. Ask the operator of the copy you use.</p>
  <p>For privacy questions, or to access, correct, or delete information you sent by email, contact <a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a>. The link only attempts to open your email app. If you send a message, your email provider will process it and the maintainer will receive your address, message, and attachments to respond. Please send only what is necessary.</p>
</main>
</body>
</html>'''
    return f'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>隐私政策 · 法域经纬 LexAtlas</title>
<link rel="icon" href="/icon.png" type="image/png">
<link rel="stylesheet" href="/landing.css">
</head>
<body class="lg-landing">
<header class="lg-header">
  <div class="lg-container lg-header-inner">
    <a class="lg-brand" href="/" aria-label="法域经纬 LexAtlas 首页"><img src="/icon.png" width="40" height="40" alt=""><span>法域经纬<small>LexAtlas</small></span></a>
    <a class="lg-text-link" href="/">返回首页</a>
  <a class="lg-text-link locale-switch" href="?ui-language" hreflang="en" lang="en">English</a>
  </div>
</header>
<main class="lg-container lg-privacy">
  <h1>隐私政策</h1>
  <p class="lg-policy-date">本机版 · 更新于 <time datetime="2026-12-20">2026 年 12 月 20 日</time></p>
  <p>本政策适用于按默认方式在自己电脑上运行的法域经纬（LexAtlas）阅读器。查阅法规、检索问题和核对引文无需注册，也无需调用云端模型。阅读器不会自动把检索内容或资料夹发送给项目维护者。</p>
  <h2>检索时会留下哪些记录？</h2>
  <p>浏览器将你提交的问题、关键词、法域、公司类型和查明日期等条件发给本机阅读器，用于查找和展示资料。这些条件可能出现在网址、浏览历史和你复制的链接中。分享前请检查网址，必要时在浏览器中删除相关历史记录。</p>
  <p>阅读器会在运行终端显示请求来源地址和请求提示，不在这条日志中输出问题、登录令牌或 Cookie。终端记录保留多久取决于你的运行环境。</p>
  <h2>如何管理资料夹和导出文件？</h2>
  <p>你选择的证据、原文出处及随附的问题和条件保存在当前浏览器的本地存储中，不会自动同步到云端。关闭页面后，已保存的内容通常仍会保留。共用电脑时，使用同一浏览器配置的人可能看到这些资料。</p>
  <p>在<a href="/research">资料夹</a>中可以逐条移除证据，或选择“清空资料夹”并确认。清除浏览器中本站的数据也会删除本地收藏。需要保留的内容请先导出。</p>
  <p>导出的 Markdown 或 JSON 文件由你自行保管。清空资料夹不会删除已下载、备份或分享的副本，请在相应位置单独处理。</p>
  <h2>启用审核后会保存什么？</h2>
  <p>登录审核后，浏览器通过 Cookie 维持登录状态。本机服务在内存中保存会话，最长有效期为 8 小时。选择“退出审核”或重启服务会使会话失效。</p>
  <p>为便于复查，提交审核决定时，本机数据库会保存操作人标识、时间、材料快照、状态变更及理由。退出审核不会删除审核记录。需要查阅、更正或删除这些记录时，请联系该数据库的管理人。</p>
  <h2>什么时候会用到第三方服务？</h2>
  <p>打开 GitHub 或法规来源网站时，对方会收到访问请求。使用第三方 Agent 或模型时，客户端可能将问题、引用片段和工具输出发送给服务提供方。请先检查所用服务的设置和隐私政策，避免提交客户身份信息、未公开合同或其他机密材料。</p>
  <h2>政策更新与联系</h2>
  <p>如果本机版的数据处理方式发生变化，维护者会随新版更新本页及日期。第三方修改或托管的版本可能采用不同做法，请向实际运营者确认。</p>
  <p>如有隐私问题，或希望查阅、更正、删除你曾通过邮件提供的信息，请联系 <a href="mailto:{CONTACT_EMAIL}">{CONTACT_EMAIL}</a>。点击邮箱链接只会尝试打开邮件应用。发送后，邮件服务商会处理邮件，项目维护者会收到你的邮箱地址、正文和附件，用于处理来信。请只提供解决问题所需的信息。</p>
</main>
</body>
</html>'''
