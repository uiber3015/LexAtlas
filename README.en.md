# LexAtlas · Cross-border business law research

[中文](README.md) · **English**

LexAtlas is a local research workspace for in-house counsel and legal researchers. Compare materials across jurisdictions, trace excerpts to the original provisions, and share a research draft that shows what you found and what still needs checking.

[Watch the demo](#demo-video) · [Quick start](#quick-start) · [Try the sample](#three-step-walkthrough) · [Agent and command line](#agent-and-command-line)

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

On Windows, use `python` if `python3` is not available. Run `install_demo.py` only once. If a database already exists, start the viewer or use a clean copy of the repository rather than deleting an existing library.

Open the [English homepage](http://127.0.0.1:8092/en) or the [Chinese homepage](http://127.0.0.1:8092/). Use the language link in the header to switch. Keep the terminal open while using the viewer; press `Ctrl+C` to stop it.

## Languages and data in V1

V1 offers a bilingual homepage and README, plus an English-narrated demo with captions. The [research workspace](http://127.0.0.1:8092/workspace), sample questions, research notes, and annotations remain in Chinese. Use the Chinese query in the walkthrough below.

The public demo contains 9 excerpts and 3 research questions. The excerpts retain their original languages: Chinese for China’s Company Law and Vietnamese for Vietnam’s Law on Enterprises. The dataset was not translated or reannotated for this release. The demo does not include the full research library or a case law database. See the [dataset notes](data/README.md) and [source records](SOURCES.md) (in Chinese).

## Three-step walkthrough

1. **Find the materials.** In the workspace, keep China (`中国`) and Vietnam (`越南`) selected. Enter `中国和越南的股东会和董事会分别决定哪些事项？` (Which matters are decided by the shareholders’ meeting and the board of directors in China and Vietnam?). Under `补充范围与条件（选填）`, enter `有限责任公司` (limited liability company) and set the research date to `2026-12-20`. Select `查找对照材料` to search.
2. **Compare the provisions.** Save China’s Company Law Article 59 using `收藏资料`, then select `查看法域对照`. The Vietnamese excerpts on this question concern joint-stock companies. They do not resolve the approval question for a Vietnamese limited liability company. Select `查看原文与出处` under Article 59 to locate the excerpt in the original text. The recorded company type and date do not automatically filter the law by applicability or version.
3. **Hand off the research.** Open `资料夹` and export your selection as Markdown or JSON. Check that the draft includes the original question, the company type, the date, and `cn-company-59`. Record what still needs checking, including the Vietnamese rules for the actual company type, the subsidiary’s charter, and any purchasing authorization.

![China and Vietnam comparison view in the Chinese interface](docs/screenshots/compare.png)

## Agent and command line

Once the sample is installed, run the following from the project root. The viewer does not need to be running.

```bash
python3 skill/statute-compare/scripts/query.py --id q5 --side cn --side vn
```

The public sample returns four excerpts for `q5`. Each hit identifies the provision and the location of the quote. `materials_available` means the tool found materials; it does not mean a legal conclusion has been verified. See the [local Skill instructions](skill/statute-compare/SKILL.md) and [citation check format](skill/statute-compare/references/citation.md) (in Chinese).

## License and contact

The code is licensed under [MIT](LICENSE), and derived annotations under [CC BY 4.0](LICENSE-DATA). See [source and license notes](SOURCES.md) for the legal texts and [research limitations](LIMITATIONS.md) before relying on the materials.

For feedback, email [202383015@uibe.edu.cn](mailto:202383015@uibe.edu.cn). Please keep client material and unredacted research drafts out of public reports.
