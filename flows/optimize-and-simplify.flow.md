---
agpkg_flow: 1
name: optimize-and-simplify
provenance: flow::local::optimize-and-simplify::main
harnesses: [claude, agy, codex, dsh]
main_entry: "主代理锁定测试基线并统筹 ResearchBoost 优化与 Nanolize 精简迭代循环"
main_exit: "主代理验收目标指标、钩子审查与确定性门禁后最终交付"
---

# optimize-and-simplify

> Direct 2nd-level workflow composition: iteratively optimize with ResearchBoost, simplify with Nanolize, audit read-only with verifier, and enforce deterministic verification.

## Flow
1. `[tool] gate::freeze(tests/**)`
2. `[tool] loop` (max=3, until: `pytest passes AND main_agent: target metric improved and diff is clean`):
   - `[workflow] optimize::dagroup-pku::researchboost::main` -> `[workflow] optimize::nvlabs::nanolize::main` -> `[agent] verify::local::verifier::main` -> `[tool] gate::verify`

## Hooks
- **deep_review_guard** `[tool] hook` (on: `before_promote`, when: `files_changed >= 5`): run `[workflow] verify::local::deep-code-review::main`
