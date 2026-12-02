# Answer Autopilot 自动化验证报告（L2）

> 由 `aa-maintain verify --write-report` 自动生成。

## 运行元数据

- **结论**  **自动化验证通过（AUTOMATED_PASS）**
- **验收状态**  `automated_passed=true` | `full_release_accepted=false` | `live_production_verified=false`
- **验证等级与特性**  `L2`，`native_ocr=true`
- **版本与提交**  `1.1.4+11bba6054be0`（branch `main`，dirty `false`）
- **运行时间**  `2026-12-02T09:36:56+00:00`（总耗时 `155.783 s`，样本与用例 `566`）
- **运行环境**  `Microsoft Windows [Version 10.0.26300.9974] (x86_64)` | `rustc 1.100.1 (20ddd0171 2026-11-25)` | `clippy 0.1.100 (20ddd01716 2026-11-25)` | Node `v24.19.0` | 维护工具 `0.1.0`
- **统计汇总**  通过 `10` | 失败 `0` | 跳过 `0` | 未执行 `0` | 环境受限 `0`

## 分项验证结果

| 检查项 | 状态 | 样本/用例数 | 耗时 (s) | 说明 / 失败原因 |
| --- | --- | ---: | ---: | --- |
| `rustfmt_managed_files` | `passed` | 8 | 0.144 | checked 8 managed Rust files |
| `rust_cargo_check` | `passed` | 0 | 17.321 | features=native-ocr |
| `rust_clippy_static_analysis` | `passed` | 0 | 16.677 | compile_ok=true, existing_warnings=112 |
| `rust_unit_tests` | `passed` | 11 | 48.028 | 11/11 unit tests passed, 0 ignored |
| `frontend_js_syntax` | `passed` | 1 | 0.045 | helpdesk/autopilot/ui/app.js syntax |
| `js_balance_worker_tests` | `passed` | 2 | 0.127 | 2 tests passed (TAP) |
| `rust_engineering_tests` | `passed` | 18 | 7.369 | 18/18 maintenance CLI tests passed, 0 ignored |
| `privacy_and_secret_gate` | `passed` | 421 | 1.103 | scanned=421, findings=0, external=builtin |
| `rust_fault_regression_suites` | `passed` | 58 | 64.949 | 58/58 integration and domain regression tests passed, 0 ignored |
| `fault_sample_catalog_coverage` | `passed` | 47 | 0.002 | verified=47, feature_skipped=0, documented_evidence_gaps=3 |

## 证据边界

- 自动化回归、性能基准与更新演练在隔离环境运行，付费模型调用数为 0，正式答疑群消息发送数为 0。
- 完整发布验收需要另行完成授权的测试群实机收发和受控模型抽检。
- 本地结果记录本次运行。远程 GitHub Actions CI 使用独立运行记录。
- 故障样本目录内标为 `reproducible_offline: false` 的项目需按 `docs/smoke-test-wechat.md` 完成受控验收。
- `aa-maintain metrics` 读取生产数据、账单与独立人工抽检。当前生产 L4 验收还要求只读探针确认该服务在线。
