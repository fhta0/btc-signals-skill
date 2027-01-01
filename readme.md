# Crypto Investment Advisor (formerly Py BTC Signals)

**English:** Open-source **Python** toolkit for **Bitcoin** market data (**Yahoo Finance** + **OKX** public API), **technical indicators** (RSI, MACD, Bollinger Bands, moving averages), **multi-strategy trading signals**, and simple **backtesting**. Educational / research only — not investment advice.

开源比特币行情与技术分析工具：**yfinance / OKX** 双数据源、多策略信号、基础回测；与代码实现一致。仅供学习研究，不构成投资建议。

## 项目定位

Crypto Investment Advisor 是只读加密资产研究项目；保留原 BTC Signals 技术指标、信号和回测使用方式。多智能体架构已通过设计复审，V2.2b 提供离线运行器（[RFC-001 Rev.2](docs/rfc-001-ai-investment-research-agents.md)）。新安装入口仅提供合成演示和公开市场研究，不运行交易、邮件、真实账户或定时任务。原本的交易脚本仅留作历史兼容，不纳入新安装包、Skill 或智能体工具。

## Advisor V2.2a（公开证据契约 / 离线演示）

`crypto-advisor --research-demo` 展示合成行情、资金费率、持仓量（OI）、证据账本、引用校验和离线模拟模型。默认不调用真实模型、不接触账户，不产生交易指令。V2.2b 新增离线三角色编排。详见 [V2.2a 工具契约](docs/v2.2a-tool-contracts.md)。

## Advisor V2.2b（多智能体离线研究 / 单 Agent 对照）

```bash
crypto-advisor --agent-demo single
crypto-advisor --agent-demo team
```

同一合成账本上运行单 Agent 基线或 Research → 独立 Blind Challenge → Critique → Decision 四阶段。Python 校验严格 JSON Schema、逐字段证据引用、完整数据、时间与预算；最终账户风险未知时禁止增加风险。输出为研究、非真实交易建议。默认 mock、零外部调用、零成本；V2.2c 提供默认关闭的真实模型适配接口与私有费用账本，账户摘要、调度和邮件未启用。详见 [V2.2b 运行器](docs/v2.2b-agent-runner.md)。

## Advisor V2.2c（真实模型适配 / 持久费用预算 / 对照评估）

```bash
crypto-advisor --evaluation-demo
```

默认零外部调用，配对评估使用合成证据，不能推断实际投资收益。可选 OpenAI
Responses API 适配器仅在可信本地 Python 中显式配置，并绑定私有 SQLite 日/月
费用预算，预留后才允许网络；无 CLI 实网开关，无账户摘要或交易能力。
[技术文档及限制](docs/v2.2c-provider-evaluation.md)。

## Advisor V2.3（历史研究回放 / 虚拟成交 / 绩效）

```bash
crypto-advisor --shadow-demo
```

合成研究证据、三组预先冻结的虚拟方向、严格共同 UTC 小时网格，使用独立
临时 SQLite 追加日志、下一根 K 线开盘模拟成交、手续费、滑点、固定计划资金费率、
净收益及观察最大回撤。只比较脚本示例，不是已经验证的模型收益。可信本地 Python
可显式使用独立私有 SQLite 和调用者提供的公开历史证据回放；无真实前向证明、无
账户/API 密钥/真实模型调用/自动交易/调度。详见 [V2.3 技术文档](docs/v2.3-shadow-evaluation.md)。

## Advisor V2.0（研究模块）

新增一个与旧交易执行器隔离的只读分析入口，可离线演示、读取已完成的多周期行情、生成本地私人账户及风险报告。**不执行交易，不在公开 CI 中读取真实账户。**

```bash
python scripts/advisor_review.py --demo
python scripts/advisor_review.py --market --symbol BTC-USDT --market-type SPOT
```

真实只读账户配置、输出安全要求、风险指标与局限见 [Advisor V2.0 文档](docs/advisor-v2.md)。

## Advisor V2.1（私有历史与通知草稿）

新增 SQLite 私有账户历史、经核实资金流调整净值、回撤计算及每日邮件摘要/风险状态变化预警草稿。暂未部署调度或邮件发送。详见 [V2.1 历史及云端部署规划](docs/advisor-v2.1-history.md)。

## OpenClaw Skill

本仓库包含符合 [AgentSkills](https://agentskills.io/) / [OpenClaw](https://docs.openclaw.ai/skills/) 的技能定义：

- 路径：`skills/py_btc_signals/SKILL.md`
- Skill `name`：`py_btc_signals`（`snake_case`）

**使用方式（任选其一）**

1. **整仓作为工作区**：用 OpenClaw 打开本仓库根目录，技能会随项目被识别（若配置扫描 `skills/` 或 `.agents/skills/`，以你的 `openclaw.json` 为准）。
2. **复制到全局技能目录**：将 `skills/py_btc_signals` 复制到 `~/.openclaw/skills/` 或当前工作区的 `skills/`，并确保执行命令时的工作目录仍是**本仓库根**（脚本依赖 `scripts/`）。
3. **CLI 验证**：`openclaw skills list`；新建会话或 `openclaw gateway restart` 后生效。详见 [Creating Skills](https://docs.openclaw.ai/tools/creating-skills)。

`SKILL.md` 内使用 `{baseDir}` 表示技能目录；仓库根目录为 `{baseDir}/../..`。

## 新包安装与兼容

建议使用 Python 3.12 和独立虚拟环境。本阶段不发布到公开 PyPI。

```bash
python -m pip install -e .
crypto-advisor --demo
python -m crypto_advisor --demo
```

新入口亦支持 `--market`（需公开网络）；原 `python scripts/advisor_review.py --demo`、市场/私人账户 CLI、历史 CLI、旧量化脚本和旧 Skill 目录名不变。私人账户与历史仅使用可信本地源码 checkout，不在安装包新入口提供账户操作。原有 OpenClaw Skill 的名称保持不变，待实际注册验证再另行迁移。详见 [迁移指南](docs/project-migration.md)。

## 环境要求

- 新包 Python 3.12+；旧脚本保留原入口
- 可访问外网（`yfinance` / OKX 数据源）

## 安装

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

## 目录结构

```text
crypto-investment-advisor/
├── readme.md
├── requirements.txt
├── pytest.ini
├── pyproject.toml
├── MANIFEST.in
├── docs/
├── tests/
├── skills/
│   └── py_btc_signals/
│       └── SKILL.md
└── scripts/
    ├── crypto_advisor/  # 公开 CLI
    ├── advisor/         # 共享研究与本地历史模块
    ├── advisor_review.py
    ├── advisor_history.py
    ├── datasource/
    │   ├── __init__.py
    │   ├── base.py
    │   ├── yfinance_source.py
    │   └── okx_source.py
    ├── fetch_price.py
    ├── indicators.py
    ├── signal_generator.py
    ├── backtest.py
    ├── paper_trade.py     # 模拟盘执行器
    └── okx_live_trade.py  # OKX 实盘/模拟盘执行器（需 API Key）
```

## 依赖（与 `requirements.txt` 一致）

- yfinance>=0.2.28
- pandas>=2.0.0
- numpy>=1.24.0
- pytest>=8.0.0
- matplotlib>=3.7.0
- httpx>=0.28,<1（独立只读 Advisor）
- tzdata>=2024.1（跨平台时区支持）
- cryptography>=44,<51（离线角色分离 Ed25519 签名校验）

## 行情脚本

```bash
python scripts/fetch_price.py --symbol BTC-USD --period 30d --interval 1h --save
python scripts/fetch_price.py --symbol BTC-USD --period 30d --interval 1h --source okx --market-type SPOT
```

- 支持 `--symbol` / `--period` / `--interval`
- `--source`：`okx`（默认）或 `yfinance`
- `--market-type`：仅 OKX 有效，`SPOT` 或 `SWAP`
- CLI 统一使用 `BTC-USD` 风格；OKX 侧对 **已验证** 的 `BTC-USD` / `ETH-USD` 映射为 `*-USDT`，其它 `*-USD` 会报错；原生 `BASE-USDT` 可直接使用（逻辑见 `scripts/datasource/okx_source.py`）
- OKX 数据源下 `period` 暂要求 `Nd` 形式（如 `30d`）
- `--save` 会将 CSV 落盘到 `data/`

## 信号脚本

```bash
python scripts/signal_generator.py --symbol BTC-USD --period 7d --interval 1h --strategies all
python scripts/signal_generator.py --symbol BTC-USD --period 7d --interval 1h --strategies rsi,macd --source okx
```

### 支持策略

- `rsi`
- `macd`
- `bollinger`
- `ma_crossover`

### 输出字段（与 `generate()` 返回一致）

- `timestamp`
- `symbol`
- `current_price`
- `total_score`
- `action`（BUY / SELL / HOLD）
- `direction`（做多 / 做空 / 观望）
- `signals`（数组）
- `risk_notes`（数组）

## 回测脚本

```bash
python scripts/backtest.py --symbol BTC-USD --period 180d --interval 1d --strategy ma_crossover --capital 10000
python scripts/backtest.py --symbol BTC-USD --period 30d --interval 1h --strategy rsi --capital 10000 --source okx
```

### 回测结果字段（与 `_calculate_returns()` 返回一致）

- `total_return`
- `buy_hold_return`
- `excess_return`
- `final_capital`
- `sharpe_ratio`
- `max_drawdown`
- `total_trades`

### 年化系数规则（与 `annualization_factor()` 一致）

- 分钟级（如 `1m/5m/15m`，排除 `mo`）：`sqrt(365*24*60/minutes)`
- 小时级（如 `1h/4h`）：`sqrt(365*24/hours)`
- 日级（如 `1d`）：`sqrt(365/days)`
- 其他：`sqrt(365)`

## 指标计算说明

- RSI 使用 Wilder 平滑（`ewm(com=period-1, adjust=False)`），便于与主流平台对齐。
- MACD 信号判断使用 histogram 正负。

## 模拟盘脚本

```bash
python scripts/paper_trade.py --symbol BTC-USD --period 7d --interval 1h --capital 10000
python scripts/paper_trade.py --symbol BTC-USD --source okx --strategies all --once
```

- 模拟全仓买卖，记录盈亏与权益
- 支持 `--trailing-stop-pct`（移动止盈回撤阈值）
- 支持 `--position-pct`（单次买入使用现金比例）
- 状态文件按 `symbol_source_market_type_strategies` 分桶，避免跨策略串仓

### 状态文件

- 路径：`data/paper_state_{symbol}_{source}_{market_type}_{strategies}.json`
- 包含 `cash`、`qty`、`avg_cost`、`realized_pnl`、`meta` 等字段
- 启动时校验元数据一致性，不匹配则重置为新账户

## OKX 实盘/模拟盘脚本

```bash
# 模拟盘（默认）
python scripts/okx_live_trade.py --symbol BTC-USD --period 7d --interval 1h

# 实盘（需配置 .env）
python scripts/okx_live_trade.py --live --symbol BTC-USD
```

- 需在 `.env` 配置 `OKX_API_KEY`、`OKX_API_SECRET`、`OKX_API_PASSPHRASE`
- 支持 `--trailing-stop-pct`（移动止盈）
- 订单记录写入 `data/okx_orders.csv`
- 自动同步 OKX 服务器时间，避免签名过期
- 当前仅支持现货（SPOT），无法做空

### .env 配置

```bash
OKX_API_KEY=your_api_key
OKX_API_SECRET=your_api_secret
OKX_API_PASSPHRASE=your_passphrase
```

## 测试

```bash
pytest -q
pytest -q -m integration
```

默认测试不依赖外网；`-m integration` 会请求 OKX 等（见 `pytest.ini`）。


## 免责声明

本项目仅用于学习研究，不构成投资建议。

### V2.4 forward research (offline demo)
`python -m crypto_advisor --forward-demo` runs a synthetic prospective
collection protocol, without live requests or credentials. For separately
authorized local public GET collection and private read-only account capture,
see [V2.4 technical design](docs/v2.4-forward-research.md). No model invocation
or order execution is enabled; forward results are hypothetical.


### V2.5a private scheduler (offline only)

`python -m crypto_advisor --scheduler-demo` exercises a temporary persistent
hourly queue and restart deduplication with a fixed synthetic team fixture.
For explicit private local initialization and ticks, see
[V2.5a scheduler design](docs/v2.5a-private-scheduler.md). No real cloud deployment,
account reads, paid model calls, email or trade execution is enabled.


### V2.5b persistent research (offline only)

`python -m crypto_advisor --persistent-research-demo` exercises a separate
private research database with four synthetic hours, atomic queue/record
commit, strict synthetic account/cashflow checks and cashflow-adjusted NAV
and drawdown. See [V2.5b design](docs/v2.5b-persistent-research.md) for
explicit offline initialization/tick/history, retention and future gates.
Research leases require 30–120 seconds; history/status use read-only snapshots
and never perform retention cleanup. A structurally valid nonpositive equity
produces an auditable permanent NAV break.
No real account, paid model, mail or automatic trading is available in this
supervisor; no cloud service deployed.

### V2.5c-1 private account reconciliation (offline-verified contract)

The new `account_readonly` adapter and `account_ledger` are explicitly local
Python APIs, not public CLI or model inputs. Fixed signed GETs, dedicated
funding/trading pagination, owner-private hourly history, exact candidate
cashflow reconciliation and fixture NAV/risk checks; default live access
is refused before credentials or transport are opened. Real NAV remains
unknown pending actual exchange finality and valuation boundary verification.
See [design and limitations](docs/v2.5c1-account-reconciliation.md).

### V2.5c-2 personal research (local-only, offline verified)

Private archive research and calibration diagnostics are separate Python APIs,
not public CLI. Explicit local archive consent, fixed independent public
market universe, coarse local account/risk/strategy/challenge report; public
model stages reuse existing adapter and persistent budget only with separate
authorization (zero paid calls by default). No private data in model prompts,
no certified live NAV or relaxed cashflow proof. Fixture single/team evaluation
measures safety/coverage only. See [V2.5c-2 design](docs/v2.5c2-personal-research.md).


### V2.5c-3 account validation (offline contracts)

Fixed fixture direct USD price evidence for USDT/USDC, depeg and source
disagreement diagnostics, conservative collateral/liability component coverage,
and bounded training-only calibration with precommitted chronological holdout.
No real price or NAV certificate, no production rule relaxation or new network
endpoint; private archive validation needs separate local opt-in.
See [V2.5c-3 design](docs/v2.5c3-account-validation.md).

### V2.5d-1 read-only readiness (candidate only)

Fixed Kraken/Gemini direct USD trade adapters (explicit public opt-in), gated
OKX config mode/permission verification, role-separated signed inventory,
reconciliation and ground-truth manifests, expiring and revocable candidate
evidence. No real NAV, no new private endpoints, no automated execution.
See [V2.5d-1 design](docs/v2.5d1-readonly-readiness.md).


### V2.5d-2 independent evidence validation (candidate only)

Explicitly gated local comparison of normalized master/subaccount inventories,
gross assets, liabilities, collateral, settlement and cash-flow evidence
against separately signed reference statements and an independent roster.
Private bounded append-only journal replays signed evidence and monotonic
revocations under an externally retained checkpoint. V2.5d-2.1 separates
stablecoin book and market values, enforces canonical decimals and master
position mode, and stores journal time in milliseconds; prior seconds journals
are rejected. No new private network
calls, no live certification, no production reconciliation relaxation.
See [V2.5d-2 design](docs/v2.5d2-evidence-validation.md).


### V2.5d-3 controlled collection and hourly shadow acceptance (offline)

Read-only raw bill-page commitments and independent replay, account-specific
configuration and nonstable USD price evidence, separate checkpoint custody and
recovery verification, and contiguous hourly shadow acceptance. All new gates
are disabled by default. No automatic external backups, live independent source
provisioning, scheduler activation or production NAV authorization. See
[V2.5d-3 design and limitations](docs/v2.5d3-shadow-acceptance.md).

### V2.6a private deployment pilot

Windows/Linux offline installation from a reviewed wheel and trusted local
wheelhouse, private configuration and no-network doctor, separately authorized
single-hour read-only capture and independent signed evidence acceptance.
Real pilot: independently pinned single master with no subaccounts, exact local
receipt binding and continuous deployment shadow wrapper. Private staged wheelhouse
and explicit Windows ACL acknowledgement; only USDT/USDC linear swaps supported.
Additional nonstable market/book and simple perpetual mark gates are candidate
checks only, not NAV certification. No automatic signing, paid model calls,
email, scheduling activation or trading. Real independent evidence and baseline
are still operator-provisioned. See the
[private deployment runbook](docs/v2.6a-private-deployment.md).
