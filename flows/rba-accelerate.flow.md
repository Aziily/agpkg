---
agpkg_flow: 1
name: rba-accelerate
provenance: flow::local::rba-accelerate::main
harnesses: [dsh, claude, codex, agy]
main_entry: "主代理锁定基准、数值与测试防线并调度 ResearchBoost 性能优化"
main_exit: "主代理验收只读审计与性能验证门禁后汇总交付"
---

# rba-accelerate

> 主代理锁定 bench/**、numerics/** 与 tests/** 防线，调度 ResearchBoost 执行多阶段算法/算子加速优化，再经只读 verifier 审计与确定性门禁验收交付。

## Flow
1. **freeze_bench**: `[tool] gate::freeze(bench/**, numerics/**, tests/**)`
2. **rba_opt**: `[workflow] optimize::dagroup-pku::researchboost::main` (after: [freeze_bench])
3. **verify_audit**: `[agent] verify::local::verifier::main` (after: [rba_opt])
4. **final_gate**: `[tool] gate::verify` (after: [verify_audit])
