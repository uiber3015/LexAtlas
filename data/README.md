# LexAtlas 数据与发行边界

## 演示包

演示包的 `demo.json` 只包含中国公司法、越南企业法共 9 条节选及 q5、q15、q29 三道题。版本与来源说明随法律记录保留。案例、历史版本和专业审校结果均不在演示范围内。

在演示包根目录运行 `python3 tools/install_demo.py`，从固定样本新建 `data/pilot.sqlite`。安装程序校验样本指纹、正文哈希、引文位置和引用关系，不覆盖已有数据库。再次启动只需运行 `python3 app/viewer.py`。如校验失败，换用完整的原始演示包，不要编辑指纹或删除本机研究库。

## 开发工作区

开发预览库位于 `data/preview/`，不是发行包。仅有开发源码时，如已单独取得相应预览库，使用 `LAW_GRAPH_DB=data/preview/pilot.sqlite` 指定主库；案例库默认取主库同目录的 `cases.sqlite`，也可用 `LAW_GRAPH_CASES` 显式指定。

不要分发开发目录、旧 `.xz` 或包含它们的历史。旧包内有不宜公开的案例正文和本机路径。即使案例标记为 `publish_ok=1`，也要另行核实授权和脱敏情况。数据库一致性检查不能代替这两项审查。

只从独立候选目录检查演示包，保留 LICENSE、LICENSE-DATA、SOURCES.md 和 LIMITATIONS.md。来源与版本均须回到原发布方复核。
