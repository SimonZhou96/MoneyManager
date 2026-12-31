# H37 目标 Mac 待验清单

传输包供有授权的验收者在隔离目录复验。版本与文件摘要随包提供。

## 解包复验

从包和整包校验文件所在目录运行，选用目标机已具备依赖的绝对 Python 路径。预检本身只读。两条复跑脚本会创建并清理独立的合成演练目录。

```sh
shasum -a 256 -c h37-mac-preflight.tar.gz.sha256
scratch=$(mktemp -d)
tar -xzf h37-mac-preflight.tar.gz -C "$scratch"
cd "$scratch/h37-mac-preflight"
shasum -a 256 -c SHA256SUMS
cat VERSION.json
python=$(command -v python3)
"$python" -IB stock_screener/worker/h37_p0_local.py
# 上一命令应返回 2 并输出 activation_blocked。
bash docs/h37-mac-preflight/run.sh "$python"
bash docs/h37-mac-preflight/verify-migration.sh "$python"
```

需要 macOS `sandbox-exec` 和 `VERSION.json` 中记录的四项 Python 依赖。复验应记录 macOS、CPU、Python、SQLite 与依赖版本。核对结果的字段、计数和退出码。SQLite 文件哈希用于核对同一演练内的重跑与回滚，跨运行时保留各自实测值。若目标环境缺少操作系统隔离，记录演练待验。

## 真实迁移和启用前待核

- [ ] 确认目标机、运行用户、旧程序版本、活动目录和 LaunchAgent 状态。确认跨机单实例排他与切换时点，避免两机重复处理。
- [ ] 按授权清点 `live.json`、`state.json`、临时文件、两代 SQLite 及 WAL、SHM、journal、备份。留存每个原件的来源、身份、时点、字节数和摘要，验证工作副本的一致性及介质恢复。
- [ ] 核对真实持仓、止损及离场证据，确认最后已提交闭柱、UTC 边界与 999 根连续上下文。无法确认的仓位或游标保持挂起。
- [ ] 逐笔对账待发、在途、未知、已确认回执、目标、业务键、尝试代际及审批链。确认真实渠道幂等性和回执查询能力。未知记录保持挂起，缺独立证据时由人工对账。
- [ ] 以经过核验的工作副本验证两代真实 SQLite 映射、失败重跑和回滚。检查恢复后的状态与已确认回执单调性，并记录可恢复边界。
- [ ] 核准生产阈值、监测、时效、行情来源、运行与渠道授权。签定真实前向计数和不可评估条件，再决定是否启用。

本次证据来自本机合成演练。目标机、真实状态、跨机排他、介质恢复、真实渠道和正式前向计样仍待验。
