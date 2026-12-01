# 离线性能基线生成与归档规范

为避免将易变的本机/提交绑定耗时基线写入 Git 跟踪文件而引发“更新基线 → 工作区变脏（`git_dirty=true`）→ 版本身份与基准来源循环矛盾”，**所有 `benchmarks/*.json` 均被 `.gitignore` 忽略，不提交进 Git 仓库**。

## 1. 本地优化前后同口径对照

```powershell
# 1. 在干净基线提交上采集并保存优化前基线（输出被 .gitignore 忽略，工作区保持干净）
python tools/bench.py --iterations 25 --require-clean --save-baseline benchmarks/baseline.json

# 2. 实施优化后，在同机同工具链执行前后对照（校验输出校验和、P50 ≤ +25%、P95 ≤ +50%）
python tools/bench.py --iterations 25 --compare benchmarks/baseline.json --out-md test-results/bench-diff.md
```

## 2. CI 与发布版本基线归档

- GitHub Actions CI（`.github/workflows/ci.yml`）在每次干净提交的 `windows-latest` 上运行 `python tools/bench.py --iterations 15 --require-clean --out-json test-results/bench-baseline-ci.json`，并随构建产物 `ci-verification-and-manifest` 按提交 SHA 不可变归档，不回写源码仓库。
- 正式发布候选验证（`python tools/verify.py --tier L3 --baseline <归档基线.json>`）可显式传入上一发布版的归档基线 JSON 执行回归门禁。
