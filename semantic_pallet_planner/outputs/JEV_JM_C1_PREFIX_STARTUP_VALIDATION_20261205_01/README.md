# C1 首对离线导入与启动校验

本机以 `1935dabd1fdcf8bdfadd944ef5ecff152ec05c7d` 为基线实现 `jev_jm_c1_prefix_import_v1`。注册范围固定为 baseline_3 / D0003，原链终点为 `stages/000022.json` 的 `DECISION_READY`。CLI 从原件构造 A、B 两份暂存起点，并在第二个进程回读验证，实际结果为 `STARTUP_VALIDATED`。[离线材料](startup_material.json) · [启动校验收据](startup_validation.json)

| 核对项 | 本机结果 |
|---|---|
| 原件及来源绑定 | 对照旧清单登记 32 份原件 SHA-256，逐次检查 activation、原任务、runtime task、完整原池及截至目标的 22 条检查点链。|
| 历史前缀 | 两个起点均保留游标 6、原缓冲和面积载荷账本。历史已放箱按顺序为 `item_02`、`item_04`、`item_03`，三次提交均保留原监测、提交、后续 READY 的 SHA-256 和 JSON 指针。历史提交不计入新事件账本。|
| 精确首步 | A 为 C11 / `E2_0b65efff8174d708`，B 为 C25 / `E2_6802a5efc30f83eb`。两侧共享同一在先状态和 48 个原候选，具有各自的新 job/decision 身份。公共观察和原映射保留，当前配置单独绑定。|
| 启动边界 | 调用共用检查点校验，两个离线起点均停在 `SELECTED`，当前动作未监测、未提交，新事件账本为空。封包标记为 `NON_EXECUTABLE`。|
| 拒绝路径 | 回读校验拒绝重封印的错误游标、替换动作和修改监测摘要。原件缺失或字节变化时停止。旧 P01 入口保留游标 4 的准入检查。|

本轮离线启动验证只到首步选定后的检查点。真实模型请求、订单执行、历史前缀重放、候选重建、稳定性求解、新放置和许可签发均为 0。新的真实 A/B 批次未注册，执行准入仍为 `NOT_READY`。此前 C1 增补包 108 个文件和另一工作树的 10 个锁文件逐项保全。

在仓库根复验：

```bash
out=semantic_pallet_planner/outputs/JEV_JM_C1_PREFIX_STARTUP_VALIDATION_20261205_01
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src \
  python3 -m semantic_pallet_planner.jev_select.packaging_c1_prefix --validate "$out/startup_material.json"
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=semantic_pallet_planner/src \
  python3 -m unittest semantic_pallet_planner.jev_select.tests.test_c1_prefix
```

[导入实现](../../src/semantic_pallet_planner/jev_select/packaging_c1_prefix.py) · [原件登记](../../src/semantic_pallet_planner/jev_select/configs/jm_c1_first_pair_registration_v1.json) · [定向测试](../../src/semantic_pallet_planner/jev_select/tests/test_c1_prefix.py) · [此前独立 QA](../JEV_JM_C1_SAVED_FIT_SUPPLEMENT_QA_20261205_01/receipt.json)

定向新测试 4 项、D2B 原件与边界回归 75 项、P01 离线配对回归 47 项、旧驱动拒绝路径 2 项均通过。D2B 和 P01 测试分进程运行以满足各自的模块隔离检查。P01 存档材料另以现有构造入口校验四个内存起点，均为原游标 4、原已放数 1、阶段 `SELECTED`，临时批次目录未创建。
