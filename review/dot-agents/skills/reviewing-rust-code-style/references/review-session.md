# 持久化审查会话协议

主入口是技能内 `scripts/review-session.py`，仅依赖 Python 标准库。所有命令返回 JSON；成功为 0，覆盖未完成/要求风格通过但失败为 1，非法输入或状态为 2。先用 `--help` 核实可用选项。以下 shell 示例中的绝对路径需换为真实路径，`review_driver`、`review_source`、`review_tree`、`review_session` 分别指入口、原仓库、隔离 worktree、仓库外会话目录。不要覆盖已有会话。

## 1. 原树检查与隔离

```bash
python3 "$review_driver" preflight --repo "$review_source"
```

保留输出的 HEAD、changes、dirty_fingerprint。dirty 包含暂存、未暂存和未跟踪变更。必须向用户展示实际变更概况并给出明确选择：

> 原工作树有未提交变更。继续：从 HEAD 创建独立 worktree，原改动完整保留但不带入此次审查；或停止。

不自动 stash、commit、reset，也不无视 dirty。仅当用户已经明确同意同一基线且指纹仍匹配时复用授权。若用户要审查当前 dirty 内容，先明确设计、确认可恢复的无损快照方案；不能擅自退回 HEAD 或假称本 CLI 支持该快照。当前 `init` 的 dirty approval 专指从 HEAD 继续。

调用 `using-git-worktrees`，使用其 `scripts/worktree.py init/add` 登记并创建独立 linked worktree，路径统一为 `~/.local/share/agent-worktrees/<task-id>/` 下的任务布局。禁止自行调用裸 `git worktree add`、复制源码或在 `/tmp` 建审查树。平台原生工具只有同时满足统一位置、持久登记和实际收尾核验时才能使用；现有外部隔离树不移动、不删除。创建失败时诊断并恢复隔离条件，不能在原树继续。不能拿复制目录、同路径、子模块或另一个无关仓库冒充。隔离树初始化时应干净，HEAD 与原树一致；原树中的无关改动不受影响。

```bash
python3 "$review_driver" init --repo "$review_tree" --source "$review_source" --session "$review_session" --mode review
```

仅在用户明确许可之后，dirty 原树的上述命令追加 `--dirty-approval "$approved_fingerprint"`。fix 授权使用 `--mode fix`。默认规则来自 GitHub qubit-ltd/rs-infra-style main 的完整规范快照，首次与恢复调用均检查远程并更新缓存；规则版本绑定目录内全部文档。缓存目录由脚本解析，不从本地 rs-infra-style checkout 或技能 references 加载。会话记录来源与 commit。远程不可用时明确失败，不使用旧快照继续审查。自定义 `--rules FILE` 只绑定该自定义文件，供定制或程序测试，不能把其门禁通过冒充完整默认 Rust 规范审查，也不是缩减技能规则的授权。状态及报告必须置于两个仓库根和待清理的任务布局之外。

## 2. 范围与调度

`init` 首先从 Git tracked 和非忽略 untracked 路径建立 Rust 源文件范围，NUL 安全解析，只纳入 `.rs` 文件；路径中含 `generated/` 或 `vendor/` 目录的 `.rs` 文件记录为范围排除项。会话目录中的 `rust-source-list.json` 保存 `included` 完整路径列表和 `excluded` 路径及理由。先核对这份清单，再读取 `status` 中的文件数 N 并分工。普通非 Rust 文件不进入清单或进度分母；Cargo 配置和 Markdown 仅可作判断 Rust 规则所需的上下文。清单内每项带角色、内容哈希、行数和字节数。无法读取、非 UTF-8、二进制或链接形式的 `.rs` 文件不能静默 PASS，应记录阻断或显式边界排除；排除项不声称已读。`verify` 核对源文件范围、排除项和持久清单，范围变化后先 `sync`。

| 清单内 Rust 文件数 N | 执行方式 |
| --- | --- |
| N ≤ 20 | 主 agent 使用 worker `main` 亲自逐文件审查及验证。 |
| N > 20 | 并行启动 `min(10, ceil(N / 20))` 个审查 subagents；21 文件为 2 个，126 文件为 7 个，200 文件为 10 个。主 agent 协调文件任务；全部完成后由主线程运行统一门禁。 |

调用 `status` 获得 execution_mode 和 recommended_workers；范围新增跨过阈值时重新分工。按目标数发起 subagent 创建，让成功启动的 workers 同时执行互不相交的文件任务。某个 worker 启动失败时记录原始错误，查明是工具配置、派单输入、临时故障还是明确的并发上限；保留其他已运行 workers，并在解决失败原因后补派该任务。一次失败不能证明运行时只支持一个活动 subagent，也不能据此把整个审查改成串行。只有明确证实较低的并发上限时，才保持运行时允许的最大并发数，排队剩余任务。所有 worker 均无法启动且无法继续时才记录真实工具阻断；主 agent 不越权读源码。可委派 integration worker 汇总跨文件规则与 Rustdoc 统计；最终 alignment、style-check 与编译检查始终由主线程执行。

各 worker 共享同一个隔离任务 worktree，文件 owner 互斥。派单包含会话/工作树绝对路径、Rust 源文件清单、worker ID、模式、同一 commit 的完整远程规范快照及本协议、报告周期、精确且互不相交的完整文件路径集合，并禁止跨 owner 写入。目录/模块分工不足以证明互斥。worker 对派单路径必须显式调用 `next --path PATH`；CLI 在跨进程锁内原子领取指定的 pending 文件，并拒绝未知路径、其他 owner 正持有的路径或当前 worker 已持有另一文件的请求。省略 `--path` 会退回全局队列，只供单 worker 顺序执行。`read`、`record`、`rule`、`refresh-file` 和 `finish-file` 均要求当前 owner。fix 模式授权 worker 在隔离 worktree 内按需要修改、拆分、新建、删除或移动项目文件，无须逐项征求用户同意。owner 可直接调整自己持有文件；操作会影响其他 owner、文件路径或 manifest 时，协调者先停止并 requeue 受影响及其他 active worker，使所有 owner 释放，然后由任一 worker 执行文件操作并 `sync`，最后按新清单重分任务。这里的协调用于互斥和状态同步，不是审批。不同 owner 可并行审阅并修正各自文件。所有 worker 完成并释放 owner 后，由主线程统一执行 alignment、style-check 与编译检查；worker 不运行这些全仓命令。主 agent 不通过重复读源码代替 workers 的真实审查。

## 3. 每个文件的闭环

```bash
python3 "$review_driver" next --session "$review_session" --worker worker-1 --path src/parser.rs
python3 "$review_driver" read --session "$review_session" --worker worker-1 --max-chars 4000
```

实际阅读返回的 text，核对 path、hash、字符半开范围、行范围、总字符数及块尾 token/footer；边读边检查相邻源码。工具输出截断、未见 footer 或未理解该块时不得确认；缩小 max-chars 重新 `read`（旧 token 随之失效）。未确认时重复 read 返回当前块，不能跳到末尾。空文件也必须确认空块。

```bash
python3 "$review_driver" record --session "$review_session" --worker worker-1 --token "$seen_token" --note '第 1–36 行：逐项核对类型定义与私有 helper；发现 parse 缺错误条件说明，待全文后归入 DOC-002。'
```

note 是真实阅读观察，不能写“已读”批量占位。逐块 `read → record` 到 EOF，再逐个规则登记。以下只是单条示例，不能作为批量通过模板：

```bash
python3 "$review_driver" rule --session "$review_session" --worker worker-1 --id DOC-002 --status FAIL --evidence 'src/parser.rs:1–92 全文已核对；生产项目 8 项，7 项有语义文档，parse 在第 42 行缺错误条件；影响调用者错误处理，建议补充条件。完整项目清单见仓库外证据文件。'
```

每个索引 ID 均需非空具体证据。PASS 写检查范围与判断，FAIL 写每项位置/影响/最小修复方向，N/A 写可观察理由，fix 模式的 FIXED 还需原问题及单文件语法解析证据；最终风格和编译检查结果作为统一 validation 记录。不得以循环给所有规则统一 PASS，也不接受仅凭角色推定 N/A。DOC-002/003 证据保存每个生产 Rustdoc 项目的行号、状态与总数；长清单可存仓库外并由 evidence 引用，汇总前核对逐项与计数一致。

```bash
python3 "$review_driver" finish-file --session "$review_session" --worker worker-1
```

只有全文连续块、全部规则结论、未漂移的哈希都满足才能完成并释放 owner。FAIL 仍计“检查完成”，不计“风格通过”。无可领取文件不等于会话完成。

fix 模式发现当前文件的 FAIL 后，该 worker 暂停本文件其余规则及下一文件的审查，在当前 owner lease 内立即修正；其他 workers 继续并行处理各自持有的文件。先完成该文件全文阅读，才能登记规则结论。修复应保持行为不变；需要改变行为的修正应记录并停止，本技能不负责行为修复。每次单文件修复后仅做不写盘的语法解析检查；解析成功就 refresh、复读、finish-file 并继续清单，不运行 alignment、cargo check 或其他全仓检查。可用项目固定 toolchain 的 `rustfmt --emit stdout --config skip_children=true --edition <项目 edition> <文件路径> >/dev/null` 解析当前文件。修正完成后执行：

```bash
python3 "$review_driver" refresh-file --session "$review_session" --worker worker-1 \
  --evidence '修正依据、行为影响判断及当前文件语法解析命令和退出码'
```

`refresh-file` 只允许 fix 模式当前 owner 使用，要求该文件确有内容变化、规则文档未变、Rust 文件范围未变；其他 Rust 文件若同时变化，必须仍由不同的活动 worker 持有。未被其他活动 worker 持有的路径发生变化时拒绝刷新。它把旧哈希、旧规则记录和修正证据写入审计事件，重置当前文件阅读与规则记录但保留 owner lease；然后 owner 必须从头完整重读并逐 ID 重新判断，修复项用 `FIXED` 记录原问题及新证据。文件没有 FAIL、内容未变或 lease 不匹配时拒绝。发现多条问题时，每次修正后都刷新并重读；跨文件/范围变化走停止 worker、requeue、sync 流程。所有文件完成后由主线程运行 `.infra/bin/align-ci.sh`；若改动 Rust 文件则 sync 并复核受影响文件；随后检查最终改动范围，并由主线程运行 `.infra/bin/style-check.sh` 与 `cargo check --workspace --all-targets`；独立 fuzz Cargo crate 也需编译检查。只有最终统一门禁结束后才登记 validation 与 verify。

## 4. 进度、阻断与恢复

worker 每完成一文件或每 30 秒向主 agent 发送会话路径、worker ID、当前路径、状态与发现。主 agent 不凭摘要累加计数，至少每 60 秒从状态向用户发送：

```text
已完成：37 / 126 个文件，进度 29.4%
当前文件：src/parser.rs、tests/parser_tests.rs
```

```bash
python3 "$review_driver" status --session "$review_session" --human
python3 "$review_driver" heartbeat --session "$review_session"
```

heartbeat 只检查汇报截止时间。**实际发送用户进度之后**才执行 `heartbeat --record`，不能用它冒充已发消息。首次 init 即应汇报。长命令使用可恢复异步执行并在等待间隙报告，避免无反馈的长阻塞。

真实不可读、权限、缺少必要工具或必要输入不可用才是阻断。文件阻断使用 `block --worker ID --reason TEXT`，保留证据并释放 owner，继续可独立任务。文件多、上下文少、时间压力不是 BLOCKED 理由。不要把“工具未运行”记为一次实际执行的 FAIL 来通过门禁。

上下文将耗尽或 worker 中断时先执行 `report` 生成 checklist.md 和 resume.md，保留当前块与规则状态，压缩/换 worker 后继续。先确认旧 worker 已停止，协调者才能 `requeue --path PATH --reason TEXT`；旧 owner/token 失效，历史和可复用已确认记录保留。禁止两个 worker 同时接管同一文件。

恢复者读取 resume 和 `status`，通过原 worker ID 的 `next` 恢复，或在停止旧执行者后显式 requeue；不要从对话记忆猜下一个文件。并行模式的 resume 不保存 worker 派单归属，也不会自动把全局队首指派给 `worker-1`；协调者先核对原派单，再让对应 worker 使用 `next --path PATH`。按持久状态的准确阶段执行：全文尚未确认时继续 `read → record`；全文已确认但有缺少的 ID 时执行相应 `rule`；全部 ID 齐全时执行 `finish-file`。resume 中的 `rule` 模板要求执行者先为状态和证据环境变量赋真实值，不能原样填空或统一 PASS；已到 rule 阶段不要重新调用必然失败的 read。不得编辑 state、重建空会话绕过缺项或把 Markdown 当状态写入通道。损坏/缺失状态必须报告并恢复可信状态，不能假设先前已通过。

## 5. 变更与集成

拆分文件、修改非 owner 文件、移动/新建/删除路径等影响其他 owner 或 Rust manifest 的操作前，先停止 workers 并 requeue 活跃文件。由当前获分配 worker 按任务需要执行这些操作，不需要用户逐项批准；随后执行：

```bash
python3 "$review_driver" sync --session "$review_session"
```

有 active owner 时 sync 拒绝，以免采集并发修改的快照。修改文件的当前版本块确认与规则全部失效；新增文件 pending；删除或移动的旧路径从当前分母移除但保留审计历史，新路径 pending。同步前记录拆分/删除/移动原因、旧路径和新路径，并检查对应 diff，避免用删除或移动掩盖未解决的 FAIL。默认远程规范目录中任一文档变更都会令全部检查失效；任一缺失都会拒绝沿用旧结论，须恢复文件后再 sync。自定义规则会话仅对其自定义索引做相同版本检查。任一范围/内容变更均使仓库规则和验证证据失效，需重新完成；status 本身不会偷偷重置活跃阅读状态。verify 发现漂移时必须 sync 后再读，不能复用旧哈希的 PASS/FIXED。非 Rust 文件的相关修改不进入 Rust manifest，但仍须留在最终 diff 并接受适用验证。

所有 Rust 源文件完成后逐 ID `repository-rule --id ID --status ... --evidence ...`，聚合跨文件组织、测试映射及 Rustdoc 总数，不能掩盖文件 FAIL。integration worker 可引用实际审查者的完整证据；若还需读取文件才能判断，由其亲自读取并记录。

通过 `validation --name NAME --status PASS|FAIL|N/A --evidence TEXT` 保存真实命令、工作目录、退出码、输出文件、范围与未运行理由。review 至少需要 mechanical、semantic；fix 还需 alignment、diff、compile。mechanical/semantic/compile 不可 N/A。其他项只有确实不适用时 N/A；缺少必要工具不等于不适用。由主线程按 SKILL.md 的 VERIFY-001 顺序执行最终 `.infra/bin/align-ci.sh`、`.infra/bin/style-check.sh` 和 `cargo check`，记录不能代替执行。验证绑定当前 manifest/rules 版本。

## 6. 门禁与产物

```bash
python3 "$review_driver" verify --session "$review_session"
python3 "$review_driver" report --session "$review_session"
```

`verify` 重新核对范围、哈希、全部块、逐文件/仓库规则及验证；失败返回精确缺项和 next_action，应继续处理。0/0 或全部文件被排除不表示审查完成。coverage_complete=true 允许保留已充分审查的 FAIL；style_passed=false 必须明确报告未通过。声称风格通过或修正完成前另运行 `verify --require-passing` 并确认真实语义与验证证据。

rust-source-list.json 保存先于分工确定的 Rust 源文件范围及排除原因；checklist.md 包含元数据、文件状态、逐规则证据、仓库结论、验证和剩余范围；resume.md 包含恢复命令、角色和未完任务。生成报告不结束未完成工作，也不替代 verify。工具提供原子状态、跨进程锁和审计历史，只能证明记录满足结构约束；不能证明模型理解、诚实或防止伪造。脚本不会创建 subagents、发送用户消息，也未安装能阻止 agent 结束的运行时 hook。

## 远程规范更新与恢复

每次默认会话命令先核对 main 并校验/更新完整缓存，读取最新快照。若规范改变，
verify 不得继续声称通过，其他需要当前规则的操作要求先停止 worker、requeue 再 sync。
sync 绑定最新快照并重置已审结论。仅修改文件头或 README 模板同样失效。
显式自定义 --rules 会话不访问远程；其报告不能声称完整统一规范审查。
快照的 commit 记录在 state.json 的 standard_source 中。不要修改缓存或手工编辑 state。


## Worktree 生命周期核验

会话门禁不替代工作副本清理。收尾按 SKILL.md 的 Worktree 收尾运行统一 lifecycle inspect/cleanup/verify，列出 task ID、删除与保留路径及原因。修正未获授权整合时保留，不提交、不丢弃；中断恢复同一个任务记录，自动循环必须在清理核验通过后才能开始下一轮。
