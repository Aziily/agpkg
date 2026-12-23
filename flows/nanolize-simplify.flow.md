---
agpkg_flow: 1
name: nanolize-simplify
provenance: flow::local::nanolize-simplify::main
harnesses: [dsh, claude, codex, agy]
main_entry: "主代理锁定测试基线并调度 Nanolize 精简重塑与范围约束"
main_exit: "主代理验收只读审计报告与确定性测试门禁并最终交付"
---

# nanolize-simplify

> 主代理锁定 tests/** 冻结防线，调度 NVlabs/nanolize 执行能力边界内代码精简，随后由只读 verifier 审计并经确定性门禁验收交付。

## Flow
1. **freeze_tests**: `[tool] gate::freeze(tests/**)`
2. **nanolize_run**: `[workflow] optimize::nvlabs::nanolize::main` (after: [freeze_tests])
3. **verify_audit**: `[agent] verify::local::verifier::main` (after: [nanolize_run])
4. **final_gate**: `[tool] gate::verify` (after: [verify_audit])
