# Quant-Hub 星云量化工作台

A股 / ETF 多引擎本地量化研究、Kronos GPU 时序预测、TradingAgents AI 研判、Meta-Alpha 在线自进化与模拟盘风控闭环工作台。

## 1. 推荐目录结构

为了多台电脑免改路径开箱即用，建议保持以下并列目录结构（盘符任意）：

```text
<你的工作目录>/
├── quant-hub/        # 本仓库
├── Kronos/           # Kronos 预测模型代码库（可通过 KRONOS_DIR 环境变量覆盖）
└── TradingAgents/    # TradingAgents CLI（可通过 TRADING_AGENTS_CLI 环境变量覆盖）
```

## 2. 新电脑快速部署（含 GTX 1660 Ti / RTX 4060 GPU 支持）

后端启动时会导入 Kronos。第一次部署时，在 `quant-hub` 的上级目录执行以下命令，已有的仓库可以跳过。TradingAgents 仅在使用 AI 研判时需要，构建它需要 Node.js 22 或更高版本。

```powershell
git clone https://github.com/shiyu-coder/Kronos.git
git clone https://github.com/TauricResearch/TradingAgents.git
npm.cmd --prefix .\TradingAgents ci --ignore-scripts
npm.cmd --prefix .\TradingAgents run build
node .\TradingAgents\dist\cli\main.js --version
```

本分支在 Windows 上验证过的组合为 Python 3.11.18、PyTorch 2.7.1+cu118、[Kronos 67b630e](https://github.com/shiyu-coder/Kronos/tree/67b630e67f6a18c9e9be918d9b4337c960db1e9a) 和 [TradingAgents 1.0.3](https://github.com/TauricResearch/TradingAgents/tree/1d94c9c3a81567987d56b14b093f98fa995b71cd)。已有可用的 `.venv` 时，直接执行第 5 步即可。

1. **用 Python 3.11 创建虚拟环境**
   ```powershell
   cd .\quant-hub
   py -3.11 -m venv .venv
   ```
2. **安装 PyTorch（GTX 1660 Ti 支持 Turing `sm_75`，可直接开 GPU 加速）**：
   - 先运行 `nvidia-smi` 查看驱动支持的最高 CUDA 版本：
   ```powershell
   # CUDA 12.6（推荐驱动 >= 560）
   .\.venv\Scripts\python.exe -m pip install torch --index-url https://download.pytorch.org/whl/cu126
   # GTX 1660 Ti、驱动 528.79 可改用以下命令，二选一
   # .\.venv\Scripts\python.exe -m pip install torch==2.7.1 --index-url https://download.pytorch.org/whl/cu118
   ```
3. **安装量化与 Web 核心依赖**：
   ```powershell
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt -c constraints-win-py311.txt
   .\.venv\Scripts\python.exe -m pip check
   ```
4. **配置 DeepSeek / LLM 密钥**（如未配置）：
   - 可在工作台右上角的齿轮菜单中填写 API Key。凭据保存在本机 `~/.tauric/tradingagents/credentials.json`，不随 Git 提交。仅使用 Kronos 时无需密钥。
5. **一键启动工作台**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\start.ps1
   ```
   打开 [本地工作台](http://127.0.0.1:8788)，在 [健康检查](http://127.0.0.1:8788/health) 中查看 `cuda_available`。首次预测时才加载模型，启动后 `kronos_loaded` 为 `false` 属正常现象。

   离线使用模型时，将 [Kronos-base](https://huggingface.co/NeoQuasar/Kronos-base) 和 [Kronos-Tokenizer-base](https://huggingface.co/NeoQuasar/Kronos-Tokenizer-base) 的 `config.json` 与 `model.safetensors` 分别放入 `models/Kronos-base/` 和 `models/Kronos-Tokenizer-base/`。实时行情仍需联网。

## 3. 两台电脑协作流程

GitHub 仅同步源码；`data/quant_hub.db`（自选股、模拟盘、复盘台账）与 `data/*.parquet` 行情缓存默认被 `.gitignore` 排除，避免二进制合并冲突。

- **本机开发使用 `codex/windows-dev` 分支**。开始工作前同步该分支，其他电脑可使用各自的开发分支。
  ```powershell
  git switch codex/windows-dev
  git pull --ff-only origin codex/windows-dev
  ```
- **修改验证完毕后提交推送**：
  ```powershell
  git add .
  git commit -m "chore: update strategy or workbench"
  git push origin codex/windows-dev
  ```
- 如需跨电脑迁移历史持仓与自选数据，直接拷贝 `data/quant_hub.db` 覆盖即可。

## 4. 模拟盘自动调仓校验

`paper-gate-v1` 只控制模拟盘的自动调仓。选股页仍可展示研究排名，手动模拟委托继续走原有账户风控。预览和执行都会重新计算，预览不产生订单，但会更新估值、因子指标并保存校验记录。

- 自动开仓、加仓和排名轮动要求同一模型、同一标的池的组合验证明确返回 `passed=true` 且评级为 A 或 B。评级标准沿用 `backend/validation_gate.py`。
- 执行前检查行情池同步、过期回退、候选价格和排名、持仓报价、情绪日期和双源核对。盘中情绪最多沿用 300 秒，收盘后要求收盘快照。对已有股票持仓沿用基本面缓存的 24 小时有效期，缺失时请先同步基本面。ETF 不要求股票基本面。
- Meta-Alpha 观察期不加权也不否决。读取异常或结果格式错误暂停买入。启用后仍执行单票否决。一个标的在本轮触发退出后不会再次买入。
- 校验拒绝时只对有效报价继续检查硬止损、移动止盈、目标止盈和独立的模拟预测止盈。无排名时跳过依赖排名的基本面退出和轮动。T+1 冻结仍有效。点击执行时即使禁止开仓，也可能产生模拟卖单。
- 模拟器展示最近 5 次校验。SQLite 表 `paper_rebalance_audit` 按账户保存校验版本、模型、候选排名、计划及成交或拒绝结果。执行记录中 `result_json` 为空表示尚未写入执行结果，需按记录号核对委托后再决定是否重试。重置账户会清除该账户的记录。

本地运行 `python -m unittest discover -s tests` 和 `node --test tests/refresh.test.cjs` 进行离线回归。报价检查基于日线日期和数据来源，无法保证行情源内部的逐笔时效。

P0 版本新增审计表，首次初始化模拟盘时自动建表。回退前先停止服务并备份 SQLite 库，在开发分支用 `git revert` 撤销本次升级提交，保留新增表即可。回退代码不会撤销已产生的模拟委托，旧版也没有本次组合验证保护。

## 5. P1 预测止盈与校准

在「模拟盘」选中账户后，点击「更新持仓 1 / 2 日预测」，确认后对持仓批量运行 Kronos。此操作会覆盖复盘库中同基准日、同一周期的待结算 Kronos 预测，所有模拟账户共享复盘库。先预览，再点击「一键自动模拟买卖」确认执行。系统不会因此开启后台自动交易。选股验证未通过时仍可触发独立的预测止盈。

### 预测止盈

- 默认按可卖股数动态减仓，另可选固定五成、全部可卖、仅提示或关闭。只有同一批次锁定的当日 1 日和 2 日原始预测参与。两个期限的中位价均相对现价计算，并不代表两天逐日下跌。手动录入、单独锁定、混合批次、回退行情和缺失数据均不触发。
- 两个期限均看跌、各自的上涨概率均不高于 35%，两个中位价相对现价的跌幅均至少 0.5%，较大跌幅至少 2%。标的现价与预测基准偏离超过 0.5% 时需重新预测。盘中预测有效 30 分钟，收盘后仅采用当日收盘后锁定的预测。模拟成交按参考报价和账户滑点计算，不代表休市后能在交易所成交。
- 满足以上条件时默认卖三成。将较大跌幅作为情景，若可卖部分的预估下跌金额达到其净浮盈的一半、整笔持仓的预估下跌金额达到账户净值的 0.5%，或两个期限跌幅均至少 2% 且上涨概率均不高于 25%，则卖五成。比例按股向下取整。买入费用已在平均成本中，另扣模拟卖出佣金、税和滑点，要求净盈利为正，且情景下跌金额超过卖出成本。
- 同一标的同一交易日最多一次预测止盈，当日不自动买回。独立止损、目标止盈和轮动仍有效，触发多个条件时取较大卖出量，不叠加。普通卖出也可能由其他规则触发。五个交易日后有对应收盘价才统计卖后走势。
- 以上是纸面交易的试验参数，未用未来数据补造预测，也未用组合选股回测代替预测止盈的历史业绩。两个期限来自同一模型，模型采样频率不等于真实概率。调仓审计保存模型批次、两个记录号、预计跌幅、情景回吐、卖出量及原因。

### 时间口径与回退

- [上交所 2024 年休市安排](https://www.sse.com.cn/disclosure/announcement/general/c/c_20231226_5733939.shtml)、[2025 年休市安排](https://www.sse.com.cn/disclosure/announcement/general/c/c_20241223_10767108.shtml) 和 [2026 年休市安排](https://www.sse.com.cn/disclosure/announcement/general/c/c_20251222_10802507.shtml) 已录入。范围外仅按工作日估算，跨出已核对年度时禁用预测止盈。旧预测的目标日期不改写。
- 基本面同步保留本地观察快照。回测使用信号日收盘前已知的风险和行业数据，最新交易日采用运行时已有的快照。历史缺失时不启用对应标签，并披露风险数据覆盖。历史数据不能还原首次采集前的公告。模拟盘仍对持仓基本面执行 P0 时效校验。
- Kronos 校准 v2 分周期按预测日期划分训练、调参和测试集。至少 20 个不同基准日，隔离跨期未结算标签后，三段至少分别保留 10、3、4 个日期。测试段一分为二，要求各段 MAE 严格改善、概率 Brier 分数不变差，整体方向命中率不下降。未通过的周期沿用原始输出。旧记录没有锁定时的情绪时按缺失处理，不使用后来的情绪回填。
- 「自进化」的「回退原始预测」可暂停应用校准，重新开启时仍只应用已通过的周期。该操作不会撤销模拟成交。预测止盈独立使用原始预测，可在模拟盘选择关闭。首次启动时为 predictions 表增加 batch_key 和 sentiment_at_lock 两列，保留旧记录。基本面历史存于 data/fundamentals.history.parquet，未纳入 Git。

## 6. P2 收盘研究与进化

「选股因子 → 每日一键复盘与进化」与「系统设置 → 收盘研究与进化」使用同一流程。定时任务第 7 项默认关闭，启用后包含前 3 项，建议保留北京时间 15:15。系统须持续运行。第 7 项本身不下单，也不发通知。其他估值、监控与备份任务仍由各自开关控制。一次执行中，已成功提交的阶段会保留，失败时请查看提示并在当日修复后重跑。

1. 交易日 15:10 后结算到期预测，复盘和五维权重分别记录结果。五维结算、权重和变更记录在一个事务中提交。存在到期未确认项时暂停后续步骤。
2. 核验情绪与行情，为自选股生成下一交易日的五维预测。同标的、日期和周期已有收盘快照时保留原记录。旧版快照不补写版本，也不计入新门控。门控要求至少 20 个不同结算日、累计命中率至少 55%，且有当前权重版本对下一交易日的有效预测。强制结算和手工价格不计入该门控。命中率包含中性方向的区间判定，不能代表交易收益。
3. 同步完整行情池，更新校准和模拟盘归因。非种子活跃因子在最近 40 个有效截面平均 RankIC 低于 -0.025 时退回候选池，种子仅观察。行业标签覆盖与实际中性化覆盖分别显示。每个行业至少需要 3 个有效标的，小行业和未映射标的不合并去均值。
4. 定时研究使用 A 股核心池、5 日周期和本地模板。手动可选择其他池、周期或显式勾选 DeepSeek（消耗额度）。每天每池每周期最多保存一轮每日研究。12 个本地模板全库按代码去重，用完后继续预测和审计，暂停生成新因子。自动晋升要求通过样本外、留出、排列、相关性及缩水夏普检验，缺失率不超过 45%。既有独立 RD-Agent 按钮仍可发起付费研究。
5. 在「自进化 → 进化记录与回退」查看最近 15 次变更。仅允许回退对象的最新未回退变更。新晋升因子退回候选，休眠因子恢复活跃。权重以新版本恢复旧参数，历史预测、结算和成交保留。需要等待下一批同版本收盘预测才能重新参与门控。AI 建议只注入研判上下文，模拟账户归因不能验证券商实盘表现。

首次启动会自动新增因子研究标识、结算来源标识及版本记录表。建议升级前保留数据库备份。可通过关闭第 7 项停止定时研究，不影响手动复盘和其余任务。
