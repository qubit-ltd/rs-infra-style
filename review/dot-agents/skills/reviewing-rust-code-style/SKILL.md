---
name: reviewing-rust-code-style
description: 当需要审查或修正项目自行维护的 Rust 源码风格、源码结构、Rustdoc 或 Rust 测试时使用。
---

**Cleanup ownership:** Only clean worktrees this task actually created and recorded under its own task ID/owner, including explicitly delegated same-task workers and dependencies. Existing, borrowed, external and other-task worktrees are out of scope, even when they share a source repository or appear during execution. Do not attempt their cleanup/recovery or block completion because they remain. No task-owned worktree means no working-copy cleanup is needed.



# Rust 风格审查

开始前必须读取并遵守公共执行约束：[源码修改与命令收尾](../rust-style-review-file/references/source-editing.md)。派单时传递此文件的实际绝对路径，要求每个审查、续修及集成修复 worker 实际读取并遵守；本技能与 `rust-style-review.sh` 共用该文件，不维护约束副本。

规则说明、会话记录和用户报告使用简体中文；规则 ID、命令、路径、符号和工具输出保持原样。项目生产 Rustdoc 仍按项目规则使用英文。

## 权威规则与授权

唯一事实源为 [qubit-ltd/rs-infra-style 的 main 分支规范目录](https://github.com/qubit-ltd/rs-infra-style/tree/main/doc/style-standard)。本技能只规定审查流程，不维护编码标准副本。

每次开始或恢复任务，先执行技能内缓存读取器（将 `<技能目录>` 换成当前技能代码目录）：

```bash
python3 "<技能目录>/scripts/rust_style_standard.py" --json
```

读取器每次查询远程 main commit，检查完整缓存的清单与摘要；缺失、损坏或过期即下载同一 commit 的全部规范文档，校验后原子发布。输出 `directory`、`repository`、`commit`、`digest`，将其记录在审查证据中。无法确认远程版本时停止依赖规范的工作并报告；不得静默使用旧缓存、references 中的迁移说明、CLI 旧副本或本地 rs-infra-style checkout。缓存位置遵循 XDG_CACHE_HOME。

实际审查者从返回的 `directory` 阅读 README、rust-coding-standard.md、rust-file-header.md，以及适用的 readme-structure.md、development-validation.md、alignment-design.md 和 consumption.md；再执行本技能的 [会话协议](references/review-session.md)。完整规范的索引 ID 均须记录，仓库级 README-001 在单文件审查中写 N/A 并说明边界；不得用源码审查宣称开发验收完成。冲突按当前任务、项目明确规则、远程统一规范、执行流程、仓库惯例、通用 Rust 惯例处理。上游规则与本技能流程有差异时，以远程规范为准并报告流程限制。

同次审查的 worker 使用同一已确认快照；恢复时必须重新核对远程，规则变化后停止并释放 worker，由协调者 sync 并重新派单后，worker 才能采用新快照重审。会话 CLI 每次操作都会重新确认远程默认规范；显式自定义 --rules 只用于定制或程序测试，不代表默认规范通过。

| 用户要求 | 模式 | 操作边界 |
| --- | --- | --- |
| 调用本技能，或要求检查、审查、修正 Rust 风格 | fix（默认） | 在隔离 worktree 中检查并直接修正；可按需要拆分、修改、新建、删除或移动项目文件，无须逐项询问。保持行为和公共 API，除非满足相应规则或任务要求的修改条件；完成技能要求的验证。不得把“检查”单独解释为禁止修改。 |
| 明确要求“只审查”“只报告”“不要修改”等只读边界 | review | 只读审查；记录存仓库外，不修改项目、不添加测试、不运行可写 alignment/formatting。 |

明确的只读要求优先于默认 fix。仅出现 `review`、`inspect`、`audit` 或 `report` 等词，不足以建立只读边界；结合用户完整意图判断。默认 fix 不需要再次询问是否修复发现的问题或执行相关文件操作。

generated/vendor 目录中的 Rust 文件不进入审查清单，须在仓库外清单中列出路径与排除原因；re-export 边界按远程 ORG-003 判断，包括其明确例外。修正仅处理保持现有行为的源码风格问题；测试、benchmark 与 fuzz 源码均纳入风格审查，但不运行这些目标。技能不授权提交、推送、丢弃用户改动或自动合并。

## 执行入口

1. **隔离：** 在原树执行 `preflight`。dirty 时明确让用户选择“继续：从 HEAD 创建 worktree，保留且不带入未提交变更”或“停止”。只有已明确作出同一基线选择才可复用授权；需要审查 dirty 内容时另行明确无损快照方案。两种模式都在独立 Git linked worktree 中工作，失败不得退回原树。必须使用 `using-git-worktrees` 的统一登记 CLI，在 `~/.local/share/agent-worktrees/<task-id>/` 创建并登记隔离树及所需依赖；各 worker 共享已分配树，不能自行建立其他布局或 `/tmp` worktree。会话证据目录必须在两个仓库及待清理的任务布局之外，避免证据阻止工作副本清理。
2. **先列清单，再并行分工：** `init` 从 tracked 与非忽略 untracked 路径中选出项目自行维护的 `.rs` 文件，先将相对仓库的完整路径写入仓库外 `rust-source-list.json`；generated/vendor 目录中的 `.rs` 文件单列排除原因。确认清单后，以纳入审查的 Rust 文件数 N 决定执行者：N ≤ 20 由主 agent 直接检查；N > 20 同时启动 `min(10, ceil(N / 20))` 个审查 subagents。某次启动失败时记录原始错误、排查并补派该 worker，已启动 workers 继续并行工作；不得从一次失败推断只允许一个活动 subagent。只有运行时明确证实并发上限低于目标数时，才保持可用的最大并发数并把剩余任务排队。派单时按清单把完整路径划成互不相交的文件集合，并把每份精确路径清单交给对应 worker；目录或模块边界只是提示，不能替代路径互斥。worker 必须对分工中的每个文件调用 `next --path <完整相对路径>`；不带 `--path` 会从全局队列领取首个待处理文件，不能用于并行分工。会话 CLI 的原子领取/单文件 owner lease 限制每个 worker 同一时刻至多拥有一个文件、每个文件只能有一个 owner。fix 模式中，实际 owner 可直接调整自己持有文件的内容和结构。拆分、移动、删除、新建文件等会改变路径或审查范围的操作，由任一 worker 在协调释放相关 owner 后执行；不要求固定由主 agent 或 integration worker 操作，也不需要用户逐项批准。主 agent 不接管并行 worker 的逐文件审查或修复；大项目中负责协调、查询状态和生成报告，并在所有 worker 完成后亲自运行最终门禁，不读源码、不修逐文件源码。独立 integration worker 可聚合跨文件规则和 Rustdoc 统计，不代替主线程运行 alignment 或编译检查。
3. **逐文件闭环：** 实际执行者通过 `next → read → record（逐块重复）→ rule（逐 ID）→ finish-file`，一文件检查完成再领下一文件。读取与当场检查不分离；禁止先 dump 全库再凭记忆填表。完整连续阅读及全部规则证据齐全才计数。由真正执行者记录，主 agent 不重复读取 workers 已检查的源码。
4. **持续汇报与恢复：** 每个 worker 每完成一文件或每 30 秒报告状态位置、当前路径和发现；主 agent 至少每 60 秒从 `status --human` 向用户报告。上下文不足就 `report` 保存续做信息并交接或压缩后继续，不能伪装成真实 BLOCKED，也不能因此提前宣称任务结束。续做位置以会话状态为准；规则须先重新核验远程。
5. **聚合与门禁：** 文件全部检查后，由执行者逐 ID 登记 `repository-rule`，记录所需 `validation`，执行 `verify` 并生成 `report`。大项目可由 integration worker 聚合跨文件规则和 Rustdoc 统计；最终 alignment、style-check 与编译检查及其 validation 证据由主线程按 VERIFY-001 执行并登记，再核对结果并汇报。

## 逐文件语义证据

审查文件角色包括生产 src、根 tests、src/tests、inline 测试、benches、fuzz、examples 和其他项目维护的 Rust 源文件。每个规则 ID 写 `PASS / FAIL / FIXED / N/A` 与具体证据；不适用仍须写可观察理由，不能按角色删除规则。真实不可读范围用 `block`，其余文件继续。Cargo 配置和 Markdown 可为判断 Rust 规则提供上下文，不进入逐文件审查清单。

机械检查、搜索、摘要、diff 和相邻文件仅辅助定位，不能替代清单内 Rust 文件的全文连续阅读。实际执行者逐一核对声明、字段、变体、方法、helper 和属性及相邻源码，不只看 `pub` 或匹配行。清单内无法读取的 Rust 文件按会话协议阻断；generated/vendor 排除项不声称已读或已通过。

为生产 src 建立 Rustdoc 项目清单，覆盖类型、别名、字段、变体及其字段、函数、方法、trait 方法、私有 helper、getter、setter、转发方法。每项记录路径、行号、结论，准确核对 DOC-002 与 DOC-003 的项目总数。通过 `rule --evidence` 记录各文件计数和清单（长清单可引用仓库外证据文件），`repository-rule` 汇总总数。src/tests、inline 测试、benchmark、fuzz、example 和明显局部测试 helper 不强求生产级逐项 Rustdoc。

每项失败记录规则 ID、路径、行号、观察证据、影响与最小修复方向；通过项记录检查范围及结论；N/A 说明边界。不能用统一套话或自动循环批量 PASS 代替判断。

## 机械检查与修正

在隔离 worktree 运行 `scripts/style-check.sh <worktree>`。如果工具安装在原仓库，运行时把 `RUST_STYLE_ANALYZE_SCRIPT` 指向原仓库 `.infra/bin/style-analyze.sh` 的绝对路径。把完整 TSV 与退出码保存在仓库外，并关联到会话证据。其 `FILE` 行用于辅助角色分类，不能替代会话 manifest；规则发现行和 SUMMARY 均须保留。退出码 1 表示发现，不妨碍继续审查；缺少命令、无效输出或非 0/1 退出需明确阻断，不能伪造成空结果。脚本通过不代表语义通过。

DOC-001 取同一固定规范快照和隔离 worktree 的 Analyzer 证据。用项目已安装的 `.infra/bin/style-analyze.sh --project <worktree> --files-from <清单> --standards <规范快照目录> --format json` 分析已登记的仓库外 JSON 清单。隔离树缺少已安装工具时，可从原仓库调用该入口的绝对路径，保持 `--project` 指向隔离树。保存报告与退出码，将相关路径的诊断和覆盖交给实际审查者。逐文件记录 `coverage.evidence` 中的配置来源和模板。fix 模式按该文件 `diagnostics.help` 中建议的注释块修正文件头，保留已有合法年份和其余源码，仅按诊断说明填充剩余年份占位符，随后以只含该文件的清单复查。Analyzer 报告配置或模板错误时，用 `block` 记录实际原因。

默认 fix 模式按发现逐项闭环：完成当前文件全文阅读并确认某条规则为 FAIL 后，该 worker 暂停本文件其他规则及下一文件的审查，在当前 owner lease 内立即修正；其他 workers 继续并行处理各自文件；操作可包括修改、拆分、增加、删除或移动文件。不得先扫完全库、攒齐问题后再集中修改，也不得把已授权修正留给用户或向用户请求逐项批准。修复应保持行为不变；若某项修正需要改变行为，应记录并停止该项修正，本技能不负责行为修复。每次单文件修复后，仅对该文件做不写盘的语法解析检查；解析成功就 refresh、复读、完成并继续下一文件，不运行 alignment、cargo check 或其他全仓检查。语法检查使用项目固定的 rustfmt/toolchain，例如 `rustfmt --emit stdout --config skip_children=true --edition <项目 edition> <文件路径> >/dev/null`。同一文件内容修改后，在 lease 内调用 `refresh-file --worker <id> --evidence <修正与验证证据>`；CLI 只接受 fix 模式当前 owner 的文件，要求目标内容确已改变、Rust 文件范围未变，且发生变化的其他 Rust 文件均由不同的活动 worker 持有，保留修正前 FAIL 历史并使旧哈希、阅读记录和规则结论失效。owner 随即完整重读该文件、逐 ID 重新判断，再 `finish-file` 释放 lease。一个文件存在多条 FAIL 时，逐项处理并在每次修改后刷新、重读；不得把多个已确认问题攒到审查阶段末尾。拆分、移动、增加、删除 Rust 文件，或需要同时改动其他 owner 文件时，先停止并 requeue 受影响的 active worker；协调者确认没有 active owner 后，任一被分配的 worker 都可执行操作并运行 `sync`，随后按新清单重分互斥路径并重新检查受影响文件。此协调只为避免并发写冲突和更新清单，不构成用户审批。非 Rust 文件的相关增删改移也已由 fix 模式授权；仍须检查最终 diff 并运行相关验证。所有 worker 完成并释放 owner 后，由主线程运行 `.infra/bin/align-ci.sh` 统一格式化；若格式化改变 Rust 文件，先 `sync` 并重新审阅变更文件，直至范围与内容稳定。随后主线程检查最终改动范围，运行 `.infra/bin/style-check.sh` 和 `cargo check --workspace --all-targets`；独立 fuzz Cargo crate 也执行编译检查。不由 worker 逐文件或逐批运行这些检查。只有重新检查后的修复证据充分才标 FIXED。

属性审查按远程规范 ATTR-001 逐项判断，查阅实际返回类型、trait 声明及宏调用上下文；记录证据，不能用行数、表达式数量或模板化结论代替判断。本技能不复制属性裁决规则。

## 验证顺序与完成条件

fix 模式遵守远程 VERIFY-001。本技能使用其中含编译检查的执行器档位，开始前告知用户验证范围：所有文件修正并完成语法复核、全部 owner 释放 → 主线程运行 `./.infra/bin/align-ci.sh` 整理格式 → 若格式化改变 Rust 内容则 `sync` 并复核受影响文件 → 主线程检查最终改动范围 → 运行 `./.infra/bin/style-check.sh` → 运行 `cargo check --workspace --all-targets`，并对仓库内独立的 fuzz Cargo crate 执行 `cargo check --manifest-path fuzz/Cargo.toml --all-targets`。只检查风格与可编译性，不运行测试、benchmark、fuzz、doctest、coverage 或 CI。review 模式只检查这些工具是否存在，不运行可写 alignment。

`verify` 的 `coverage_complete` 与 `style_passed` 是两个结论：完整检查仍可有 FAIL，此时只能称“审查覆盖完整，仍有风格问题”；只有 `verify --require-passing` 成功、真实语义证据充分且全部适用验证通过，才能称“通过”“干净”或“修正完成”。未读文件、缺规则、真实 BLOCKED、哈希漂移、缺验证均不得称完整。程序只能验证记录完整，不能证明理解、诚实或替代真实检查；未安装运行时 hook 时不能宣称已实现结束拦截。

最终链接仓库外 Rust 源文件清单、checklist 和 resume，说明授权与基线、纳入及排除的 Rust 文件数量、规则覆盖及角色数量、Rustdoc 项目总数、发现和修正、命令及退出码、未运行原因、剩余范围。发现按生产 src、根 tests、src/tests、inline、benches、fuzz、examples 和其他 Rust 源文件分组，区分覆盖完整与风格通过。


## Worktree 收尾

审查完成后停止 worker 和本轮命令，由协调者运行 `using-git-worktrees/scripts/worktree.py` 的 `inspect --task <task-id>`、`cleanup --task <task-id>` 和 `verify --task <task-id>`。review 模式的只读树应在清理后核实不再登记；fix 模式不授予提交、合并或丢弃修改的权限，含修正内容的树必须保留并报告路径及“未保存修正待用户整合”的原因。不得为清理而擅自提交或强制删除。用户已明确授权的整合完成后再清理并复核；会话记录与证据保留在任务布局之外。中断时保留原 task ID 和登记，恢复先 inspect，不能以新建任务绕过残留；未清理完不能声称生命周期完成。
