# LexAtlas · Cross-border business law research

[中文](README.md) · **English**

LexAtlas is a local research workspace for in-house counsel and legal researchers. Compare materials across jurisdictions, trace excerpts to the original provisions, and share a research draft that shows what you found and what still needs checking.

[Watch the demo](#demo-video) · [Quick start](#quick-start) · [Try the sample](#three-step-walkthrough) · [Agent and command line](#agent-and-command-line)

![LexAtlas English homepage with the Chinese and English language switch in the header](docs/screenshots/home.en.png)

## A practical question: Headquarters approved the purchase. Can the Vietnamese subsidiary sign?

A Chinese manufacturer is buying a production line for its Vietnamese subsidiary. Headquarters has approved the budget. The local team still needs to know who approves the contract, how they vote, and who can sign.

Use LexAtlas to find the relevant provisions in each jurisdiction, check which company types they cover, and tell local counsel what still needs verification. This is an illustrative scenario, not a client case or a legal conclusion.

## Demo video

**3 minutes 10 seconds. English narration and captions.** Follow the Vietnamese subsidiary example from the first search to a research draft for local counsel. The video shows the Chinese workspace and the legal texts in their original languages.

[Download the video](docs/video/LexAtlas-demo.en-online.mp4?raw=true) · [English captions (SRT)](docs/video/LexAtlas-demo.en.srt)

## Quick start

You need **Python 3.10 or later** and a modern browser. The local application uses the Python standard library. You do not need a model account or API key.

```bash
git clone https://github.com/uiber3015/LexAtlas.git
cd LexAtlas
python3 tools/install_demo.py
python3 app/viewer.py
```

On Windows, use `python` if `python3` is not available. The installer restores the full statute and case databases from the archives in `data/`. Allow at least 350 MB of free space. It won't replace an existing database, including the previous two-jurisdiction sample. To upgrade from that sample, run the commands in a fresh checkout or extracted archive.

Open the [English homepage](http://127.0.0.1:8092/en) or the [Chinese homepage](http://127.0.0.1:8092/). Use the language link in the header to switch. Keep the terminal open while using the viewer; press `Ctrl+C` to stop it.

## Languages and data in V1

The homepage, [research workspace](http://127.0.0.1:8092/en/workspace), and privacy policy are available in English and Chinese. Use Chinese for research questions and source-language keywords for provision search. The underlying records have not been translated or reannotated.

The [source library](http://127.0.0.1:8092/en/library) should show **21 jurisdictions, 380 legal instruments, and 94,256 provision records**. The snapshot also contains 158 research questions (157 active) and 225 case records. Question-based comparison covers seven jurisdictions. See the [dataset notes](data/README.md) and [source records](SOURCES.md) for scope and known limitations.

## Three-step walkthrough

The screenshot uses the small China and Vietnam sample. The same workflow works with the full databases, which may return more materials. To reproduce the sample in a separate clean copy, run `python3 tools/install_demo.py --sample` instead of the default installation.

1. **Find the materials.** In the workspace, keep China and Vietnam selected. Enter `中国和越南的股东会和董事会分别决定哪些事项？` (Which matters are decided by the shareholders’ meeting and the board of directors in China and Vietnam?). Under **Scope and conditions (optional)**, enter `有限责任公司` (limited liability company) and set the research date to `2026-12-20`. Select **Find comparison materials**.
2. **Compare the provisions.** Use **Save evidence** under China’s Company Law Article 59, then select **Open jurisdiction comparison**. The Vietnamese excerpts concern joint-stock companies and do not resolve the approval question for a Vietnamese limited liability company. Select **View original text and source** under Article 59 to locate the excerpt in the original text. The recorded company type and date do not filter the law by applicability or version.
3. **Hand off the research.** Open **Saved materials** and export your selection as Markdown or JSON. Check that the draft includes the original question, company type, date, and `cn-company-59`. Record what still needs checking: the Vietnamese rules for the actual company type, the subsidiary’s charter, and any purchasing authorization.

![China and Vietnam comparison in the English interface, with legal texts in their original languages](docs/screenshots/compare.en.png)

## Agent and command line

After installing the databases, run the following from the project root. The viewer does not need to be running.

```bash
python3 skill/statute-compare/scripts/query.py --id q5 --side cn --side vn
```

Each hit identifies the provision and the location of the quote. `materials_available` means the tool found materials; it does not mean a legal conclusion has been verified. See the [local Skill instructions](skill/statute-compare/SKILL.md) and [citation check format](skill/statute-compare/references/citation.md) (in Chinese).

## License and contact

The code is licensed under [MIT](LICENSE), and derived annotations under [CC BY 4.0](LICENSE-DATA). See [source and license notes](SOURCES.md) for the legal texts and [research limitations](LIMITATIONS.md) before relying on the materials.

For feedback, email [202383015@uibe.edu.cn](mailto:202383015@uibe.edu.cn). Please keep client material and unredacted research drafts out of public reports.
