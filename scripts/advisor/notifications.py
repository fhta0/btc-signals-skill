"""Prepare private email drafts in a durable outbox; never send email."""
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from zoneinfo import ZoneInfo

from .history import now_utc, stamp, utc
from .risk import dec, text


def _enqueue(history,event_key,kind,subject,body,now):
    return history.db.execute("""INSERT OR IGNORE INTO outbox
        (event_key,kind,created_at,subject,body) VALUES (?,?,?,?,?)""",
        (event_key,kind,stamp(now),subject,body)).rowcount == 1


def queue_risk(history,now=None):
    now=now or now_utc()
    with history.db:
        history.db.execute("BEGIN IMMEDIATE")
        status=history.risk(now)
        current=status["level"]+":"+status["reason"]
        state=history.db.execute("SELECT value FROM alert_state WHERE name='risk'").fetchone()
        prior=state[0] if state else None
        if prior==current:
            return False
        history.db.execute("INSERT OR REPLACE INTO alert_state VALUES ('risk',?)",(current,))
        recovery=status["level"]=="within_band"
        if recovery and prior is None:
            return False
        title="风险数据恢复/状态改善" if recovery else "风险预警：状态变化"
        r=status.get("risk",{})
        body="\n".join([
            "OKX 私人账户研究通知（不是自动交易指令）",
            "记录时间（UTC）："+stamp(now),
            "最近观察："+str(status["latest"]),
            "风险等级："+status["level"],"原因："+status["reason"],
            "已验证当前回撤比例："+str(r.get("cashflow_adjusted_drawdown_fraction") if status["level"]!="unknown" else None),
            "旧状态："+str(prior), "回撤分级为拟议研究规则，不保证实际最大损失。",
            "如数据缺失或风险升高，复核账户及资金流；不自动执行任何交易。"])
        # Same snapshot and transition are idempotent, including concurrent callers.
        key=sha256(repr((status["latest"],prior,current)).encode()).hexdigest()
        return _enqueue(history,"risk:"+key,"risk",title,body,now)


def daily_summary(history,day,zone="Asia/Shanghai",now=None):
    now=now or now_utc()
    selected=date.fromisoformat(day)
    tz=ZoneInfo(zone)
    start=datetime.combine(selected,time.min,tzinfo=tz).astimezone(timezone.utc)
    end=datetime.combine(selected+timedelta(days=1),time.min,tzinfo=tz).astimezone(timezone.utc)
    if end>now:
        raise ValueError("Daily summary requires a completed local day")
    samples=history.series()
    today=[r for r in samples if start<=utc(r["observed_at"])<end]
    before=[r for r in samples if utc(r["observed_at"])<start]
    prev=next((r for r in reversed(before) if r["valid"]),None)
    last=next((r for r in reversed(today) if r["valid"]),None)
    a=dec(prev["nav"]) if prev else None
    b=dec(last["nav"]) if last else None
    ret=(b/a-1) if a is not None and a>0 and b is not None else None
    body="\n".join([
        "日期："+selected.isoformat()+" ("+zone+")",
        "账户范围：资金 + 统一交易账户，非全资产合计",
        "观察次数："+str(len(today)),
        "有效快照次数："+str(sum(r["valid"] for r in today)),
        "间隔超2小时的观测："+str(sum(r["gap_gt_2h"] for r in today)),
        "首个比较基准："+str(prev["observed_at"] if prev else None),
        "末次观察："+str(today[-1]["observed_at"] if today else None),
        "末次有效观察："+str(last["observed_at"] if last else None),
        "最近有效权益估值(USD)："+str(last["equity_usd"] if last and last["valid"] else None),
        "观测点之间经核实现金流调整收益比例："+str(text(ret)),
        "自可验证历史起点最大观测回撤："+str(last["max_drawdown_observed"] if last else None),
        "以上仅基于观测点；未捕获盘中净值极值，不代表精确自然日收益。未知项不可视为零。",
        "行情、交易历史与 AI 综合建议待后续模块接入。"])
    return body


def queue_daily(history,day,zone="Asia/Shanghai",now=None):
    now=now or now_utc()
    with history.db:
        history.db.execute("BEGIN IMMEDIATE")
        body=daily_summary(history,day,zone,now)
        return _enqueue(history,"daily:"+zone+":"+date.fromisoformat(day).isoformat(),
                        "daily","加密货币账户每日研究摘要 "+day,body,now)


def drafts(history):
    return [dict(r) for r in history.db.execute("SELECT * FROM outbox ORDER BY id")]
