---
agpkg_flow: 1
name: research-parallel
provenance: flow::local::research-parallel::main
harnesses: [claude, agy, codex, dsh, opencode]
---

# research-parallel

> 主代理起点规划并拆解任务，3 路并行有向图节点（代码修改/测试验证/只读审查）在隔离工作树并发扇出执行，完成后汇聚至确定性 verify 门禁并交由主代理最终汇总交付。

## Flow
1. **coder**: `[agent] build::local::coder::main` (scope: [src/**])
2. **verifier**: `[agent] verify::local::verifier::main` (scope: [tests/**])
3. **reviewer**: `[workflow] verify::local::deep-code-review::main` (scope: [docs/**])
4. **final_gate**: `[tool] gate::verify` (after: [coder, verifier, reviewer])
