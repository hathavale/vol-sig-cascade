"""F03/F04: contract storage, auto-grouping, cost basis (legacy db.py:234-405)."""
import re

from psycopg.rows import dict_row

# Blank-strategy groups hold at most 2 legs (a vertical), then SYM 2, SYM 3, ...
AUTO_GROUP_MAX_LEGS = 2
# A strategy groups legs by strategy, falling back to symbol when unnamed.
GROUP_KEY = "COALESCE(NULLIF(strategy, ''), symbol)"


def occ_id(symbol, option_type, strike, expiration) -> str:
    """OCC symbol, e.g. IBM260702C00130000; '' when the date is malformed."""
    try:
        y, m, d = expiration.split("-")
        cp = "C" if option_type.lower() == "call" else "P"
        return f"{symbol.upper()}{y[2:]}{m}{d}{cp}{int(round(float(strike) * 1000)):08d}"
    except Exception:
        return ""


def make_label(symbol, option_type, strike, expiration, side="long", quantity=1) -> str:
    sgn = "+" if side == "long" else "-"
    qty = f"{sgn}{float(quantity):g} " if float(quantity) != 1 or side == "short" else ""
    return f"{qty}{symbol.upper()} {expiration} {float(strike):g}{option_type[0].upper()}"


def list_contracts(pool) -> list:
    with pool.connection() as conn:
        return conn.cursor(row_factory=dict_row).execute(
            "SELECT * FROM optracker_contracts "
            "ORDER BY strategy, symbol, expiration, strike, option_type"
        ).fetchall()


def _resolve_auto_strategy(cur, symbol, option_type, strike, expiration):
    """Auto-group name (SYM, SYM 2, ...) for a blank-strategy leg.

    Re-adding an existing leg reuses its group; otherwise join the newest group
    with room, else start a new numbered one.
    """
    cur.execute(
        """
        SELECT strategy, count(*) AS n,
               bool_or(option_type = %s AND strike = %s AND expiration = %s) AS has_leg
        FROM optracker_contracts
        WHERE symbol = %s AND strategy LIKE %s
        GROUP BY strategy
        """,
        (option_type, strike, expiration, symbol, f"{symbol}%"),
    )
    pat = re.compile(rf"^{re.escape(symbol)}( (\d+))?$")
    groups = []  # (num, name, n, has_leg)
    for row in cur.fetchall():
        m = pat.match(row["strategy"])
        if m:
            groups.append((int(m.group(2)) if m.group(2) else 1, row["strategy"], row["n"], row["has_leg"]))
    if not groups:
        return symbol
    groups.sort()
    for _num, name, _n, has_leg in groups:
        if has_leg:
            return name
    last = groups[-1]
    return last[1] if last[2] < AUTO_GROUP_MAX_LEGS else f"{symbol} {last[0] + 1}"


def create_contract(pool, symbol, option_type, strike, expiration, label="", strategy="",
                    side="long", quantity=1):
    symbol = symbol.upper().strip()
    option_type = option_type.lower().strip()
    side = "short" if str(side).lower().strip() in ("short", "sell", "-1") else "long"
    quantity = abs(float(quantity or 1)) or 1
    strategy = (strategy or "").strip()
    label = label or make_label(symbol, option_type, strike, expiration, side, quantity)
    contract_id = occ_id(symbol, option_type, strike, expiration)
    with pool.connection() as conn:
        cur = conn.cursor(row_factory=dict_row)
        if not strategy:
            strategy = _resolve_auto_strategy(cur, symbol, option_type, strike, expiration)
        cur.execute(
            """
            INSERT INTO optracker_contracts
                (strategy, symbol, option_type, strike, expiration, contract_id, label, side, quantity)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (strategy, symbol, option_type, strike, expiration)
            DO UPDATE SET active = TRUE, side = EXCLUDED.side,
                          quantity = EXCLUDED.quantity, label = EXCLUDED.label
            RETURNING *
            """,
            (strategy, symbol, option_type, strike, expiration, contract_id, label, side, quantity),
        )
        return cur.fetchone()


def set_strategy_cost_basis(pool, name, cost_basis) -> bool:
    """One cost basis per strategy: stored on its lowest-id leg, cleared on the others."""
    with pool.connection() as conn:
        row = conn.execute(
            f"SELECT min(id) FROM optracker_contracts WHERE {GROUP_KEY} = %s", (name,)
        ).fetchone()
        if not row or row[0] is None:
            return False
        conn.execute(f"UPDATE optracker_contracts SET cost_basis = NULL WHERE {GROUP_KEY} = %s", (name,))
        conn.execute("UPDATE optracker_contracts SET cost_basis = %s WHERE id = %s", (cost_basis, row[0]))
        return True


def delete_contract(pool, pk) -> bool:
    with pool.connection() as conn:
        return conn.execute("DELETE FROM optracker_contracts WHERE id = %s", (pk,)).rowcount > 0


def delete_all_contracts(pool) -> int:
    with pool.connection() as conn:
        return conn.execute("DELETE FROM optracker_contracts").rowcount
