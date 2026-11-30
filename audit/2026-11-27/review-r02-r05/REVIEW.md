# REVIEW-4 R02 / R05 补修独立复核

日期：2026-11-27。基线 HEAD：`e311e86bd26527d4d9aa9b4c15ba02df62b25841`；审计对象包含用户本轮未提交的补修。初始改动、源码哈希与隔离目录见 [source-manifest.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/source-manifest.json)。

**结论：原来的两个 P2 均已在原始复现场景中修复。R05 的越界写入损坏任务问题可以关闭；R02 的原章节可见性问题也已修复，但本轮改动引入两处未保存输入丢失，补修尚不宜整体验收。另外确认一项 P3 时间字符串校验遗漏，不将它等同于原先的任务损坏问题。**

| 对象 | 独立结论 |
|---|---|
| R02 / A05，亦即 2026-11-27 报告 U06：正文编辑期间章节不可见 | 原问题修复；两种响应顺序和刷新恢复通过 |
| 本轮 R02 补修的章节草稿保护 | 新增 P2 回退：刷新会清除未保存的手工章节标题 |
| 本轮 R02 补修的说话人输入保护 | 新增 P2 回退：迟到正文保存完成时会清除新输入的姓名 |
| R05 / A08，亦即 2026-11-27 报告 U05：越界章节写入使任务损坏 | 原 P2 关闭；越界请求 400，详情保持 200，文件哈希不变 |
| 时间字符串输入校验 | 单列 P3：部分非有限值/负分量被转成 0 秒并保存 |

本轮只复核上述补修及直接关联边界，不重做项目全面审计，不涉及 YouTube。现有工作区还包含 `app/pipeline.py` 将回退日志转向标准错误的改动，但本次未对 U08 作专项关闭验收；其他 U01–U08 发现的状态以各自证据为准，不能据本报告整体关闭。

## 已通过的原问题复核

**R02：** 直接重跑未修改的 REVIEW-4 Web 探针，章节响应后及全部响应完成后，实际 `rendered_chapter_rows` 均为 1；没有新正文草稿时保存结束并退出编辑。刷新期间的新正文草稿保留；刷新失败后的下一次成功刷新能显示章节并保留正文草稿。原探针中的 `after_exit_editing` 只是无条件调用一次切换函数：因为当前已正确退出编辑，该步骤实际重新进入编辑，不应误读为保存仍未完成。

新增正式 `tests/web_chapter_visibility_probe.js` 的两种响应顺序、新正文草稿、正常保存期间新草稿、刷新失败恢复均通过。本轮补充验证：无新正文草稿而刷新失败时，已保存正文会合入当前状态，已接受的章节保留，编辑状态正常结束。

**R05：** 原始独立时间探针输出如下，所有详情列表均保持正常：

| 第二章时间 | 保存返回 | 随后详情 | 任务及导出哈希不变 | `corrupt` |
|---|---:|---:|---|---|
| 2592000 | 200 | 200 | 否，合法写入 | false |
| 2592001 | 400 | 200 | 是 | false |
| `"43200:01"` | 400 | 200 | 是 | false |
| 1e20 | 400 | 200 | 是 | false |

读取合同 35 组中，10 个正常/上界样例接受、25 个无效样例隔离；原文件保持不变。新增正式章节写入测试中的正常小数、上界字符串、负数、负时间字符串和不可解析字符串也通过。

证据：[prior-web-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/prior-web-results.json)、[web-visibility-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/web-visibility-results.json)、[time-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/time-results.json)。

## F01 · P2：正文编辑期间刷新会丢失未保存的章节标题

位置：[app.js:322](/Users/skmacair/work/transcriptor/app/static/app.js:322)、[app.js:380](/Users/skmacair/work/transcriptor/app/static/app.js:380)、[app.js:634](/Users/skmacair/work/transcriptor/app/static/app.js:634)。

`preserveDrafts` 仅保护正文及说话人区域；`renderJob()` 无条件调用 `renderChapters()`，后者先清空整个章节编辑器。章节本身也是用户可以编辑、尚未保存的输入，不能作为始终可丢弃的显示区域。修复说明已提及未合并手工章节行，但当前影响是实际丢失用户输入。

独立场景：显示一个已保存的章节 `Saved chapter`，进入正文编辑，手工把章节标题改为 `UNSAVED chapter title`，不保存章节，然后让 `refreshJobState()` 接受同一任务的服务器快照。即使服务器章节完全没有改变，标题也恢复为 `Saved chapter`，没有冲突提示；正文草稿仍然保留。该刷新函数由迟到的修改响应等路径调用。

使用同一合成 DOM 和真实处理函数分别加载补修前 `HEAD` 代码与当前工作区代码：前者保留 `UNSAVED chapter title`，后者覆盖为 `Saved chapter`，确认是本轮增加重绘后出现的回退。没有将服务器已保存章节丢失作为本项结论。

**修复与验收：** 给章节输入维护独立的草稿/脏状态；刷新可以更新已保存章节快照，但不能无条件替换未保存输入。服务器内容同时改变时应保留草稿并明确处理冲突，不能仅重新恢复“编辑时完全不刷新”的旧行为。测试服务器章节不变、改变、用户新增/修改/删除未保存章节行及刷新失败恢复；检查真实输入值，同时保留原来的章节可见性测试。

## F02 · P2：迟到正文保存结束时仍会清除新输入的说话人姓名

位置：[app.js:556](/Users/skmacair/work/transcriptor/app/static/app.js:556)、[app.js:566](/Users/skmacair/work/transcriptor/app/static/app.js:566)、[app.js:375](/Users/skmacair/work/transcriptor/app/static/app.js:375)。

过期正文保存路径刷新成功后，仅根据正文 `draftVersion` 决定结束编辑，随后不带 `preserveDrafts` 调用 `renderJob()`，重建说话人输入。说话人姓名有独立保存入口；在姓名输入中打字不会增加正文 `draftVersion`。因此，中途刷新保留了姓名，最终完成正文保存又将它清除。

独立场景：发起自动分章，进入正文编辑并保存；在正文保存请求之后将说话人姓名改为 `UNSAVED speaker name`，不保存姓名。先返回分章结果，再返回迟到的正文保存响应：

| 观察点 | 补修前 HEAD | 当前补修 |
|---|---|---|
| 分章触发刷新后姓名输入 | `UNSAVED speaker name` | `UNSAVED speaker name` |
| 迟到正文保存全部结束后姓名输入 | `UNSAVED speaker name` | `Synthetic`（旧姓名） |

当前最终章节为 1，正文保存成功并退出编辑；缺陷是与此次正文保存无关的姓名草稿消失。正式新增测试的“新草稿”均为正文草稿，没有覆盖独立姓名输入。

**修复与验收：** 正文保存完成只结束对应正文编辑状态；姓名输入应按自己的草稿版本或脏状态决定是否重绘。覆盖正文请求发出后输入新姓名、分章先后两种响应顺序、刷新失败及重试；断言实际姓名输入仍保留，并验证没有姓名草稿时可正常更新服务器姓名。

F01、F02 共同证据：[draft-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/draft-results.json)、[draft-baseline-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/draft-baseline-results.json)、[draft_probe.js](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/draft_probe.js)。探针复用正式测试的最小 DOM，但调用真实产品处理和渲染函数，不替换渲染结果；基线仅通过 `git show` 在内存读取，未切换或回退工作区代码。

## F03 · P3：部分无效时间字符串仍被静默改为 0 秒

位置：[main.py:655](/Users/skmacair/work/transcriptor/app/main.py:655)、[main.py:666](/Users/skmacair/work/transcriptor/app/main.py:666)、[utils.py:395](/Users/skmacair/work/transcriptor/app/utils.py:395)。

路由只检测整个字符串是否以负号开头；`parse_ts()` 允许冒号分量通过 `float()` 解析，并用 `max(0.0, ...)` 截为非负值。NaN、负无穷或分量相加为负数在后续 `valid_time()` 运行前就已变成 0，因此校验接受它们。

通过真实 FastAPI API 提交以下标准 JSON 字符串，得到：

| 输入 | 保存 | 保存起点 | 文件保持不变 |
|---|---:|---:|---|
| `"00:nan"` | 200 | 0 | 否 |
| `"1:-90"` | 200 | 0 | 否 |
| `"0:-inf"` | 200 | 0 | 否 |
| `"00:inf"` | 400 | 原值 | 是 |
| `"-1:30"` | 400 | 原值 | 是 |

这些请求不会使任务损坏，详情仍为 200，所以不重新打开原 R05 的 P2。它们说明“所有无效输入均返回 400”的验收表述过宽；本项是较低优先级的输入契约缺陷。

**修复与验收：** 对章节写入使用严格解析，先检查各分量和计算结果的有限性、符号及约定格式，再应用范围校验，不能先截为 0。上述字符串应返回 4xx，所有文件哈希保持不变；正常小数和合法旧时间字符串继续接受。无需为了此项全局改变其他用途的兼容解析器。

证据：[time-input-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/time-input-results.json)、[time_input_probe.py](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/time_input_probe.py)。

## 回归、边界与可重复性

| 检查 | 本轮独立执行结果 |
|---|---|
| Python 正式测试 | 108 个全部通过，见 [日志](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/python-tests.log.stderr) |
| 既有 Web 状态探针 | 通过，见 [日志](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/web-state.log) |
| 新增 Web 章节可见性探针 | 通过，结果见上文 |
| 原生主探针、章节顺序、格式化安全 | 全部 PASS，见 [日志](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/native-tests.log) |
| 隔离 Swift debug 编译 | 成功，见 [日志](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/swift-build.log) |
| JavaScript 语法、差异及源码保护 | 见 [verification.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/review-r02-r05/verification.json) |

复现命令（从项目根目录运行）：

```bash
node audit/2026-11-27/review-r02-r05/draft_probe.js
node audit/2026-11-27/review-r02-r05/draft_probe.js --baseline
.venv/bin/python audit/2026-11-27/review-r02-r05/time_input_probe.py
node tests/web_chapter_visibility_probe.js
node audit/2026-11-11/review4_web_probe.js
```

`draft_probe.js` 断言的是本轮观察到的缺陷及基线差异，运行成功不代表缺陷修复；修复后应改为断言正确行为的正式测试。`--baseline` 当前指向记录的 HEAD；若之后 HEAD 变化，应使用本报告记录的提交复核基线。Python 探针自行设置临时数据/模型目录并清理外部密钥环境变量。

本轮仅新增此复核子目录的审计证据，保留用户现有改动、旧审计报告和正式测试。未读取真实任务或密钥，未调用外部 AI 服务、下载模型、启动或替换已安装 App，未执行 `build_app.sh`，未提交、推送或发布。最小 DOM 验证不等于完整浏览器视觉测试；未进行真实长录音和大文件压力测试。
