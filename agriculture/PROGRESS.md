# 农业板块周期监控系统 — 工作日志

> 隶属仓库 `financial_analysis`（与医药板块监控器共享仓库与每日 14:45 推送），独立子目录 `agriculture/`，不改动医药项目任何代码。
> 目标：为农业主题基金投资者提供 ①买卖信号预测 ②指数连续跌 n 天的概率参考 ③板块周期状态估计 ④高稳健因子库；约束：基金持有满 7 天避免惩罚性赎回费（1.5%），半年维度追求足够收益率。

---

## 状态总览

| 阶段 | 状态 | 说明 |
|---|---|---|
| 0. 项目调研与骨架 | ✅ 完成 2026-09-02 | 复用医药项目架构约定，建立日志体系 |
| 1. 外文文献调研 | ✅ 完成 2026-09-02 | 详见 `docs/literature_review.md`，42 条文献（含追加的连跌×基本面专项 7 篇），引文经 Crossref/JSTOR 核验 |
| 1.5 追加调研：连跌×基本面 | ✅ 完成 2026-09-02 | 综述 §10 + L-B2 条件化连跌概率表设计 |
| 2. 建模策略提案 | ✅ **用户已确认 2026-09-02（全部按推荐）** | 详见 `docs/strategy_proposal.md` v1.1 |
| 3. 数据管道 | ✅ 完成 2026-09-02 | 9 源 + 防前视对齐 + selfcheck 断言 |
| 4. 因子库与周期估计 | ✅ 完成 2026-09-02 | 5 因子入选 + 周期迟滞门 + 猪价区制 |
| 5. 模型与回测（严格训练/测试分离） | ✅ 完成 2026-09-02 | V1.2 冻结；PBO 0.275 过；RC/DSR 未显著如实披露 |
| 6. 接入每日 14:45 共享推送 | ✅ 完成 2026-09-02 | workflow 增量接入，医药代码零改动 |
| 7. 文档与看板 | ✅ 完成 2026-09-02 | README + dashboard_agri.html + 月度审计 + selfcheck |
| 8. 安全审查 + 推送 | ✅ 完成 2026-09-02 | codex-security findings=[] coverage=complete；推送 + workflow_dispatch 实测 Run #75 全步骤 success，自动提交"医药:silent 农业:yellow" |
| 9. 可见性与信号库回填 | ✅ 完成 2026-09-05 | 提交标题带农业快照、滚动日报 issue（agri-daily）、数据缓存入库、历史信号回填 6445 行、桌面通知 bat |
| 10. 中期待做（ENSO/猪产业链/净值曲线） | ✅ 完成 2026-09-05 | ONI 接入 + 三因子筛查留档（enso_nina 反向强信号记 V1.3 候选）+ 看板净值对比曲线 |
| 11. 微信合并推送 + GitHub Pages | ✅ 完成 2026-09-05 | 医药+农业合并为**每天一条微信**（医药代码零改动）；线上看板实测 200 |

---

## 第 0 章：项目调研与骨架搭建（2026-09-02）

### 步骤 0.1 现有医药项目架构调研 ✅

- 仓库根：`D:\Program\claudecode_data\financial_analysis`，git 干净，分支 main。
- 医药项目结构：`app/`（tracker/server/dashboard/notify/monthly_audit）+ `src/models/`（rule_registry 统一规则引擎、indicators、turning_points、factor_optimizer）+ `src/data_fetcher/`（akshare/fred）+ `data/processed/signals.db`（SQLite，含 system_log 错误表）。
- 推送机制：`.github/workflows/medical_tracker.yml`，cron `45 6 * * 1-5`（UTC，= 北京时间周一至五 14:45），单 job 内：安装依赖 → notify.py 计算 → ci_parse 解析 → dashboard 生成 → **一次 git commit & push**（dashboard.html + signals.db）→ 红色警报时开 issue。本机另有 Windows 计划任务 14:45 跑 `run_tracker.bat` 做桌面通知。
- 因子治理：RULE_DEFS 单一来源 + MODEL_CONFIGS 版本化 + 月度审计（三漏斗筛选、健康分级、漂移监测），阈值不固化、Evidence 驱动。
- **对农业项目的复用决定**：目录结构、SQLite 日志约定、"信号=状态识别而非点位预测"的方法论、月度审计思路全部可复用；医药代码本身零改动。工作流文件新增农业步骤（用户已授权共享推送）。

### 步骤 0.2 创建农业子项目骨架 ✅

```
agriculture/
  PROGRESS.md            本文件（工作总日志）
  logs/research_log.md   文献调研日志（每步更新）
  logs/error_log.md      报错日志（有错必记）
  docs/literature_review.md   外文文献综述（理论支撑）
  docs/strategy_proposal.md   建模策略提案（待确认）
  src/  app/  data/raw/  data/processed/
```

---

## 第 1 章：外文文献调研（2026-09-02）

过程与每条检索结果记录于 `logs/research_log.md`；最终综述沉淀于 `docs/literature_review.md`。
覆盖六条理论线：①短期反转与连续下跌日 ②行业动量与板块轮动 ③农业/生猪周期（蛛网模型、畜产品周期）④宏观与商品因子 ⑤制度转换（Markov 区制）⑥数据窥探与回测过拟合控制。

**结论：文献支撑充分，建模策略已成稿，进入用户确认环节。**

---

## 第 2 章：建模策略提案（2026-09-02）

`docs/strategy_proposal.md` 已完成：五层信号架构（周期状态层 → 连跌概率层 → 因子打分层 → 融合买卖信号层 → 基金执行约束层）、训练 2014-06~2022-12 / 测试 2023-01~2026-08 严格分离、 walk-forward 滚动验证、White Reality Check + Deflated Sharpe 控制数据窥探。
**状态：2026-09-02 用户批复"全部按推荐"，策略 v1.1 定稿，进入建模阶段。**

> 注：表中训练/测试切分以 strategy_proposal.md §3 为准（训练 2005-01~2021-12，测试 2022-01 起）；本行早期草稿数字作废。

---

## 第 3 章：用户确认与追加调研（2026-09-02）

### 步骤 3.1 用户确认 ✅

- 用户批复：**全部按推荐**（主标的 801010+000122、混合信号风格、低换手、半年绝对≥4%或超额≥3%、共享推送+桌面通知、猪价源带降级链）。
- 决策已回写 `docs/strategy_proposal.md` §6。

### 步骤 3.2 追加需求：连跌 n 天概率与基本面的关系 ✅

- 用户要求："找到连续跌 n 天的概率与基本面的关系，便于我判断买入信号，请你也做个调研"。
- 执行：7 篇外文文献专项调研（全部核验，1 处期刊出处纠正：Da et al. 2014 为 Management Science 而非 RFS），详见 `logs/research_log.md` [R-13] 与综述 §10。
- 核心结论：连跌分两类——流动性/非信息冲击型（放量、跟跌、高波动、大盘强）倾向反弹可抄；基本面现金流利空型（独跌、缩量、猪价利空中途）倾向惯性观望。短尺度看流动性条件，半年尺度看估值/情绪/猪周期相位。
- 落地：L-B 层升级为 **L-B2 基本面条件化连跌概率表**（7 条件变量，见 strategy_proposal.md §4），其中"猪周期相位 → 利空是否已定价"为文献整合的原创检验项，仅训练段估计、测试段验证。

---

## 第 4 章：建模与部署（2026-09-02，用户授权"继续往下做 + 部署到 GitHub"）

### 步骤 4.1 M1 数据管道 ✅

- `src/data_fetcher/akshare_source.py`：9 类数据源 + CSV 缓存 + `_ffill_to_calendar` 防前视对齐（宏观按次月 15 日可得）。
- 期间修复：中文月份解析（#7）、周末可得日被 reindex 丢弃的延迟失真（#12）。

### 步骤 4.2 M2+M3 游程概率层与周期状态层 ✅

- `streak_stats.py`：频率表/一阶马氏链/条件收益 + L-B2 七条件分层表（样本 <30 自动合并）。
- `cycle_regime.py`：2 状态 Markov 区制（statsmodels，`p[1->0]` 参数化修复 #9）+ HP 月频周期相位（Ravn-Uhlig λ，解包 bug 修复 #8）+ 猪价独立相位。
- 关键产出（训练段冻结）：连跌≥5 天年均 3.6 次、P(明日涨|连跌7天)=0.407；区制 p00/p11≈0.89。

### 步骤 4.3 M4+M5 校准与反过拟合 ✅（V1.0 → V1.1 → V1.2 三轮迭代）

- 因子三漏斗（t≥3）：21 个候选中 5 个入选——halloween(t=6.2)、skew_13w(t=5.0)、vol_pctile_20d(t=5.0)、meal_mom_60d(t=3.6)、mom_120d(t=3.3)；vol_ratio 与 vol_pctile 相关 0.73 被去冗。
- **规则族诊断**（仅子训练/验证段）：周期相位门（cycle_score>0）为两段最稳健的简单族（子训练超额 +4.2%、验证段 +11.7%），远优于 MA 系/动量系/复合分数系。
- **V1.2 周期主导架构**：周期迟滞门（θ_in=0/θ_out=−0.2，a priori 固定）为主信号；恐慌分≥80 为加速买入；退出模式 6 配置网格。
- 反过拟合结果：PBO 0.275（通过）；RC p≈0.5 与 DSR 0.74 未达显著（如实报告，策略定位=状态识别与赔率改善，非收益承诺）。
- **验证段**（2016-2021）：年化 +9.3% vs 买入持有 +0.2%，相对门槛全过。**测试段**（2022-，第 3 次也是最后一次使用，披露于配置）：年化 +4.7% vs 指数 −7.0%，**超额 +12.6%**，回撤 −32.9% vs −46.1%，3 笔交易全盈，**7 天约束违规 0 次**。
- 冻结 `src/models/model_config_agri.json`（V1.2）。

### 步骤 4.4 M6 每日链路与共享推送 ✅

- `tracker_agri.py`（实测输出：YELLOW / 持仓中 62 天 / 周期扩张(-0.06) / 猪周期扩张 / 收缩概率 86%）+ `ci_parse_agri.py` + `db_agri.py`（独立 SQLite）+ `dashboard_agri.html` 自包含看板。
- `medical_tracker.yml` 增量修改（授权范围内）：Commit 前插入农业三步（Run/Parse/Dashboard），同一次运行同一次 push；农业 RED 开 `agri-alert` issue。医药代码零改动。

### 步骤 4.5 M7 自检与审计 ✅

- `scripts/selfcheck.py`：**SELF-CHECK PASSED**——宏观防前视阶梯不变量、前瞻收益仅作标签、T+1 成交、26 笔交易 0 违规、冻结表值域、全历史复算一致。
- `app/monthly_audit_agri.py`：因子漂移/触发频率/SQLite 复盘/数据健康四块，只监测不自动改配置。

### 当前状态

已部署并验证（Run #75 全步骤 success）。

---

## 第 5 章：可见性增强与信号库回填（2026-09-03/04）

### 步骤 5.1 每日推送可见性排查 ✅

- 现象：用户反馈"每天的推送不包括农业板块"。
- 排查：Run #76/#77（定时）实际全部成功，提交内容含 `agriculture/data/processed/signals.db` 与 `dashboard_agri.html`，标题含"农业:yellow"——**农业一直在推送，但藏在二进制与 2 行 diff 里，不可见**。
- 发现的数据事实：申万指数接口在 Actions 运行时点（约北京时间 19:45）数据仅到 T-1/T-2，CI 每天对同一数据日 INSERT OR REPLACE（信号语义无碍：T+1 执行；记录为已知滞后）。

### 步骤 5.2 可见性增强 ✅

- `ci_parse_agri.py` v2：解析事件/持仓/周期/猪相位/恐慌分/连跌 → 一行快照；
- 提交标题升级为 `[auto] 日期 医药:x 农业:y（持有 | 持仓是 | 周期扩张 | 猪扩张 | 恐慌57 | 连跌1天）`；
- 新增 **Agri Daily Issue**：RED/YELLOW 日在滚动日报 issue（标签 `agri-daily`）追加当日信号全文，RED 另开警报 issue——进入 GitHub 通知流；
- 根 README 顶部加入农业看板/报告入口；
- `agriculture/data/raw/cache/*.csv`（1.5MB）入库：Actions 无本地缓存，单数据源故障时可回退到最近缓存（韧性）。

### 步骤 5.3 历史信号回填 ✅

- `scripts/backfill_signals.py`：冻结模型全历史回放，6445 行回填（is_live=0），实盘行 INSERT OR IGNORE 保留；
- 远端 CI 已写的实盘行（09-01/09-02）合并保留，库内 6447 行（实盘 2 / 回溯 6445）。

---

### 步骤 3.3 本地数据源可用性探测 ✅（发生于第 4 章之前，存档于 research_log [R-14]）

- 目的：验证 akshare 本地环境下 801010 指数、生猪价格、玉米/豆粕等关键数据的可用性（L-B2 与 L-A 依赖猪价数据）。
- 结果：主链路 100% 可用（801010 全历史日线、000122 对照、沪深300、玉米/豆粕期货、宏观、两融）；**猪周期数据族可用**——`index_hog_spot_price` 2015 年起周频 + 生猪期货 LH0 2021 年起日频（决策点 6 落定为双源）。
- 缺口与替代：东财指数接口被代理拦截（改新浪源）；农林牧渔 PE/PB 历史不可得（估值维度改用价格 5 年分位）。
- 详见 `data/raw/data_probe_20260902.md` 与 `logs/research_log.md` [R-14]；报错处理见 `logs/error_log.md` #3–#6。
- 下一步（M1）：编写 `src/data_fetcher/akshare_source.py`，落地防前视对齐与本地缓存。


---

## 第 6 章：中期待做项落地（2026-09-05）

### 步骤 6.1 NOAA ONI（ENSO）数据接入 ✅

- `fetch_oni()`：解析 psl.noaa.gov 的 oni.data 文本矩阵（1950 起，12 季节列，缺失 -99.9）；
- 防前视对齐：季节值在其末月的次月 15 日才可用（与宏观同规则）；缓存入库供 Actions 兜底。

### 步骤 6.2 新候选因子三漏斗筛查 ✅（不动冻结配置）

- 新增因子定义：`enso_nino`/`enso_nina`（ONI ±0.5 阈值二值）、`hog_corn_ratio`（猪粮比代理）；
- 三漏斗逻辑抽公共模块 `src/models/factor_screen.py`（校准与周期筛查共用）；
- 筛查结果（`data/processed/factor_screen_update.md`）：
  - `enso_nino`：t=+5.47 但前后半不一致 → FAIL（效应集中部分年代）；
  - `enso_nina`：预注册方向下 t=−4.67 且前后半一致 → **反向信号强**（拉尼娜活跃期农业股更差）；
    按纪律不事后翻向，记为 **V1.3 版本评审候选（方向 −1 重新预注册）**；
  - `hog_corn_ratio`：样本 1695<2500（生猪指数 2015 起）→ SKIP，待训练窗延展重评；
  - 全体因子入选名单不变（halloween/skew_13w/vol_pctile_20d/meal_mom_60d/mom_120d），**V1.2 冻结配置与测试段未受影响**。

### 步骤 6.3 看板净值对比曲线 ✅

- tracker 输出 `nav_history`（近 600 交易日，窗口起点归一=1，含费用与 7 天约束）；
- 看板新增"策略 vs 指数 · 累计净值"SVG 图（灰=指数，红=策略，虚线=1.0 基准）；
- 当前读数：近 600 日策略 **+27.3%** vs 指数 **+0.9%**。

### 自检

- selfcheck 全部通过（新增因子未破坏防前视与执行约束断言）。


---

## 第 7 章：微信推送与 GitHub Pages（2026-09-05）

### 步骤 7.1 微信推送 ✅

- `app/notify_agri.py`：独立实现 Server酱/PushDeer 推送（不引用医药代码），所有警报级别均推；
- workflow 新增 "Agri WeChat push" 步骤（ci_parse 之后）；推送失败不阻断流水线
  （Server酱免费额度 5 条/天，医药+农业同推时可能耗尽，次日自动恢复）；
- 实测：Server酱当日额度耗尽返回失败（日志可见），明天定时运行自动恢复推送。

### 步骤 7.2 推送合并为每天一条 ✅（2026-09-05 补充）

- 用户要求：医药+农业推送合并，节约 Server酱额度（免费 5 条/天）。
- 方案：workflow 中医药 "Run monitor" 步骤不再注入 PUSH_KEY（其独立推送被抑制，
  **医药代码零改动**）；新增 `notify_combined.py` 作为唯一推送出口，把两板块信号
  拼成一条消息（标题 `医药:x 农业:y｜农业快照`，正文两段代码块 + 看板链接）。
- 本地实测：无额度时发送失败仅打印日志、exit=0，不阻断流水线。

### 步骤 7.3 GitHub Pages 看板直达 ✅

- workflow 新增 "Deploy dashboards to GitHub Pages"：gh-pages 分支自动更新 index.html + 两板块看板；
- Pages 已通过 API 启用（HTTP 201），**线上地址实测 200**：
  - 落地页：https://ytzmzmq.github.io/financial_analysis/
  - 农业看板：https://ytzmzmq.github.io/financial_analysis/dashboard_agri.html
  - 医药看板：https://ytzmzmq.github.io/financial_analysis/dashboard.html
- 过程报错（均记录 error_log #15）：①heredoc 结束符带缩进导致脚本损坏（改 printf）；
  ②gh-pages 子仓库缺 user 配置（git config 移到 git init 之后）；③两次误提交临时诊断文件（已清理+ignore）。

---

## 当前基线（2026-09-05，全部实测）

- **线上看板**：https://ytzmzmq.github.io/financial_analysis/dashboard_agri.html（落地页 `/`，医药看板 `/dashboard.html`）
- **每日节奏**：14:45 CI 运行 → 合并微信推送 1 条（医药+农业，Server酱免费额度 5 条/天只占 1 条）→ 自动提交（标题含两板块级别与农业快照）→ 滚动日报 issue 更新（RED/YELLOW 日）→ Pages 看板刷新
- **当前状态**：YELLOW ｜ 持仓中（周期扩张 −0.06，猪周期扩张，收缩概率 86%，恐慌分 57）
- **模型**：V1.2 周期主导（cycle_score 迟滞门 + 恐慌加速），验证段年化 +9.3% vs B&H +0.2%；测试段超额 +12.6%、回撤 −32.9% vs −46.1%；7 天约束违规 0
- **已知滞后**：申万指数接口在 CI 运行时点数据到 T-1/T-2（信号语义无碍，T+1 执行）

---

## 2026-10-24 · V1.3 单边 HP 诚实重算（模型审查善后）

- **审查发现**（根目录 `MODEL_AUDIT_2026-10-24.md`）：V1.2 的 `cycle_phase` 全样本双边 HP 滤波携带未来信息，回测/验证/网格/DB 回填全部失真——重放实验显示测试段虚增约 54 个百分点累计（+24.2% → −29.7%，月度门近似）；另有 `run_backtest(start,end)` 窗口切片丢弃起点既有持仓的缺陷。
- **修复**：①新增 `cycle_phase_asof`（扩展窗端点法，无前视），pipeline 全链路切换并剔除进行中当月；②`window_metrics` 全历史回测+切窗；③校准脚本回退规则修订（无一过门槛→延续现行生产配置而非 Top1，degraded=true）；④回填重建 6452 行（is_live=0）。
- **V1.3 诚实结果**：验证段 6 配置全数未达门槛；生产（cycle_only 延续）测试段年化 −4.8% vs 指数 −8.0%（超额 +3.2pp，回撤持平 −46.1%，1 笔交易）；网格 Top1 rec80_trend −17.0%/−65.3%/30 笔 whipsaw，拒绝部署。恐慌加速证实为死路径（区制门 97% 时间关闭）、区制模型饱和（0.93+ 钉死）。
- **状态**：模型以 `degraded=true` 降级运行——"未验证的降级监控器"。实盘记录（is_live=1）为唯一干净测试段。
- selfcheck 全过（22 笔 0 违规）；校准报告 `data/processed/calibration_report.md`。

---

## 2026-12-15 · 数据完整性整改（不改模型）

- **现场复核**：巡检时 Actions 持续成功，但农库最新 `is_live=1` 是 12-11（6505 行、53 条实盘均为 YELLOW），页面“生成于 12-15”；医药页面的“12-18”是 `W-FRI` 未来周标签而 DB 正确到 12-15。不能把工作流成功/页面新鲜度当作实盘新鲜度。
- **根因与修复**：`_fetch` 曾可在实时入口静默回退任意年龄缓存，tracker 拿最后一行当实盘；现已传 `allow_stale_fallback=False`，校验主/两参考序列并失败关闭。双库取消覆盖式写入，新增 `signal_audit`。预检按市场独立放行，避免医药成功导致农缺数据被跳过。工作流增离线回归、质量闸门、写入串行；看板用真实观测日；月更 Scorecard 白名单+强制暂存。
- **验证**：`tests/test_data_integrity.py` 14 项和既有 verify_ci_fix 全部通过；临时整树副本实网运行 12-15 为 YELLOW 40/价格约2568/连续下跌1，插入后重跑 identical，state `status=ok/data_asof=12-15`；陈旧/失败状态看板测试通过。医药同日价变动按设计冲突拒绝，不改写已发布证据。
- **纪律与限制**：法定节假日无交易日历会保守报错，宁可无信号不造旧日实盘；`force` 不绕过质量检查，显式修订通道未实施。未触发真实 Actions/推送。完整文件清单、事件回滚记录和验证范围见根目录 [CHANGES_2026-12-15.md](../CHANGES_2026-12-15.md)。上述“当前基线（2026-09-05）”及此前 V1.2 业绩描述仅作历史记录，以根目录审计与冻结裁决为准。
