"""Read-only integration guide for the local research tools."""
from html import escape


def guide_body() -> str:
    def code(key: str, text: str, label: str = "Shell · 项目根目录") -> str:
        return (f'<div class="guide-code"><div class="guide-code-head"><span>{escape(label)}</span>'
                f'<button type="button" data-copy="{key}" hidden>复制</button></div>'
                f'<pre tabindex="0"><code id="{key}">{escape(text)}</code></pre></div>')

    bootstrap = '''请读取本项目的 skill/statute-compare/SKILL.md，按其中的研究流程工作。
工作目录是 LexAtlas 项目根目录，使用 Python 3.10+。
默认使用 data/pilot.sqlite；如已指定 LAW_GRAPH_DB，所有步骤使用同一数据库。案例库可选。
保留我的完整问题、法域、公司类型和日期。先 catalog/search 找线索，
再 get 读取原文窗口，最后 check.py 核对引用；不要直接查询或修改数据库。
只根据取得的切题原文整理结果，有缺口就说明，不把机械核对当作法律审校。
现在请研究：中国和越南的有限责任公司股东对公司债务承担什么责任？'''
    sections = [
        ("prepare", "01", "准备本地环境"), ("connect", "02", "接入你的 Agent"),
        ("research", "03", "跑通一次研究"), ("verify", "04", "核对与交付"),
        ("troubleshoot", "05", "常见问题"),
    ]
    nav = ''.join(f'<a href="#{key}"><span>{number}</span>{title}</a>' for key, number, title in sections)
    body = ('<header class="guide-heading"><p class="kicker">DEVELOPER GUIDE / 本地接入</p>'
            '<h1>把商法研究接入你的 Agent。</h1>'
            '<p class="lede">让 Agent 找材料、读原文、核对引用。你保留对研究范围与最终判断的控制。</p>'
            '<div class="guide-tags"><span>statute-compare</span><span>Python 3.10+</span><span>本地只读</span></div></header>'
            f'<div class="guide-layout"><nav class="guide-toc" aria-label="接入文档目录">{nav}</nav><article class="guide-content">'
            '<section id="prepare"><h2>01 / 准备本地环境</h2>'
            '<p>需要完整的 法域经纬 · LexAtlas 项目、可用的数据库，以及能读取本地文件并执行命令的 Agent。'
            '这是本地 Skill，不是远程 API 或 MCP 服务；复制 Skill 并不会复制数据库。</p>'
            '<ol><li>在 Agent 中打开 LexAtlas 项目根目录，而不是安装后的 Skill 子目录。</li>'
            '<li>确认 Python 3.10+ 和 <code>data/pilot.sqlite</code> 可用。演示包首次运行前先执行 <code>python3 tools/install_demo.py</code>；案例库可选。</li>'
            '<li>授权读取项目文件和执行研究脚本即可，不需要数据库写入、审核权限或部署权限。</li></ol>'
            + code("check-environment", 'python3 --version\npython3 skill/statute-compare/scripts/retrieve.py --help')
            + '<p>示例默认使用 <code>data/pilot.sqlite</code>。演示包只含中越两部法律的节选和三道题，不含案例。'
            '使用其他数据库时，在同一终端设置 <code>LAW_GRAPH_DB</code>，并确保网页与脚本使用同一版本。案例库默认位于主库同目录，可用 <code>LAW_GRAPH_CASES</code> 指定。</p>'
            '<details><summary>Windows / PowerShell</summary><p>使用本机 Python 解释器；没有 <code>python3</code> 时可用 <code>python</code>。</p>'
            + code("powershell", 'python skill/statute-compare/scripts/retrieve.py catalog --question "中国和越南的有限责任公司股东对公司债务承担什么责任？" --keyword "公司债务" --limit 5', "PowerShell · 项目根目录")
            + '</details></section>'
            '<section id="connect"><h2>02 / 接入你的 Agent</h2><p>选择与你的客户端对应的方式。安装完成后，仍须让 Agent 在原仓库根目录运行脚本。</p>'
            '<div class="agent-choices"><a href="#qoder">Qoder</a><a href="#codex">Codex</a><a href="#deepseek">DeepSeek Harness</a><a href="#workbuddy">WorkBuddy / Workbody</a></div>'
            '<h3 id="qoder">Qoder</h3><p>项目级目录是 <code>.qoder/skills/</code>。在 macOS / Linux 下可建立指向原 Skill 的链接，避免维护两份文件；已有同名安装时不要覆盖。</p>'
            + code("install-qoder", 'mkdir -p .qoder/skills\nln -s ../../skill/statute-compare .qoder/skills/statute-compare')
            + '<p>在 Qoder 中运行 <code>/skills reload</code>，再用 <code>/skills</code> 确认出现 <code>statute-compare</code>；'
            '可输入 <code>/statute-compare</code> 或直接描述研究问题。IDE/CLI 版本不支持重新加载时新建会话。</p>'
            '<h3 id="codex">Codex</h3><p>按当前官方文档，项目技能位于 <code>.agents/skills/</code>。</p>'
            + code("install-codex", 'mkdir -p .agents/skills\nln -s ../../skill/statute-compare .agents/skills/statute-compare')
            + '<p>从仓库根目录开始新会话，明确要求使用 <code>statute-compare</code>；先让 Agent 确认已读取技能，再执行下方研究指令。</p>'
            '<h3 id="deepseek">DeepSeek Harness</h3><p>官方本地发现目录包含项目级 <code>.dsh/skills/</code> 和 <code>.agents/skills/</code>。'
            '如果已按 Codex 方式安装，无需重复安装；也可单独使用：</p>'
            + code("install-deepseek", 'mkdir -p .dsh/skills\nln -s ../../skill/statute-compare .dsh/skills/statute-compare')
            + '<p>在该项目中开始新会话，要求加载 <code>statute-compare</code>。如果使用远程执行宿主，代码和数据库也必须在该宿主可访问，不能只给出你电脑上的路径。</p>'
            '<h3 id="workbuddy">WorkBuddy / Workbody</h3><p>如果你指的是腾讯 WorkBuddy，可在「技能 → 添加技能 → 上传技能」导入本地技能包，并确认技能处于启用状态。'
            '包格式以客户端提示为准，只包含 <code>skill/statute-compare</code> 的技能文件，不把数据库和私密配置打包上传。</p>'
            '<p>任务工作目录选择完整的 法域经纬 · LexAtlas 项目，并确认 Python 命令能在该目录执行。若你使用的是另一个名为 Workbody 的客户端，'
            '目前未核实其专属安装约定，请采用下方通用方式，不套用 WorkBuddy 的配置路径。</p>'
            '<h3>通用方式：直接加载本地说明</h3><p>不支持技能目录、无法建立符号链接，或不希望安装时，把下面这段交给有文件读取和命令执行能力的 Agent。'
            '若数据库位置不同，先修改路径。仅有聊天能力、不能执行本地工具的模型无法通过这段提示直接连接资料库。</p>'
            + code("agent-prompt", bootstrap, "复制给 Agent · 按需修改问题与数据路径")
            + '<p class="guide-aside">此页说明的是客户端加载方法和本项目脚本，不代表已经逐一完成所有客户端的端到端认证。'
            '使用云端模型时，返回的法律与案例材料可能发送给模型服务；请先确认数据权限，尤其不要上传未经脱敏的敏感案例。</p></section>'
            '<section id="research"><h2>03 / 跑通一次研究</h2><p>每次调用均保留完整原话。关键词只用于检索，不替换你的问题；法域、公司类型和日期也必须继续传递。</p>'
            '<h3>找目录与原文线索</h3>'
            + code("catalog-example", 'python3 skill/statute-compare/scripts/retrieve.py catalog \\\n  --question "中国和越南的有限责任公司股东对公司债务承担什么责任？" --keyword "公司债务" --limit 5')
            + code("search-example", 'python3 skill/statute-compare/scripts/retrieve.py search \\\n  --question "中国和越南的有限责任公司股东对公司债务承担什么责任？" \\\n  --keyword "认缴" --keyword "các khoản nợ" --side cn --side vn --company-type "有限责任公司" --limit 5')
            + '<p>原文搜索按字面匹配，不自动翻译。示例用中文“认缴”和越南语“các khoản nợ”（各项债务）分别找线索，命中任一关键词即可。'
            '查看返回的范围、候选和缺口，再决定要读取哪些条文。</p>'
            '<h3>读取完整原文窗口</h3><p>把下面的 <code>命中的条文ID</code> 替换成实际检索结果；不同语言、法域的窗口分别读取。'
            '保存该次完整 JSON 输出，不裁剪引文或删掉 request。</p>'
            + code("get-example", 'python3 skill/statute-compare/scripts/retrieve.py get \\\n  --question "中国和越南的有限责任公司股东对公司债务承担什么责任？" \\\n  --provision-id "命中的条文ID" --side cn --side vn --company-type "有限责任公司" \\\n  --start 0 --length 2000 > query.json')
            + '<p><code>query.json</code> 为新建的本地输出文件，请避免覆盖已有研究记录。需要续读时使用返回的 <code>pagination.next_start</code>；'
            '每个窗口独立保存，不跨页拼成一条引文。</p></section>'
            '<section id="verify"><h2>04 / 核对与交付</h2><p>让 Agent 从这一次 <code>get</code> 的结果生成 <code>draft.json</code>：'
            '<code>claims</code> 数组中每项逐字复制完整窗口的 <code>provision_id</code>、<code>quote</code>、'
            '<code>quote_start</code>、<code>quote_end</code> 和 <code>body_sha256</code>。不要用 search 的候选片段代替 get 结果。</p>'
            + code("verify-example", 'python3 skill/statute-compare/scripts/check.py \\\n  --query query.json --draft draft.json --format json')
            + '<p>退出码 <code>0</code> 表示提交的引文机械核对通过；<code>2</code> 表示部分通过、拦截或空草稿；<code>1</code> 表示输入/运行错误。'
            '核对通过不等于法律解释、时效或适用性已经专业审校。</p>'
            '<h3>建议的研究输出</h3><ol><li>原始问题、法域与研究条件。</li><li>按法域整理的切题材料，每项附法律名称、条号和原文引用。</li>'
            '<li>可比的共同维度与明确差异，不把无材料写成无规定。</li><li>仍需确认的例外、日期与资料缺口。</li></ol>'
            '<p>已明确目录题号时也可使用 <code>query.py --id q29 --question "完整原话" --side cn --side vn</code>；'
            '其标注摘录流程与原文窗口流程的 claim 格式不同，详见项目内 <code>skill/statute-compare/references/citation.md</code>。</p></section>'
            '<section id="troubleshoot"><h2>05 / 常见问题</h2>'
            '<details open><summary>技能已安装，为什么找不到数据库？</summary><p>安装目录不包含数据库。确认实际执行工作目录、'
            '<code>LAW_GRAPH_DB</code> 路径及权限；Agent 的多个命令会话不一定共享 export 设置，必要时每次命令都加环境变量前缀。</p></details>'
            '<details><summary>为什么网页有材料，Agent 却没有？</summary><p>确认网页和脚本使用同一个库；正式库与预览库内容不同。'
            '问题摘录支持七法域，原文库范围更广；<code>--accepted-only</code> 还会排除未经审定的材料。不要为了补结果擅自改范围。</p></details>'
            '<details><summary>指定日期会返回该日期的法律吗？</summary><p><code>--as-of</code> 只保留研究条件，不自动选择历史文本或证明当时有效。'
            '需要依照具体事项另行核查官方版本。</p></details>'
            '<details><summary>链接或安装步骤与我的客户端不同？</summary><p>客户端可能随版本更新。先使用通用加载指令验证本地脚本，再按客户端官方说明调整安装目录；'
            '不需要为本 Skill 关闭安全检查或授予全部权限。</p></details></section>'
            '<section class="guide-references"><h2>官方接入参考</h2><p>核对日期：2026-12-13。安装方式以各客户端当前版本为准。</p><ul>'
            '<li><a href="https://docs.qoder.com/cli/Skills" target="_blank" rel="noopener noreferrer">Qoder Skills</a></li>'
            '<li><a href="https://developers.openai.com/codex/build-skills" target="_blank" rel="noopener noreferrer">Codex · Build skills</a></li>'
            '<li><a href="https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/skills.md" target="_blank" rel="noopener noreferrer">DeepSeek Harness · Skills</a></li>'
            '<li><a href="https://www.workbuddy.ai/docs/zh/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/Skills" target="_blank" rel="noopener noreferrer">WorkBuddy · 技能</a></li></ul></section>'
            '</article></div><p id="guide-copy-status" class="sr-only" role="status" aria-live="polite"></p>'
            '<script>document.querySelectorAll("[data-copy]").forEach(function(button){button.hidden=false;button.addEventListener("click",async function(){'
            'var text=document.getElementById(button.dataset.copy).textContent;var status=document.getElementById("guide-copy-status");'
            'try{if(!navigator.clipboard)throw new Error("clipboard unavailable");await navigator.clipboard.writeText(text);button.textContent="已复制";status.textContent="已复制到剪贴板";}'
            'catch(error){button.textContent="请手动复制";status.textContent="浏览器未允许复制，请选中代码块手动复制。";}'
            '});});</script>')
    return body
