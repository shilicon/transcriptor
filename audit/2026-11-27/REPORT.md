# 项目更新独立审计

审计日期：2026-11-27（Asia/Shanghai）。审计对象：`e311e86bd26527d4d9aa9b4c15ba02df62b25841`，开始时工作区干净。代码基线及 SHA-256 见 [source-manifest.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/source-manifest.json)。

**结论：本轮确认 8 项 P2 问题。U05、U06 是上轮 REVIEW-4 中仍可复现的遗留问题，其余 6 项为本轮首次列出的发现，不等同于全部由最新提交引入。现有正式测试和隔离编译通过，但不足以关闭下述问题。**

本轮重点检查新增翻译、译文校正、旧任务重新分段、导出选项和 CLI，并复核章节显示与时间范围问题。按用户要求排除 YouTube 相关功能；未开展字幕功能专项审计，完整正式测试中的离线相关测试不代表对该功能作出审计结论。

所有动态验证使用合成任务、合成凭据、临时数据目录和模拟外部接口。只新增本目录的审计材料，没有修改产品源码、正式测试或历史审计文件；没有读取真实任务或密钥、调用付费服务、下载模型、启动或替换已安装 App，也没有提交、推送或发布。

## 发现概览

本报告的 P2 表示需要修复的功能、数据一致性或边界缺陷；优先级依据已复现的触发条件和影响，不代表发生频率。建议先处理 U01、U02、U03、U05，再处理其余问题。

| 编号 | 优先级 | 问题 | 关系 |
|---|---|---|---|
| U01 | P2 | 重新分段改动人工文字，并将当前文字写为原始识别文本 | A01 的来源保真原则未覆盖新路径 |
| U02 | P2 | 删除后，翻译、译文校正和语义分段继续发起后续请求 | A04 / R04 的取消保护未覆盖新路径 |
| U03 | P2 | 并发导出共享文件，关闭译文仍可能收到带译文的文件 | 导出原子替换未保证每次响应内容独立 |
| U04 | P2 | 分句未重组跨片段残句，产生巨大段落或在句中断段 | 分段产品约束不成立 |
| U05 | P2 | 章节写入接受越界时间，把健康任务写为无法读取的任务 | REVIEW-4 / R05 / A08 未关闭 |
| U06 | P2 | Web 内部章节已更新，正文编辑期间章节区域仍为空 | REVIEW-4 / R02 / A05 未关闭 |
| U07 | P2 | 损坏任务的部分字段未校验，API 返回健康详情但 Swift 解码失败 | A08 接口类型契约仍有缺口 |
| U08 | P2 | CLI 的 AI 分段正常回退向标准输出写日志，破坏 `--json` | CLI 自动化接口不稳定 |

## U01 · P2：重新分段改动人工文字，且段落来源标记失真

**位置：** [main.py:781](/Users/skmacair/work/transcriptor/app/main.py:781)、[main.py:857](/Users/skmacair/work/transcriptor/app/main.py:857)、[main.py:883](/Users/skmacair/work/transcriptor/app/main.py:883)、[formatting.py:220](/Users/skmacair/work/transcriptor/app/formatting.py:220)。相关产品承诺见 [README.md:148](/Users/skmacair/work/transcriptor/README.md:148)。

重新分段优先取当前 `segments`，缺失时取当前段落文本，然后再次调用会执行 `clean_text()` 的 `build_paragraphs()`。该函数无条件把传入内容写为 `raw_text`；路由又重设 `original_text`、`formatted_text` 和 `manual_edited=False`。当前文本可能已含人工修改，不能据此重建真正的原始识别文本。

**复现：** 在隔离任务中保留原始 ASR 文本 `Original ASR recording text.`，通过真实正文保存函数把文本改为 `We discuss dynamics, dynamics today.`，再执行不带 API Key 的规则重新分段。

| 字段 | 重新分段前 | 重新分段后 |
|---|---|---|
| `text` | `We discuss dynamics, dynamics today.` | `We discuss dynamics today.` |
| `raw_text` | `Original ASR recording text.` | `We discuss dynamics, dynamics today.` |
| `manual_edited` | `true` | `false` |

另一个没有原始 ASR 字段的旧任务，重新分段后凭空得到 `raw_text="Historical edited text."`。任务级 `raw_segments` 没有被改写，本项并非声称所有原始识别数据丢失；确认的影响是人工正文再次被清理，段落级来源及人工编辑标记不可信。

**修复与验收：** 将段落分组与文字清理分离，重新分段应保留已保存的当前文字；仅在有可靠原始映射时重建 `raw_text`，无原始数据的旧任务应保持缺失并明确说明。保留人工编辑来源。加入人工重复词、标点、已校正正文、无 ASR 旧任务的回归，分别检查当前文本、原始文本和编辑标记，不能只检查段落数量。

**证据：** [update-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/update-results.json) 的 `resegment_provenance`；[update_probes.py](/Users/skmacair/work/transcriptor/audit/2026-11-27/update_probes.py) 的 `resegment_provenance()`。

## U02 · P2：删除任务后仍主动发起新的 AI 请求

**位置：** [main.py:714](/Users/skmacair/work/transcriptor/app/main.py:714)、[main.py:738](/Users/skmacair/work/transcriptor/app/main.py:738)、[main.py:806](/Users/skmacair/work/transcriptor/app/main.py:806)、[translation.py:153](/Users/skmacair/work/transcriptor/app/translation.py:153)、[translation.py:275](/Users/skmacair/work/transcriptor/app/translation.py:275)、[translation.py:372](/Users/skmacair/work/transcriptor/app/translation.py:372)、[segmentation.py:169](/Users/skmacair/work/transcriptor/app/segmentation.py:169)、[segmentation.py:258](/Users/skmacair/work/transcriptor/app/segmentation.py:258)。流水线也调用同一未传取消回调的语义分段函数，见 [pipeline.py:215](/Users/skmacair/work/transcriptor/app/pipeline.py:215)。

新路由只在调用 AI 前检查删除标记；翻译、译文校正和语义分段的批次循环、兼容回退、退避重试没有贯穿取消检查。原有正文校正路径的保护未覆盖这些新增调用。

**复现：** 通过真实 API 发起 21 段翻译，或发起包含两个长说话人区间的重新分段。模拟外部接口在首个请求期间执行真实任务删除，再分别返回 200、400、503，记录之后的新请求。

| 操作 | 首请求返回 | 删除完成后额外请求数 |
|---|---:|---:|
| 翻译及译文校正 | 200 | 3 |
| 翻译及译文校正 | 400 / 503 | 各 4 |
| 语义重新分段 | 200 | 1 |
| 语义重新分段 | 400 / 503 | 各 2 |

翻译的后续请求包括译文校正和下一批翻译；400 / 503 还触发兼容回退或重试。最终路由返回 404，目录没有重建。问题在于删除后仍提交新内容并可能产生费用，不是要求撤回已经发出的 HTTP 请求。本次没有发生真实外部服务调用。

**修复与验收：** 将每任务取消判断传入上述函数，覆盖每批开始、翻译与校正之间、每次 POST、兼容回退、退避等待前后以及结果应用。验证首请求期间删除后，新请求数为 0、结果不写回、目录不重建，并覆盖正常返回、400 / 422、429 / 5xx、连接异常及流水线调用。取消应作为明确终止原因，不能误作普通失败后继续回退。

**证据：** [update-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/update-results.json) 的 `translation_delete`、`segmentation_delete`；[update_probes.py](/Users/skmacair/work/transcriptor/audit/2026-11-27/update_probes.py) 中同名函数。

## U03 · P2：并发导出的响应内容不符合各自参数

**位置：** [main.py:946](/Users/skmacair/work/transcriptor/app/main.py:946)、[main.py:975](/Users/skmacair/work/transcriptor/app/main.py:975)、[main.py:995](/Users/skmacair/work/transcriptor/app/main.py:995)。

`_prepare_export()` 在任务锁内按请求参数重写固定的 `transcript.*` 文件，离开锁后返回同一路径；`FileResponse` 稍后才读取文件。原子替换确保文件写入完整，但另一次请求可在首次响应读取前覆盖该文件。

**复现：** A 请求关闭译文，准备好的文件确实不含译文；暂缓 A 的文件响应读取。随后 B 请求包含英文译文并覆盖同一路径，再让 A 的真实 `FileResponse` 发送响应。A 实际收到的 Markdown 和 Word 响应均包含 `SYNTHETIC_TRANSLATION_NOT_REQUESTED`。

该证据使用真实导出处理函数及 ASGI 文件响应发送，确认了响应体内容，不只是观察两个路径相同；通过确定性控制执行顺序复现窗口，并非并发压力测试。用户选择“不包含译文”可能失效，也可能收到其他导出请求所选的内容版本。

**修复与验收：** 为每个响应创建不可变的独立导出快照，完成传送后再清理；不要让不同参数的请求覆盖仍待发送的文件。以相反译文开关、不同目标语言和修改期间导出交错执行，断言每个真实响应体均匹配其参数及约定的内容快照，覆盖 Markdown 和 Word。

**证据：** [update-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/update-results.json) 的 `export_overlap`；[update_probes.py](/Users/skmacair/work/transcriptor/audit/2026-11-27/update_probes.py) 的 `export_overlap()`、`stream_file_response()`。

## U04 · P2：分句后的片段不一定是完整句子，段落约束仍可失效

**位置：** [formatting.py:139](/Users/skmacair/work/transcriptor/app/formatting.py:139)、[formatting.py:242](/Users/skmacair/work/transcriptor/app/formatting.py:242)、[segmentation.py:78](/Users/skmacair/work/transcriptor/app/segmentation.py:78)。产品规则见 [AGENTS.md](/Users/skmacair/work/transcriptor/AGENTS.md)。

`split_segments_at_sentences()` 对每个 Whisper 片段单独分句，保留尾部残句，但未把它与下一个片段开头接续。规则分段依赖前片段句末和后片段首字母大写等条件；AI 计划修复则将几乎所有片段间隙当作合法断点，并把片段数当作句数。

**复现：** 构造 25 个同说话人英文片段，每段为 `finished item {i}. then we`，模拟句子开头落在前一片段末尾、下一片段以小写继续的情况。预处理得到 50 个片段后：

- 无 AI 时仅产生 1 段，包含原文 25 个句末；产品计数函数报告 26 句，因为清理又给末尾残句补了句号。
- 模拟 AI 返回断点 `[10]`，安全修复得到 `[10,20,30,40]`，四处均落在 `then we` 之后。第一段以 `Then we.` 结束，把未完成的句子补成句号。

规则回退仍可能把长同说话人内容合成巨大段落，AI 路径也不能确保只在真正句界断段。此处结论限定于已复现的跨片段英文残句及小写接续，不声称所有语言或所有转写都会出现。

**修复与验收：** 先在连续同说话人流中重组完整句子，保留时间与来源映射；仅在完整句界允许分段，按实际句数约束 AI 计划。规则回退不应把首字母大写作为唯一的后续句界条件。加入跨片段残句、小写接续、多个句子共用片段及说话人切换用例，检查正文不被补成残句、目标约 10 句、AI 不超过 12 句，且不跨说话人。

**证据：** [update-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/update-results.json) 的 `segmentation_boundaries`；[update_probes.py](/Users/skmacair/work/transcriptor/audit/2026-11-27/update_probes.py) 的 `segmentation_boundaries()`。

## U05 · P2：章节保存仍能将健康任务写成损坏任务

**位置：** [main.py:645](/Users/skmacair/work/transcriptor/app/main.py:645)、[main.py:659](/Users/skmacair/work/transcriptor/app/main.py:659)、[utils.py:364](/Users/skmacair/work/transcriptor/app/utils.py:364)。这是 [REVIEW-4](/Users/skmacair/work/transcriptor/audit/2026-11-11/REVIEW-4.md) 的 R05 / A08 遗留问题。

读取层拒绝超过 2,592,000 秒（30 天）的时间，但 `update_chapters()` 只解析时间，没有在写入前应用同一范围校验。`mutate_job()` 校验旧数据，修改后直接保存；导出文件更早在修改函数内部写出。

**复现：** 对健康任务通过真实章节保存 API 提交两章，首章为 0，第二章分别取边界值与越界值，避免首章自动归零掩盖问题。

| 第二章起点 | 保存返回 | 随后详情 | 列表摘要 |
|---|---:|---:|---|
| 2592000 | 200 | 200 | `corrupt=false` |
| 2592001 | 200 | 422 | `corrupt=true` |
| `"43200:01"` | 200 | 422 | `corrupt=true` |
| 1e20 | 200 | 422 | `corrupt=true` |

越界请求均返回成功，任务及导出文件集合的哈希发生改变，健康对照任务仍正常。这是合法保存入口制造其自身无法读取的数据，不是手工损坏文件。读取侧 35 组时间合同测试仍符合预期，问题在写入边界。

**修复与验收：** 在修改任务和生成任何导出之前统一校验时间有限性与范围；无效输入应返回明确 4xx，原任务与全部原导出字节保持不变。仅给 `load_job()` 或最终保存加校验不足以回滚已写出的导出。覆盖普通数值、上界、越界数值、越界时间字符串、极大有限值和相关其他章节写入来源。

**证据：** [review4-time-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/review4-time-results.json) 的 `chapter_write_contract` 和 `read_contract`；本轮直接重跑未修改的 [review4_time_probe.py](/Users/skmacair/work/transcriptor/audit/2026-11-11/review4_time_probe.py)。

## U06 · P2：Web 章节状态已更新，但实际章节区域仍为空

**位置：** [app.js:318](/Users/skmacair/work/transcriptor/app/static/app.js:318)、[app.js:538](/Users/skmacair/work/transcriptor/app/static/app.js:538)、[app.js:498](/Users/skmacair/work/transcriptor/app/static/app.js:498)。这是 [REVIEW-4](/Users/skmacair/work/transcriptor/audit/2026-11-11/REVIEW-4.md) 的 R02 / A05 遗留问题。

`refreshJobState()` 接受新状态后，只要仍在正文编辑模式就跳过整个 `renderJob()`。过期保存响应刷新后提前返回，不结束本次编辑；退出编辑又只渲染正文区域，章节区域没有得到更新。

**复现：** 对任务 A 发起自动分章并保存新正文；服务器保存正文，暂缓保存响应，先释放包含 1 个章节的分章响应及其刷新，再释放旧保存响应。全部请求完成后：`state_chapters=1`、实际 `rendered_chapter_rows=0`、`chapter_busy=false`、`editing=true`。再次显式刷新以及退出编辑，章节区域仍是 0 行；重新选择任务可以重绘。

服务器章节没有丢失，新正文和编辑草稿也得到保留。缺陷是用户看不到已完成的分章结果。独立探针运行实际处理函数和实际 `renderJob`、`renderChapters`、`renderTranscript`，使用最小 DOM 与模拟网络；它不是完整浏览器视觉测试。

**修复与验收：** 接受新状态时独立更新章节等不依赖正文草稿的区域，同时保留正在编辑的正文。按保存请求和草稿版本处理保存完成状态，不能用清空新草稿换取重绘。覆盖两种响应顺序、保存后新草稿、刷新失败后恢复，断言实际章节 DOM、正文和草稿，而不只检查 `state.job`。

**证据：** [review4-web-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/review4-web-results.json)，重点是 `chapter_response_before_save`；本轮直接重跑未修改的 [review4_web_probe.js](/Users/skmacair/work/transcriptor/audit/2026-11-11/review4_web_probe.js)。

## U07 · P2：损坏字段通过服务端校验，原生详情仍无法解码

**位置：** [utils.py:90](/Users/skmacair/work/transcriptor/app/utils.py:90)、[utils.py:203](/Users/skmacair/work/transcriptor/app/utils.py:203)；客户端契约见 [Models.swift:63](/Users/skmacair/work/transcriptor/macapp/Sources/Transcriptor/Models.swift:63)、[Models.swift:122](/Users/skmacair/work/transcriptor/macapp/Sources/Transcriptor/Models.swift:122)。

服务端没有验证段落 `id` 和任务 `resegment_warning` 的类型，真实 Swift 模型则分别要求可选字符串。可选字段允许缺失，不代表出现时允许任意类型。

**复现：** 在两个合成任务中分别放入 `paragraphs[0].id=123`、`resegment_warning={"unexpected":true}`，通过实际 API 获取列表和详情。两者均为 `corrupt=false`、详情 200。将响应原样交给真实 `Models.swift` 和采用 `convertFromSnakeCase` 的 `JSONDecoder`，两份详情均出现 String 类型不匹配；健康详情成功，3 个列表摘要全部解码成功。

实际影响是损坏任务被列为健康、原生详情打不开，不是启动或整张任务列表崩溃。

**修复与验收：** 按当前公开的 Swift 数据契约补齐服务端字段校验，并检查新增字段是否同步进入验证。损坏任务返回安全摘要及详情 422，保留原文件；合法缺省仍应兼容。继续用真实 API 输出、真实 Swift 模型验证，避免用宽容转换掩盖类型错误。

**证据：** [contract-cli-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/contract-cli-results.json) 的 `api_decode_fixtures`；[swift-decode-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/swift-decode-results.json)；[contract_cli_probe.py](/Users/skmacair/work/transcriptor/audit/2026-11-27/contract_cli_probe.py) 与 [DecodeContractProbe.swift](/Users/skmacair/work/transcriptor/audit/2026-11-27/DecodeContractProbe.swift)。

## U08 · P2：CLI 成功回退路径破坏 `--json` 输出

**位置：** [cli.py:345](/Users/skmacair/work/transcriptor/app/cli.py:345)、[cli.py:359](/Users/skmacair/work/transcriptor/app/cli.py:359)、[pipeline.py:224](/Users/skmacair/work/transcriptor/app/pipeline.py:224)。输出承诺见 [README.md:88](/Users/skmacair/work/transcriptor/README.md:88)。

CLI 的 `--json` 只关闭自身进度输出；流水线在 AI 语义分段不可用、正常退回规则分段时，仍使用 `print()` 向标准输出写诊断日志，之后 CLI 才打印 JSON 摘要。

**复现：** 调用真实 CLI 入口及流水线，以合成本地输入和替身模拟提取、ASR、说话人区分与校正，令分段函数抛出 `SegmentationError("synthetic offline failure")`。最终退出码为 0、任务状态为 `done`、四类导出均创建，但标准输出第一行为 `[transcriptor] AI 语义分段回退：synthetic offline failure`，随后才是 JSON；整体 `json.loads()` 失败，标准错误为空。

AI 不可用时回退是正常支持路径，脚本调用方不应因这条诊断信息而无法解析成功结果。

**修复与验收：** 将诊断统一写入标准错误，确保 `--json` 的标准输出满足已公布契约。通过真实 CLI 入口覆盖普通成功、AI 回退和失败路径，分别检查完整标准输出解析、退出码和标准错误，不要只解析最后一行。

**证据：** [contract-cli-results.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/contract-cli-results.json) 的 `cli_json`；[contract_cli_probe.py](/Users/skmacair/work/transcriptor/audit/2026-11-27/contract_cli_probe.py) 的 `cli_json()`。

## 验证结果与审计边界

| 验证 | 结果 | 证据 |
|---|---|---|
| Python 正式测试 | 107 个全部通过 | [python-tests.log](/Users/skmacair/work/transcriptor/audit/2026-11-27/python-tests.log) |
| 正式 Web 状态探针 | 通过 | [web-tests.log](/Users/skmacair/work/transcriptor/audit/2026-11-27/web-tests.log) |
| 正式原生探针 | 主探针、章节刷新顺序、格式化安全均 PASS | [native-tests.log](/Users/skmacair/work/transcriptor/audit/2026-11-27/native-tests.log) |
| Swift debug 隔离编译 | 成功；用户级缓存不可写警告，不影响编译完成 | [swift-build.log](/Users/skmacair/work/transcriptor/audit/2026-11-27/swift-build.log) |
| Web JavaScript 语法 | `node --check` 通过 | [verification.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/verification.json) |
| 来源保护及最终差异 | 已跟踪源码哈希、HEAD、差异检查 | [verification.json](/Users/skmacair/work/transcriptor/audit/2026-11-27/verification.json) |
| 独立缺陷复现 | U01–U08 的上述触发条件得到确认 | 各发现对应的脚本、JSON 与合成 fixtures |

独立复现脚本中的部分断言刻意断言“当前缺陷确实存在”；其执行成功不能称为功能正确性测试通过。修复后应将这些场景转为断言正确行为的正式回归测试。旧探针中观察型输出也应结合结果字段检查，不能只看进程退出码。

本轮未进行真实识别或翻译准确率评测、完整浏览器视觉测试、真实 4 GB 上传压测、真实跨站攻击演示、在线依赖漏洞扫描、安装 App 的实际启动或钥匙串授权测试，也未验证多进程共享数据目录。模拟响应顺序与模拟外部接口的证据足以验证所列逻辑路径，但不构成真实负载或攻击面的全面覆盖。

**关闭状态：** REVIEW-4 的 R02、R05 不能整体关闭。A01、A03、A04 等历史结论仅适用于当时已验证的路径，不应直接推广到新增重新分段、参数化导出、翻译及语义分段请求。未在本报告中列出发现的模块，也不代表已证明不存在问题。

## 独立复现方法

从项目目录执行以下命令。新增 Python 探针会自行覆盖数据、模型及会话配置，清除相关外部密钥环境变量，使用临时任务和替身接口；历史时间探针沿用其隔离支持代码。`/private/tmp/transcriptor-audit-rerun` 应为本次复现新建的空目录。不要将 fixtures 输出指定为真实任务目录。

```bash
cd /Users/skmacair/work/transcriptor
mkdir -p /private/tmp/transcriptor-audit-rerun
.venv/bin/python audit/2026-11-27/update_probes.py
.venv/bin/python audit/2026-11-27/contract_cli_probe.py /private/tmp/transcriptor-audit-rerun/contracts
node audit/2026-11-11/review4_web_probe.js
env -u TRANSCRIPTOR_DEEPSEEK_API_KEY -u DEEPSEEK_API_KEY \
  .venv/bin/python audit/2026-11-11/review4_time_probe.py /private/tmp/transcriptor-audit-rerun/times
swiftc -swift-version 5 -parse-as-library \
  -module-cache-path /private/tmp/transcriptor-audit-rerun/module-cache \
  macapp/Sources/Transcriptor/Models.swift \
  audit/2026-11-27/DecodeContractProbe.swift \
  -o /private/tmp/transcriptor-audit-rerun/decode-contract
/private/tmp/transcriptor-audit-rerun/decode-contract /private/tmp/transcriptor-audit-rerun/contracts
```

本轮既有结果和 fixtures 保留在本目录；重跑应另存输出，避免覆盖审计时证据。正式编译采用临时 `--scratch-path` 与缓存路径，没有执行 `macapp/build_app.sh`。
