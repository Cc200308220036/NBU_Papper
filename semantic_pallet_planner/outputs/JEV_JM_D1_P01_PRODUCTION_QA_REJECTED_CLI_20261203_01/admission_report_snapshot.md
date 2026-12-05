# JM-D1 固定 P01 生产批次准入交接

2026-12-03（Asia/Shanghai）。目标工作树为 NBU_Papper 主工作树，分支 `dev/jev-select` 跟踪 `origin/dev/jev-select`。拉取前工作区和暂存区干净，`git pull --ff-only` 显示已是最新。同步后 HEAD 与 `git ls-remote origin refs/heads/dev/jev-select` 一致，均为 `2fd39cf08ce56f0f173b40078334fc42c901cd4e`。本轮源码身份以冻结收据里的文件摘要为准，改动留在工作区。

## 冻结范围

- 从原 v13 运行归档核验 P01_ffcfcc6e4af4 第 10 个保存阶段。完整订单 19 件，已放 1 件且继承原 STABLE 和提交证据，到货游标 4。读取同一缓冲、原候选池和展示映射。固定首步保留原物理观察 ID `O4F_E0005`，四槽各自使用新的决策命名空间。
- A 为 `item_02` 的 `E2_00986aa3a14df465`，坐标为 `(-300, 87.5, 0)` mm。B 为同箱的 `E2_2aeba209df8e7121`，坐标为 `(80, -12.5, 0)` mm。两者均为 0°，尺寸均为 600×395×320 mm。
- 四槽固定 `A_R1 → B_R1 → B_R2 → A_R2`。独立许可、执行目录、allocation、ledger 和请求命名空间逐槽绑定。固定首步零发送，每槽后续上限 17，批次上限 68。历史材料中的零授权保持原有记录。
- 当前工作树源码、公共候选与物理保护、固定展示种子、v3 算法、容差和运行环境收在 `schedule.json`。四槽使用相同 `jev_no_memory`、固定 `jev-1.14.0`、30 秒超时与零重试。2026-12-03 查阅 TypeSafe 官方协议。 [System One](https://docs.typesafe.ai/api/system-one) · [Choice](https://docs.typesafe.ai/primitives/choice) · [Models](https://docs.typesafe.ai/models) · [请求规则及错误](https://docs.typesafe.ai/api/errors)

## 目标机命令

在目标主工作树根运行。准备命令已用于生成下方同一批次收据。生产入口要求独立 QA 保存绑定 `schedule_digest` 及按槽排列的 `permit_digests` 的 READY 收据。收据使用 `jev_jm_d1_production_review_v1`，由 QA 审核后填写 `reviewer`，并以仓库的规范 JSON 摘要计算 `record_digest`。完整字段参见 Schema。

| 操作 | 可能发送真实请求 |
|---|---|
| prepare | 否 |
| run | 是，须持独立 QA READY 收据 |
| resume | 是，须使用启动时同一 READY 收据及同一批次。SENDING 中断转 UNKNOWN_SEND |
| summarize | 否，只读 |
| cancel | 否，保留四槽分母和原停点 |

```bash
export PYTHONPATH=semantic_pallet_planner/src
D1_MODULE=semantic_pallet_planner.jev_select.packaging_d1_production
D1_BATCH=semantic_pallet_planner/outputs/JEV_JM_D1_P01_PRODUCTION_20261203_01
D1_REVIEW=semantic_pallet_planner/outputs/JEV_JM_D1_P01_PRODUCTION_QA_INPUT_20261203_01/independent_qa_ready.json

python3 -m "$D1_MODULE" prepare --documentation-checked-on 2026-12-03
python3 -m "$D1_MODULE" run --review "$D1_REVIEW" --api-key-file typesafe_api_key.md
python3 -m "$D1_MODULE" resume --review "$D1_REVIEW" --api-key-file typesafe_api_key.md
python3 -m "$D1_MODULE" summarize
```

## 证据与当前状态

- [正式冻结收据](../../../semantic_pallet_planner/outputs/JEV_JM_D1_P01_PRODUCTION_20261203_01/schedule.json)包含精确动作、配置、依赖和四槽许可。各槽 `ledger/permit.json` 为独立的许可副本。各槽第零条检查点记录固定首步 SELECTED，状态仍为 NOT_RUN。
- [送审交接](../../../semantic_pallet_planner/outputs/JEV_JM_D1_P01_PRODUCTION_QA_INPUT_20261203_01/handoff.json)登记固定收据摘要、验证命令和零真实发送结果。测试目录全部为临时根，独立小状态实际运行 v3。该批次正式 A/B 的选后监测待准入后进入公共流程。
- [独立 QA READY Schema](../../../semantic_pallet_planner/src/semantic_pallet_planner/jev_select/schemas/jm_d1_production_review_v1.schema.json)绑定该冻结批次。开发端准入为 `PENDING_INDEPENDENT_QA`。真实调用 0，研究结果 `NOT_RUN`，GP6 保持暂停。
