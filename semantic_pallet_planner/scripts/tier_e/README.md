# Tier-E 探索、诊断与汇总脚本落点目录

自 2026-12-12 起，依据 [AGENTS.md](../../../AGENTS.md) 与 [两档制协作与实验精简规范](../../../docs/02_阶段实施方案/Jev/Jev两档制协作与实验精简规范_20261207.md) 第 6 节：

- **放这里**：一次性探索实验、离线诊断、证据审计、论文汇总表/出图脚本（后续论文专用脚本也可单建同级 `scripts/paper/`）。
- **不放 `src/.../jev_select/` 根目录**：只有被 ≥2 个实验复用的稳定组件才沉淀进 `semantic_pallet_planner/src/semantic_pallet_planner/jev_select/`。
- **依赖边界**：新脚本只依赖公共核心或共享底座模块，禁止链式 `import` 历史一次性实验脚本，生产模块中禁止引入 `unittest.mock.patch`。
- **历史兼容**：2026-12-12 之前已提交在 `jev_select/` 中的既有 `packaging_tier_e_*.py` 保持冻结原位不动，不破坏历史归档与复现。
