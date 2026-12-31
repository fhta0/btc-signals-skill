# PR #1 / RFC-001 Rev.2 — 首轮评审处理说明

来源：[@21497724 评审（a3d9360）](https://github.com/fhta0/btc-signals-skill/pull/1#pullrequestreview-6572127611)。本轮仅修复 V2.0–V2.1 并修订设计，不实现模型调用、自动现金流、定时任务、邮件发送或交易。

## 代码与测试

| 评审项 | 本轮处理 |
| --- | --- |
| 3.1 净值链锁死 | 入库前对非递增估值降级并保留无效观察；拒绝 ending equity - flow <= 0 的核实；重复导入与后续可恢复测试。历史已写入错误记录不覆盖、不伪造连续性；追加更正机制属后续设计。 |
| 3.2 Windows SQLite | 测试连接显式 closing；CI Ubuntu/Windows Python 3.12 矩阵，UTF-8。此次本地 Linux 结果不是 Windows 验证。 |
| 3.3 权限请求 | 同一 capture 上下文只验证一次，退出清缓存；每次新采集或独立方法重新核验。失败不缓存；不扩充 GET 白名单。 |
| 3.4 日报无效尾部 | 前基准与当日末值采用最后有效观察，同时显示末次实际观察与有效计数；已排队草稿保持不可覆盖，后续投递前刷新策略待设计。 |
| 3.5 风险门禁 | unknown 强制内层门禁 unknown_no_new_risk；不完整衍生敞口不计算总名义价值；测试过期/不足样本。 |
| 3.6 告警 | 事务内算风险和更新状态；确定性 snapshot/prior/current 事件键；同一状态或同快照同转换不重复入队。跨快照冷却是 V2.4 设计，不是已实现能力。 |
| 3.7 建库 | schema 和 metadata 在一个显式事务；可捕获的初始化失败关闭连接并删除本次创建文件；既有陌生库仍拒绝，突然断电遗留空库不自动删除。 |
| 3.8 不支持仓位 | 暴露 MARGIN/OPTION/OTHER（UNKNOWN）等不支持类别计数，缺失仓位规模/名义价值降级；历史快照保留计数；不静默当作零风险。 |
| 3.9 空余额 | 仍将空字符串视为未知，不擅自假定零；需真实只读账户授权及官方口径联调后再判断。 |
| 3.10 细节 | K 线确认字段允许扩展列；时间同步失败下次采集可重试；UTC bar timestamp；净值 None 防御；纠正 MCP docstring。公开行情仍使用原固定公开主机（地区适配需后续单独测试）；CLI 在创建私有库之前校验报告、record 再独立验证的重复 normalize 是有意防止无效库创建，后续可提取内部校验对象，未取消。 |

新增回归覆盖：重复估值、非法/冲突核实、回溯时间、未知门禁、无效尾部日报、状态恢复、初始化故障、SQLite 连接关闭、CLI attest/queue/export/防覆盖/CI 保护、配置白名单/头注入/缺环境/非法 demo/repr、权限采集次数、公开时间同步/模拟盘头/重定向/错误脱敏、未知敞口、非法 NAV、市场短/过期/横盘、账户输出不打印金额、非法 symbol。未声称穷尽所有字段组合或并发/故障场景。

本地 Python 3.12 Linux：`python -m pytest -m "not integration" -q` 87 passed, 1 deselected（第三方 anyio 插件弃用警告）；`python -m unittest tests.test_advisor tests.test_advisor_history -q` 31 passed；`python scripts/advisor_review.py --demo` exit 0。均使用合成数据/mock，网络集成测试未运行。Windows 结果由新增 CI 矩阵验证，提交时尚未取得。

## RFC Rev.2

- 2.1：先单 Agent + 反方清单对照，三角色四调用阶段，盲审上下文隔离；Python 只读证据账本和 FINAL_VALIDATE 引用/时点/权限核验，ModelAdapter 为核心，SDK 可选；修正仓库 Skill 与工具现状。
- 2.2：拟议定量冲突阈值、默认关闭外发授权、字段白名单与金额/数量禁发，未支持敞口保守门禁、长期记忆抗注入；真实账户参数待授权，不将拟议默认值当成批准。
- 2.3：冻结历史仅安全回归，不用于模型收益结论；实时前向影子评估、冻结预测、统一模拟仓位/成交/成本协议、覆盖率和重复运行指标；均待实现。
- 2.4：自动只读现金流核实纳入 V2.3 工程验收及 V2.4 硬前置；预算默认为零、拟议熔断与告警参数、SQLite 迁移/回滚。
- 2.5：认同命名方向，保留旧 Skill 至实际兼容性验证，清点旧硬编码与扁平导入；独立仓库重命名及迁包 PR，pyproject.toml 与旧 CLI 双轨测试。未改仓库名或实施迁包。

请复审上述修复及未实施边界。重点验证非递增估值与现金流、Windows CI、采集权限缓存边界、日报尾部与告警一致性；若现设计阈值或评估协议需调整，请标注阻塞项。

## 第二轮复审收尾

[@21497724 第二轮报告](https://github.com/fhta0/btc-signals-skill/pull/1#pullrequestreview-6572323107) 确认 Rev.2 通过、核心代码无阻塞。用户批准合并前收尾：修正 UTF-8 文件读取，Windows CI 追加关闭 UTF-8 模式的专项回归；导入层拒绝非空或非法 excluded_position_types，unknown 时回撤置 None；新增二次恶化告警、上海跨日收益/回撤、扩展 K 线、导入纵深防御测试。本地 Linux 91 passed / 1 integration deselected，专项 unittest 35 passed，demo exit 0；Windows 验证由本次提交的 CI 执行。长生命周期时间同步策略、模拟仓位映射与 tracing 断言留在后续阶段；现有 CLI 使用短生命周期 Client。没有调用真实账户、交易接口或启用模型。
