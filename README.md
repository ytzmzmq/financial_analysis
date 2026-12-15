# 医药板块风险收益比监控器

基于 V5.2 四因子分级判定的极端超跌状态检测系统，监控申万医药生物指数(801150)。不是底部预测器，是赔率改善状态识别器。

> 📌 **本仓库还包含农业板块周期监控系统**（`agriculture/` 子目录，当前为 V1.3 单边 HP 降级监控架构）：
> 每日 14:45 与医药**同一次运行**，微信**合并为一条推送**（Server酱），自动提交标题形如
> `[auto] 日期 医药:级别 农业:级别（农业一行快照）`。
> - 🌐 在线看板（GitHub Pages）：
>   [农业](https://ytzmzmq.github.io/financial_analysis/dashboard_agri.html) ｜
>   [医药](https://ytzmzmq.github.io/financial_analysis/dashboard.html) ｜
>   [落地页](https://ytzmzmq.github.io/financial_analysis/)
> - 📖 农业项目报告（原理/内容/使用手册）：[agriculture/REPORT.md](agriculture/REPORT.md)
> - 农业为 RED/YELLOW 时在滚动日报 issue（标签 `agri-daily`）更新全文，RED 另开警报 issue
> - ⚠️ **模型口径以审计为准**：2026-10-24 审查发现历史 HP 前视/重叠样本问题，V1.2 回测与“统计显著”说法已作废。当前农业 V1.3 是未验证的降级监控器；医药 V5.2 是未经统计验证的假说探测器，实盘 ARMED 为 0。详见 [模型审计](MODEL_AUDIT_2026-10-24.md)、[裁决备忘录](DECISION_MEMO_2027-04.md)与[数据完整性整改记录](CHANGES_2026-12-15.md)。

## 快速开始

```bash
pip install -r requirements.txt

python app/tracker.py          # CLI 查看当前信号
python app/server.py           # 启动实时看板 http://127.0.0.1:8888
python app/monthly_audit.py    # 生成月度因子审计报告
```

看板打开后顶部有两个 Tab：「实时监控」显示当前 Score、因子状态、Tier 分级、距离触发水位线、近两年周线图；「历史信号」显示 SQLite 中积累的所有历史记录和 Score 趋势图。页面会自动拉取 AKShare 数据，每次刷新都是最新的。试算框可以输入假设点位看"跌到多少会触发"。

如果数据源出问题（AKShare 拉不到、数据过旧、数据量不足），页面顶部会出现红色或黄色横幅，同时错误记录在 SQLite 的 system_log 表里。

## 架构说明

```
app/
  tracker.py          信号计算引擎，CLI/Web 共用
  server.py           HTTP 看板服务器 (stdlib http.server, 无框架依赖)
  db.py               SQLite 存储：signals 表(信号历史) + system_log 表(错误日志)
  dashboard.py        生成自包含 HTML 看板(离线可用)
  notify.py           Windows 桌面通知(plyer) + 远程推送(Server酱/PushDeer/Webhook)
  monthly_audit.py    月度因子审计：稳健性检验 + 新因子发现
  ci_parse.py         GitHub Actions 输出解析

run_tracker.bat       Windows 任务计划用，每天 14:45 执行 notify.py（信号计算 + 桌面通知）
run_audit.bat         Windows 任务计划用，每月 1 号 09:00 执行审计

src/
  models/rule_registry.py     统一规则引擎：RULE_DEFS + MODEL_CONFIGS + evaluate_signal
  models/indicators.py        共享技术指标（rsi_wilder, macd_histogram 单一来源）
  models/turning_points.py    distance_to_trigger + alert_level + Triple Barrier
  models/factor_optimizer.py  三漏斗筛选 + Evidence-based 健康监测 + 版本决策
  data_fetcher/akshare_source.py  AKShare 数据源(index_min_sw 实时 + ETF代理兜底)
  data_fetcher/fred_source.py     FRED 美国宏观数据

data/processed/
  signals.db          SQLite 数据库(自动创建，旧 CSV 数据自动迁移)
  audit_report.md     最近一次月度审计报告
  tracker_log.txt     定时任务执行日志
  audit_log.txt       审计执行日志
```

数据存储全部本地化：信号历史写入 SQLite（`data/processed/signals.db`），错误日志也写同一张库的 system_log 表。旧的 `signal_history.csv` 在首次运行时自动导入 SQLite，之后不再使用。实时价格优先通过 `index_min_sw` 获取申万指数直接行情，不可用时回退到 512170 ETF 涨跌幅代理。

## 定时任务

两个 Windows 任务计划程序条目，全免费，不需要服务器：

```bash
# 每天 14:45 自动跑 tracker，信号写入 SQLite + 桌面通知
schtasks /create /tn "医药板块Tracker" /tr "<项目路径>\run_tracker.bat" /sc daily /st 14:45 /rl highest

# 每月 1 号 09:00 跑因子审计，报告输出到 data/processed/audit_report.md
schtasks /create /tn "月度因子审计" /tr "<项目路径>\run_audit.bat" /sc monthly /d 1 /st 09:00 /rl highest
```

14:45 选在收盘前 15 分钟，能抓到当天尾盘数据。审计选月初是为了在月初评估上月因子表现，有足够时间决定是否调整模型。bat 文件会自动定位项目目录，如 python 不在 PATH 中需手动指定路径。

## 月度审计说明

`monthly_audit.py` 分两部分加一个监测层：

Part A 检验当前四因子(L1/M1/S3/V1)的稳健性。滚动窗口稳定性对比近 3 年和全历史的条件收益，偏差超过 50% 标记为"漂移"。触发频率漂移检查近半年 vs 全历史的触发率。信号复盘分两部分：A3a 从 SQLite 取真实 live 信号复盘，A3b 用当前模型对全历史做 retrospective replay。A5 按 signal_tier 分组统计组合表现（胜率、平均/中位收益）。A6 枚举活跃因子的所有组合（2/3/4因子），统计各组合条件收益。

健康监测层收集多维 Evidence（滚动窗口/触发集中度/A1漂移/频率漂移/uplift衰减），综合评估因子健康状态，输出 Grade（Stable/Regime-dependent/Declining/Unstable）+ Confidence（High/Medium/Low）+ Action（保持/观察/复查/淘汰候选）。最后输出 Version Recommendation（Keep Current / Recommend V5.3 Review），形成从因子监测到版本治理的闭环。当前 S3 最稳定（Stable/High），M1 为 Regime-dependent（暴跌期集中触发是设计意图），V1 为 Declining（衰减比0.13，High Confidence，需下次审计确认），L1 为 Stable 低频。版本升级准入：连续2次审计同一因子 Declining 或任一次 Unstable 方启动 V5.3。

Part B 运行完整的五阶段因子优化流水线（三漏斗筛选），与当前 MODEL_CONFIGS 配置对比。如果有新因子通过筛选或旧因子不再通过，会在报告末尾建议更新 `rule_registry.py` 中的模型配置。Part B 同时筛选 3 个外部因子候选（S4 北向背离、E1 大盘熊市、E2 M2 加速），但这些均未通过历史检验——与现有因子高度共触发或样本不足。跨市场因子（XBI/IBB）和产业链因子（化工/食品/房地产）也已测试排除。报告只生成不自动执行——是否采纳由你决定。

> **审计更正（2026-10-24）**：上段关于“当前因子健康/版本建议”的描述是旧版流程记录，不能替代事后审查。原始周度重叠样本的 iid bootstrap 低估了长期方差，移动块自助后多数结论不再成立；当前实盘证据有限。请以审计报告与冻结期备忘录为准。2026-12-15 又补了实盘数据新鲜度、不可静默覆盖、按市场预检、看板真实日期和月度 Scorecard 落盘修复，详见[本次整改记录](CHANGES_2026-12-15.md)。
