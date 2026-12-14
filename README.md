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

1. **安装 Python 3.11+ 与创建虚拟环境**：
   ```powershell
   cd <你的工作目录>\quant-hub
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```
2. **安装 PyTorch（GTX 1660 Ti 支持 Turing `sm_75`，可直接开 GPU 加速）**：
   - 先运行 `nvidia-smi` 查看驱动支持的最高 CUDA 版本：
   ```powershell
   # CUDA 12.6（推荐驱动 >= 560）
   pip install torch --index-url https://download.pytorch.org/whl/cu126
   # 若为旧驱动，可改用 cu121 或 CPU 版：
   # pip install torch --index-url https://download.pytorch.org/whl/cu121
   ```
3. **安装量化与 Web 核心依赖**：
   ```powershell
   pip install -r requirements.txt
   ```
4. **配置 DeepSeek / LLM 密钥**（如未配置）：
   - 凭据路径为本机用户目录下的 `~/.tauric/tradingagents/credentials.json`（不随 Git 提交）。
5. **一键启动工作台**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\start.ps1
   ```

## 3. 两台电脑协作流程

GitHub 仅同步源码；`data/quant_hub.db`（自选股、模拟盘、复盘台账）与 `data/*.parquet` 行情缓存默认被 `.gitignore` 排除，避免二进制合并冲突。

- **每次开始工作前先拉取最新代码**：
  ```powershell
  git pull origin main
  ```
- **修改验证完毕后提交推送**：
  ```powershell
  git add .
  git commit -m "chore: update strategy or workbench"
  git push origin main
  ```
- 如需跨电脑迁移历史持仓与自选数据，直接拷贝 `data/quant_hub.db` 覆盖即可。
