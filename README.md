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
- 校验拒绝时只对有效报价继续检查硬止损、移动止盈、目标止盈。无排名时跳过依赖排名的基本面退出和轮动。T+1 冻结仍有效。点击执行时即使禁止开仓，也可能产生模拟卖单。
- 模拟器展示最近 5 次校验。SQLite 表 `paper_rebalance_audit` 按账户保存校验版本、模型、候选排名、计划及成交或拒绝结果。执行记录中 `result_json` 为空表示尚未写入执行结果，需按记录号核对委托后再决定是否重试。重置账户会清除该账户的记录。

本地运行 `python -m unittest discover -s tests` 和 `node --test tests/refresh.test.cjs` 进行离线回归。交易日期仍沿用现有工作日推算，报价检查基于日线日期和数据来源，无法保证行情源内部的逐笔时效。

本次只新增审计表，首次初始化模拟盘时自动建表。回退前先停止服务并备份 SQLite 库，在开发分支用 `git revert` 撤销本次升级提交，保留新增表即可。回退代码不会撤销已产生的模拟委托，旧版也没有本次组合验证保护。
