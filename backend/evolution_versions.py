"""Append-only evolution changes. Callers record a change inside the owning transaction."""
from datetime import datetime

from .trading_calendar import CST


def _init(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS evolution_versions (
            id INTEGER PRIMARY KEY, kind TEXT NOT NULL, subject_id INTEGER NOT NULL,
            label TEXT NOT NULL, prior TEXT NOT NULL, current TEXT NOT NULL,
            reason TEXT NOT NULL, created_at TEXT NOT NULL, reverted_at TEXT
        )
    """)


def record_change(conn, kind, subject_id, label, prior, current, reason):
    _init(conn)
    conn.execute("""INSERT INTO evolution_versions
        (kind,subject_id,label,prior,current,reason,created_at) VALUES (?,?,?,?,?,?,?)""",
        (kind, subject_id, label, str(prior), str(current), reason, datetime.now(CST).isoformat()))


def recent_changes(conn):
    _init(conn)
    return [dict(row) for row in conn.execute("""
        SELECT v.*, (reverted_at IS NULL AND NOT EXISTS (
            SELECT 1 FROM evolution_versions newer WHERE newer.kind=v.kind
            AND newer.subject_id=v.subject_id AND newer.id>v.id
        )) AS can_revert FROM evolution_versions v ORDER BY v.id DESC LIMIT 15
    """)]


def revert_change(version_id: int):
    from .evolution_hub import _connect

    now = datetime.now(CST)
    stamp = now.isoformat()
    with _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _init(conn)
        row = conn.execute("SELECT * FROM evolution_versions WHERE id=?", (version_id,)).fetchone()
        if not row or row["reverted_at"] or conn.execute(
            "SELECT 1 FROM evolution_versions WHERE kind=? AND subject_id=? AND id>?",
            (row["kind"], row["subject_id"], version_id),
        ).fetchone():
            raise ValueError("版本不存在、已回退或已有更新，请刷新记录")
        if row["kind"] == "weights":
            latest = conn.execute("SELECT MAX(id) FROM meta_weights_history").fetchone()[0]
            if str(latest) != row["current"]:
                raise ValueError("当前权重版本已变化")
            # Restore parameters only. Samples and outcomes remain historical facts.
            changed = conn.execute("""
                INSERT INTO meta_weights_history (
                    updated_at,trade_date,w_price_kronos,w_capital_flow,w_sentiment_cycle,
                    w_global_macro,w_policy_rumor,bias_correction,rumor_reliability,
                    learning_rate,settled_samples,cumulative_hit_rate,mae_pct,note)
                SELECT ?,?,p.w_price_kronos,p.w_capital_flow,p.w_sentiment_cycle,
                    p.w_global_macro,p.w_policy_rumor,p.bias_correction,p.rumor_reliability,
                    p.learning_rate,c.settled_samples,c.cumulative_hit_rate,c.mae_pct,?
                FROM meta_weights_history p, meta_weights_history c WHERE p.id=? AND c.id=?
            """, (stamp, now.date().isoformat(), f"回退至权重 #{row['prior']}", row["prior"], latest))
        elif row["kind"] == "factor":
            changed = conn.execute("""
                UPDATE factors SET status=?,updated_at=? WHERE id=? AND status=?
                AND (status!='active' OR (SELECT COUNT(*) FROM factors WHERE status='active')>1)
            """, (row["prior"], stamp, row["subject_id"], row["current"]))
        else:
            raise ValueError("此变更不支持回退")
        if changed.rowcount != 1:
            raise ValueError("状态已变化、历史版本缺失或仅剩一个活跃因子")
        conn.execute("UPDATE evolution_versions SET reverted_at=? WHERE id=?", (stamp, version_id))
    return {"reverted": version_id, "reverted_at": stamp}
