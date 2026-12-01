# Answer Autopilot 自动化验证报告（L3）

> 本报告由 `python tools/verify.py --write-report` 自动生成。禁止篡改结果，禁止将隔离自动化通过或历史快照检查冒充完整发布验收/真实生产 L4 验收。

## 运行元数据

- **结论**：**隔离自动化门禁通过，待补齐实机/授权项方可完整发布验收（ISOLATED_PASS_PENDING_LIVE_ACCEPTANCE）**
- **验收状态拆解**：`automated_passed=True` | `full_release_accepted=False` | `live_production_verified=False`
- **验证等级与特性**：`L3`，`native_ocr=False`
- **版本与提交**：`1.1.0+c5cfa11aae78-dirty`（branch: `main`, dirty: `True`）
- **运行时间**：`2026-12-01T12:27:53+00:00`（总耗时 `55.6 s`，样本/用例总数 `493`）
- **运行环境**：`Windows-11-10.0.26300-SP0` | `rustc 1.100.1 (20ddd0171 2026-11-25)` | `clippy 0.1.100 (20ddd01716 2026-11-25)` | Node `v24.19.0` | Python `3.13.15`
- **统计汇总**：通过 `13` | 失败 `0` | 跳过 `0` | 未执行（需授权）`2` | 环境受限 `0`

## 分项验证结果

| 检查项 | 状态 | 样本/用例数 | 耗时 (s) | 说明 / 失败原因 |
| --- | --- | ---: | ---: | --- |
| `rustfmt_managed_files` | `passed` | 8 | 0.078 | checked 8 managed Rust files (untouched legacy files not mass-reformatted) |
| `rust_cargo_check` | `passed` | 0 | 1.601 | features=default |
| `rust_clippy_static_analysis` | `passed` | 0 | 1.937 | compile_ok=True, existing_warnings=78 |
| `rust_unit_tests` | `passed` | 2 | 4.581 | 2/2 passed |
| `frontend_js_syntax` | `passed` | 1 | 0.051 | helpdesk/autopilot/ui/app.js parsed cleanly |
| `js_balance_worker_tests` | `passed` | 2 | 0.128 | 2 tests passed (TAP) |
| `python_engineering_tests` | `passed` | 6 | 1.334 | 6 tests passed (metrics, ops, impact) |
| `privacy_and_secret_gate` | `passed` | 394 | 0.238 | scanned=394, findings=0, external=builtin |
| `rust_fault_regression_suites` | `passed` | 33 | 8.223 | 33/33 integration & 6-domain regression tests passed |
| `fault_sample_catalog_coverage` | `passed` | 29 | 0.000 | verified=29, feature_skipped=1, documented_evidence_gaps=3 |
| `release_build_and_version_identity` | `passed` | 1 | 18.124 | display_version=1.1.0+c5cfa11aae78-dirty, dirty=True |
| `performance_benchmark_gate` | `passed` | 7 | 18.482 | 7 benchmarks measured (no prior baseline compared) |
| `isolated_update_and_rollback_rehearsal` | `passed` | 10 | 0.591 | preflight_blocks_in_flight_ticket, preflight_passes_when_idle, dirty_tree_refused_for_formal_package, dev_package_marks_dirty_in_build_txt, package_manifest_and_quality_gate, tampered_package_rejected, online_sqlite_backup_and_layout_resolution, failed_update_quarantined_and_v1_restored_keeping_live_db, irreversible_schema_rollback_guard_enforced, deep_state_diff_blocks_same_id_or_ledger_mutation_until_disaster_auth |
| `live_wecom_test_group_verification` | `not_executed` | 0 | 0.000 | 实机企业微信「测试」群收发验证需人工在测试群触发并授权，不在此无头自动化中伪造。 |
| `live_paid_model_evaluation` | `not_executed` | 0 | 0.000 | 真实付费模型（DeepSeek/U2/有道）在线质量与延迟验证默认关闭，避免未授权计费。 |

## 证据边界与未覆盖声明

- 本报告中的自动化 Rust / JS / Python 回归与性能基准均在**隔离环境**执行，**真实付费模型调用数为 0**，**未向任何正式答疑群发送消息**。
- 若 `full_release_accepted=false`，代表尚有 `not_executed`（测试群实机收发、受控付费模型抽检）或 `env_limited` 项未执行，**不得视作完整发布验收已闭环**。
- 远程 GitHub Actions CI（`.github/workflows/ci.yml`）仅在实际推送到 GitHub 后才产生远程运行记录，本地执行结果不代替远程 CI 结果。
- `tests/fault_samples/catalog.json` 中标为 `reproducible_offline: false` 的硬件/视觉缺口未在此计作通过，仍需在受控本地环境或「测试」群按 `docs/smoke-test-wechat.md` 验收。
- 真实生产正确率、线上时延与云端账单由 `tools/metrics.py` 基于独立人工抽检与只读生产数据目录统计，历史快照检查不代替当前 Rust 生产版本 L4 验收。
