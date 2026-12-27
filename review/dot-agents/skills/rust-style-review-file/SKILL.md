---
name: qubit-rust-style-file-review
description: Use when a Rust style review worker is assigned one repository-relative main_file, rules_path, mode, and isolated worktree and must return a structured per-rule review result.
---

# 单文件 Rust 风格审查

开始前必须读取并遵守公共执行约束：[源码修改与命令收尾](references/source-editing.md)。本技能和交互式审查技能共用该文件，不维护约束副本。

此技能只处理调度器指定的一个 `main_file`。输入还包括 `rules_path`、`mode`（`fix` 或 `review`）、worktree 路径和输出 Schema 路径。工作目录为该 worktree；路径均以其仓库根目录为基准。不得自行枚举或领取下一个主文件。规则说明和证据使用简体中文；规则 ID、命令、路径和符号保留原样。

## 审查与修正

1. 完整阅读 `rules_path`、同目录的 `rust-file-header.md`、主文件及判断其角色和依赖所必需的上下文，包括适用的仓库约定。以规则文件索引为准逐个填写所有规则 ID，不因主文件角色省略规则；不适用时说明可观察的原因。搜索、机械检查与摘要只辅助定位，不能代替主文件全文阅读。
2. `inline_tests` 只记录调用开始时位于生产源码 `src/`（不含 `src/tests/`）的内嵌 `#[test]` 函数。主文件位于根 `tests/` 或 `src/tests/` 时，这些函数已处于独立测试树，`inline_tests` 返回空数组；仍须按测试规则审查文件。对每个内嵌候选逐项记录：`path`、`function`、`line` 始终是本次调用修改前的身份和坐标，函数名使用源码完整拼写，原始标识符保留 `r#` 前缀（如 `r#type`）；属性中的合法空白或注释不影响候选身份。即使随后迁移、拆分或删除测试也不改为新位置；迁移目标只在 `changed_paths` 中记录。`access_boundary_evidence` 同时说明被测契约、能否通过公共 API 构造和观察，以及确需的访问边界。公开行为能够通过公共 API 构造和观察时，结论为 `MOVE_TO_ROOT_TESTS`；真实 `pub(crate)` 合同且无法通过公共 API 构造或观察时，为 `MOVE_TO_SRC_TESTS`；确需访问普通 private 或必要 `pub(super)` 项时，为 `KEEP_INLINE`。同一模块混合这些情况时逐函数拆分，保留确需私有访问的测试；不得为了迁移扩大可见性或添加 test hook。候选枚举及调用前坐标与 `inline_tests` 的逐项匹配由调度脚本独立核对，不能用空数组代替检查。
3. `fix` 模式仅修正主文件和完成其风格修正必需的直接相关路径；可按需增删改移相关文件并同步模块入口、引用和测试发现。保持行为及公共 API，除非规则和本次任务明确要求变更。不得处理无关内容。复读主文件及自己修改的其他 Rust 文件，核对改动和必要的局部验证。新建及迁移目标由调度器加入完整审阅队列；已审文件或其读取上下文后来发生变化时，原结论失效，由调度器有限续审，避免无限循环。本次结果不替新增文件宣称已通过。`review` 模式只读，不修改工作树，不执行写盘格式化。
4. 对每条规则给出 `PASS`、`FAIL`、`FIXED` 或 `N/A` 和非空具体证据。`FIXED` 只用于本次调用实际修复的规则，须有修复后复核证据；前序会话已经修正而本次未改动的规则应为 `PASS`。`FAIL` 及无法完成的修正须进入 `unresolved`。记录实际读取路径、每个变更路径的动作与理由，以及已执行验证的命令、退出码和证据。未执行的验证不要虚构。逐文件工作结束后只返回符合指定 JSON Schema 的对象，不附加 Markdown 或说明文字。
5. `VERIFY-001` 由调度器在所有 worker 合并后统一执行，本次标记 `N/A`。单文件任务不执行 Cargo、Clippy、项目 alignment、style-check、测试或依赖解析，不修改 `Cargo.toml`、`Cargo.lock`、Git HEAD 和暂存区。项目已有依赖或环境问题不属于风格未解决项。fixture 中有意设置的错误属性、编译失败及诊断属于测试契约，必须保留。调度器仅在集成树执行全项目 alignment，必要时有限 agent 修复，随后进行 Rust 编译器纯语法检查，不要求完整项目构建通过。原始工作树的新提交及未提交变更在最终三方合并中保留；无法解决的冲突由调度器保留并报告。

DOC-001 使用调度器给出的当前文件 Analyzer 覆盖和诊断。记录 `coverage.evidence` 中的配置来源和模板。fix 模式按该文件 `diagnostics.help` 中建议的注释块修正文件头，保留已有合法年份和其余源码，仅按诊断说明填充剩余年份占位符。调度器未提供覆盖证据时，使用已安装的 `.infra/bin/style-analyze.sh --project <worktree> --files-from <清单> --standards <rules_path 所在目录> --format json` 获取证据。清单为仓库外 JSON 文件且只包含当前文件的仓库相对路径。配置或模板阻断写入未解决证据。

## 输出约定

输出对象的字段为 `main_file`、`rules`、`inline_tests`、`read_paths`、`changed_paths`、`unresolved`、`validations`。所有路径均为仓库相对路径。`read_paths` 只记录工作树内实际读取的源码和上下文；仓库外的输出 Schema 是运行协议文件，不放入此字段，不使用绝对路径或 `..`。

`validations` 是本次实际执行命令的审计历史，保留失败及后续修正记录，不为了结束会话删除失败记录或伪报成功。它不替代调度器的最终验收。移动、拆分或删除文件后，只对最终仍存在且本次实际修改的 Rust 文件做定向格式复查；每条记录应单独写出命令、退出码和证据，避免用复合命令的总体退出码代表其中各步骤均已执行。

`changed_paths` 的基线是本次调用开始时的工作树快照，绝不是固定 HEAD：工作树可能含有前序会话的未提交改动，这些既有差异不计入本次报告。本次没有实际修改时必须返回空数组，不能照抄 `git diff` 的累计路径。文件移动以原路径的 `MOVED_FROM` 和目标路径的 `MOVED_TO` 分别记录；删除记录 `DELETED`。`review` 模式的 `changed_paths` 必须为空。跨文件规则的证据中写明查阅的路径和判断范围；无法读取必要上下文或无法安全验证时如实记录未解决项，不能报通过。
