"""F05: per-leg model value + forward projection (legacy db.py:464-569). Logic copied verbatim."""
import math
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from optracker.pricing.models import price_option

ET = ZoneInfo("America/New_York")
RISK_FREE_RATE = float(os.getenv("RISK_FREE_RATE", "0.04"))


def _bs_leg(contract, scanned_at, underlying, sigma, sigma_iv=None,
            div_yield=None, rate=None):
    """Model fair value (American exercise, Barone-Adesi-Whaley) for one leg
    at a scan time, or None if not computable.

    Prefers the leg's own implied volatility captured from the chain; falls
    back to the underlying's realized vol. The dividend yield and risk-free
    rate captured at scan time are used when present (older rows fall back to
    no dividend / RISK_FREE_RATE). Time to expiry is measured from the scan to
    the expiration's market close (16:00 ET), in calendar years (ACT/365)."""
    vol = sigma_iv if (sigma_iv is not None and sigma_iv > 0) else sigma
    if underlying is None or vol is None or vol <= 0:
        return None
    try:
        exp = datetime.strptime(contract["expiration"], "%Y-%m-%d")
    except (ValueError, TypeError, KeyError):
        return None
    exp = exp.replace(hour=16, minute=0, tzinfo=ET)
    T = (exp - scanned_at).total_seconds() / (365.0 * 86400.0)
    return price_option(contract["option_type"], underlying,
                        float(contract["strike"]), T,
                        RISK_FREE_RATE if rate is None else rate, vol,
                        q=div_yield or 0.0)


# Z-scores for the projection band: 15 points spanning ±1σ. Spread values are
# not monotonic in the underlying (an iron condor peaks near flat), so the
# band must be evaluated on a grid — the ±1σ endpoints alone can miss the
# extremes and even exclude the flat value.
_PROJ_GRID = [i / 7.0 for i in range(-7, 8)]


def _project_strategy(legs, last_us, last_scan_dt, max_days=60):
    """Forward projection of the net model value past the last scan.

    Each leg is priced with the American-exercise model at its latest captured
    inputs — spot, implied vol (falling back to realized vol), dividend yield
    and rate — while time-to-expiry decays day by day. ``proj`` is the
    flat-underlying (pure theta) value; ``proj_lo``/``proj_hi`` bound the net
    value across underlying moves within ±1σ of the drifted lognormal
    distribution over the horizon, evaluated on a spot grid. Underlying moves
    use the realized vol (the underlying's own dynamics); option repricing
    uses the implied vol. Weekends are skipped and the horizon ends at the
    latest leg expiry. Returns [] if any leg lacks inputs.
    """
    if not legs or last_scan_dt is None:
        return []
    parsed = []
    for c in legs:
        us = last_us.get(c["id"])
        if us is None:
            return []
        vol_price = us["iv"] if (us["iv"] or 0) > 0 else us["rv"]  # reprice legs
        vol_under = us["rv"] if (us["rv"] or 0) > 0 else us["iv"]  # move the spot
        if not vol_price or vol_price <= 0 or not vol_under or vol_under <= 0:
            return []
        rate = us["r"] if us["r"] is not None else RISK_FREE_RATE
        try:
            exp = datetime.strptime(c["expiration"], "%Y-%m-%d").replace(
                hour=16, minute=0, tzinfo=ET)
        except (ValueError, TypeError, KeyError):
            return []
        sign = 1.0 if c["side"] == "long" else -1.0
        parsed.append((c["option_type"], us["S"], vol_price, vol_under,
                       float(c["strike"]), exp, sign, rate, us["q"] or 0.0))

    now = datetime.now(timezone.utc)
    end = max(p[5] for p in parsed)
    if end <= last_scan_dt:
        return []
    out = []
    day = (last_scan_dt.astimezone(ET) + timedelta(days=1)).replace(
        hour=16, minute=0, second=0, microsecond=0)
    steps = 0
    while day <= end and steps < max_days:
        if day.weekday() < 5:  # trading days only
            t_ahead = max((day - now).total_seconds() / (365.0 * 86400.0), 0.0)
            flat = 0.0
            grid = [0.0] * len(_PROJ_GRID)
            ok = True
            for otype, S, vol_p, vol_u, K, exp, sign, rate, q in parsed:
                texp = (exp - day).total_seconds() / (365.0 * 86400.0)
                pf = price_option(otype, S, K, texp, rate, vol_p, q=q)
                if pf is None:
                    ok = False
                    break
                flat += sign * pf
                # ±1σ quantiles of the drifted lognormal terminal spot.
                drift = (rate - q - 0.5 * vol_u * vol_u) * t_ahead
                sq = vol_u * math.sqrt(t_ahead)
                for gi, z in enumerate(_PROJ_GRID):
                    pg = price_option(otype, S * math.exp(drift + z * sq),
                                      K, texp, rate, vol_p, q=q)
                    if pg is None:
                        ok = False
                        break
                    grid[gi] += sign * pg
                if not ok:
                    break
            if ok:
                out.append({"t": day.isoformat(), "proj": round(flat, 4),
                            "proj_lo": round(min(min(grid), flat), 4),
                            "proj_hi": round(max(max(grid), flat), 4)})
        day += timedelta(days=1)
        steps += 1
    return out
