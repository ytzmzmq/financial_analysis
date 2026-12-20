# CLAUDE.md — 医药板块风险收益比监控器

## 项目概述
医药（V5.2 四因子两层判定）+ 农业（`agriculture/`，V1.3 单边 HP `degraded=true`）双板块监控系统。
2026-10-24 模型审查（`MODEL_AUDIT_2026-10-24.md`）确认两者目前均无统计有效性证据；2026-10-24 → 2027-04-30 为参数冻结观测期（见 `DECISION_MEMO_2027-04.md`），仅允许工程/数据/展示修复，不改模型参数。
运行环境: Python 3.12 (CI) / 3.12+ (Windows 11)

## 核心架构
```
app/tracker.py          → CLI 信号输出 + 距离触发 + 警报 (三层 try/except 防护)
app/server.py           → 实时看板服务器 (http://127.0.0.1:8888, Tab 切换: 实时/历史)
app/db.py               → SQLite 存储: signals 表 + system_log 表 (自动建表+CSV迁移)
app/dashboard.py        → 生成自包含 HTML 看板
app/notify.py           → 微信推送 (Server酱/PushDeer/Webhook)
app/monthly_audit.py    → 月度因子审计 (A1-A6 稳健性检验 + 稳定性监测层 + Part B 新因子发现, 输出 audit_report.md)
src/models/rule_registry.py  → 统一规则引擎 (RULE_DEFS + MODEL_CONFIGS + evaluate_signal)
src/models/indicators.py     → 共享技术指标 (rsi_wilder + macd_histogram 单一来源)
src/models/turning_points.py → distance_to_trigger + alert_level + Triple Barrier
src/models/factor_optimizer.py → 三漏斗因子筛选 + Evidence-based 健康监测层 (Grade/Confidence/Action/VersionRecommendation)
src/data_fetcher/akshare_source.py → AKShare + Sina ETF 实时
src/data_fetcher/fred_source.py    → FRED 美国宏观
run_tracker.bat         → Windows 任务计划: 每天 14:45 执行 tracker.py
run_audit.bat           → Windows 任务计划: 每月 1 号 09:00 执行审计
run_v5_optimizer.py     → 一键重跑五阶段优化
```

## 数据存储
- 医药信号历史: `data/processed/signals.db`（SQLite，`signals` + `signal_audit` + `system_log`；2026-12-15 起取消 `INSERT OR REPLACE`，首次写入不可覆盖，同值幂等，差异抛 `SignalConflictError` 并写 `signal_audit`）
- 农业信号历史: `agriculture/data/processed/signals.db`（同上不可覆盖 + `signal_audit` 语义）
- 月度裁决证据: `data/processed/live_scorecard.md` / `.csv`（`.gitignore` 白名单跟踪）
- 审计报告: `data/processed/audit_report.md`、`agriculture/data/processed/audit_report_agri.md`
- 执行日志: `data/processed/tracker_log.txt` + `audit_log.txt`

## API 路由 (server.py)
- `GET /` → SPA 看板 (JS 动态渲染, Tab 切换实时/历史)
- `GET /api/signal?price=` → 实时信号 JSON (含 chart 数据 + armed_history)
- `GET /api/history` → SQLite 历史信号记录
- `GET /api/errors` → 最近 24h 系统错误/警告日志

## 关键约定
- 回复全部用中文
- 所有 md 文件 (REPORT/PROGRESS/CODE_REVIEW) 每次代码改动后必须同步更新
- 数据源: AKShare + Sina ETF + FRED, 全部免费
- 实时价格: Sina 抓 512170 ETF 涨跌幅映射 801150
- 浏览器看板图表库首次下载缓存到 data/lightweight-charts.min.js
- GitHub Actions 每交易日 14:45 自动运行 (与本地 schtasks 并行)
- 试算模式 (custom_price) 不写入 SQLite, 防止假信号污染历史
- 错误处理: 数据拉取/解析/计算三层 try/except, 失败写 system_log + 页面横幅

## 常用命令
```bash
python app/tracker.py                     # CLI 信号
python app/server.py                      # 实时服务器 (自动开浏览器)
python app/server.py --port 9000          # 指定端口
python app/server.py --no-browser         # 不自动开浏览器
python app/monthly_audit.py              # 月度因子审计
python app/dashboard.py                  # 生成静态看板
python app/notify.py --test              # 测试推送
python run_v5_optimizer.py               # 重跑因子优化
```

## 数据流
AKShare(指数/融资/北向/沪深300/M2) + Sina(ETF实时) → resample(W-FRI) → FactorPool(14核心因子 + 3外部候选) → 三漏斗筛选(稀疏度→收益→CI) + Evidence-based 健康监测层(Grade/Confidence/Action) → Version Recommendation → MODEL_CONFIGS(V5.2: 4因子 L1=3.0/M1=2.5/S3=2.0/V1=2.0) → evaluate_signal() → Score + n_factors_tier Armed → signal_tier(hold/weak/standard/strong) → SQLite

factor_optimizer.py 架构: screen_factors() 三漏斗筛选 → factor_health_analysis() 收集多维Evidence(滚动窗口/触发CV/A1漂移/频率漂移/uplift衰减)综合输出 Grade+Confidence+Action → version_recommendation() 聚合因子健康给出版本决策(Keep Current/Recommend V5.3 Review)。HEALTH_ACTIONS 映射表定义 Grade→行动建议。

外部数据(north_w/hs300_w/m2_w)已接入数据管线，3个候选因子(S4_north_diverge/E1_market_bear/E2_m2_accel)在RULE_DEFS中有定义但未加入MODEL_CONFIGS——经五阶段筛选均未通过（与现有因子高度共触发或样本不足），代码骨架保留供后续审计重新评估。跨市场因子(XBI/IBB)和产业链因子(化工/食品/房地产)经测试均无独立预测力。

## 治理与审计口径（2026-10-24 / 2026-12-15 更新）
- 医药 V5.2 移动块自助复核下 0 个因子 Uplift CI 下限 >1%，定位为“未经统计验证的假说型探测器”；农业 V1.3 单边 HP 验证段全未过门槛，`degraded=true` 降级运行。
- 2027-04-30 前冻结模型参数；个人操作以 `config/personal_rules.json`（`app/rules_engine.py`）为准。
- 离线回归测试：`python -m unittest discover -s tests -p "test_*.py" -v` 与 `python scripts/verify_ci_fix.py`。
