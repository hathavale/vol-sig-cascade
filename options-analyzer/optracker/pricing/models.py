"""F06: option pricing (BAW American / BSM European), IV solver, delta. Copied verbatim from legacy market_data.py:276-515."""
import math


def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def black_scholes(option_type, S, K, T, r, sigma):
    """Black-Scholes price for a European call/put (no dividends). Returns
    None if inputs are unusable. At/after expiry (T<=0) returns intrinsic
    value. Kept for backward compatibility — new code should call
    ``price_option``, which handles American exercise and dividend yield."""
    try:
        S, K, T, r, sigma = float(S), float(K), float(T), float(r), float(sigma)
    except (TypeError, ValueError):
        return None
    if S <= 0 or K <= 0 or sigma <= 0:
        return None
    is_call = option_type.lower().startswith("c")
    if T <= 0:
        return max((S - K) if is_call else (K - S), 0.0)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if is_call:
        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def _bs_generalized(is_call, S, K, T, r, sigma, b):
    """European price under generalized Black-Scholes with cost of carry ``b``
    (b = r: no dividends; b = r - q: continuous dividend yield q)."""
    sqt = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (b + 0.5 * sigma * sigma) * T) / sqt
    d2 = d1 - sqt
    if is_call:
        return (S * math.exp((b - r) * T) * _norm_cdf(d1)
                - K * math.exp(-r * T) * _norm_cdf(d2))
    return (K * math.exp(-r * T) * _norm_cdf(-d2)
            - S * math.exp((b - r) * T) * _norm_cdf(-d1))


def _baw_h(T, r, sigma):
    """The M/Kf term of the BAW quadratic, with its r→0 limit (M/Kf → 2/σ²T)
    so a zero rate doesn't divide by zero."""
    kf = 1.0 - math.exp(-r * T)
    if abs(kf) > 1e-12:
        return (2.0 * r / (sigma * sigma)) / kf
    return 2.0 / (sigma * sigma * T)


def _baw_solve(fval, lo, hi, decreasing):
    """Safeguarded Newton on a monotone boundary function, bracketed in
    [lo, hi]. ``fval(s)`` returns (f, f'). Converges in a handful of
    iterations; bisects whenever Newton steps out of the bracket."""
    s = 0.5 * (lo + hi)
    for _ in range(80):
        f, fp = fval(s)
        if (f > 0) != decreasing:  # f>0 on the lo side of the root
            hi = s
        else:
            lo = s
        ns = s - f / fp if abs(fp) > 1e-14 else 0.5 * (lo + hi)
        if not (lo < ns < hi):
            ns = 0.5 * (lo + hi)
        if abs(ns - s) <= 1e-9 * max(s, 1.0):
            return ns
        s = ns
    return s


def _baw_call(S, K, T, r, b, sigma, euro):
    sig2 = sigma * sigma
    sqt = sigma * math.sqrt(T)
    ebrt = math.exp((b - r) * T)
    nn = 2.0 * b / sig2
    q2 = 0.5 * (-(nn - 1.0) + math.sqrt((nn - 1.0) ** 2 + 4.0 * _baw_h(T, r, sigma)))
    if q2 <= 1.0:  # exercise boundary at infinity — effectively European
        return euro

    def fval(s):
        d1 = (math.log(s / K) + (b + 0.5 * sig2) * T) / sqt
        c = s * ebrt * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d1 - sqt)
        one = 1.0 - ebrt * _norm_cdf(d1)
        f = s - K - c - one * s / q2
        fp = one * (1.0 - 1.0 / q2) + ebrt * _norm_pdf(d1) / (sqt * q2)
        return f, fp

    # Bracket the critical price: f(K) < 0, f grows without bound above.
    lo, hi = K, 2.0 * K
    for _ in range(200):
        if fval(hi)[0] >= 0:
            break
        lo, hi = hi, hi * 2.0
    else:
        return euro
    s_star = _baw_solve(fval, lo, hi, decreasing=False)
    if S >= s_star:
        return S - K
    d1s = (math.log(s_star / K) + (b + 0.5 * sig2) * T) / sqt
    a2 = (s_star / q2) * (1.0 - ebrt * _norm_cdf(d1s))
    return euro + a2 * (S / s_star) ** q2


def _baw_put(S, K, T, r, b, sigma, euro):
    sig2 = sigma * sigma
    sqt = sigma * math.sqrt(T)
    ebrt = math.exp((b - r) * T)
    nn = 2.0 * b / sig2
    q1 = 0.5 * (-(nn - 1.0) - math.sqrt((nn - 1.0) ** 2 + 4.0 * _baw_h(T, r, sigma)))
    if q1 >= 0.0:
        return euro

    def fval(s):
        d1 = (math.log(s / K) + (b + 0.5 * sig2) * T) / sqt
        p = K * math.exp(-r * T) * _norm_cdf(sqt - d1) - s * ebrt * _norm_cdf(-d1)
        one = 1.0 - ebrt * _norm_cdf(-d1)
        f = K - s - p + one * s / q1
        fp = (-1.0 + ebrt * _norm_cdf(-d1)
              + (one + ebrt * _norm_pdf(d1) / sqt) / q1)
        return f, fp

    # Bracket: f > 0 near 0 (worth K(1-e^{-rT})), f(K) < 0.
    lo, hi = K / 2.0, K
    for _ in range(200):
        if fval(lo)[0] > 0:
            break
        lo /= 2.0
    else:
        return euro
    s_star = _baw_solve(fval, lo, hi, decreasing=True)
    if S <= s_star:
        return K - S
    d1s = (math.log(s_star / K) + (b + 0.5 * sig2) * T) / sqt
    a1 = -(s_star / q1) * (1.0 - ebrt * _norm_cdf(-d1s))
    return euro + a1 * (S / s_star) ** q1


def american_option(option_type, S, K, T, r, sigma, q=0.0):
    """American call/put price via the Barone-Adesi & Whaley quadratic
    approximation with continuous dividend yield ``q``. Collapses to the
    European price whenever early exercise cannot be optimal, and is always
    floored at both the European price and intrinsic value."""
    is_call = option_type.lower().startswith("c")
    intrinsic = max((S - K) if is_call else (K - S), 0.0)
    if T <= 0:
        return intrinsic
    b = r - q
    euro = _bs_generalized(is_call, S, K, T, r, sigma, b)
    if sigma * math.sqrt(T) < 1e-6:
        return max(euro, intrinsic)
    if is_call and b >= r:  # no dividends: American call = European
        return max(euro, intrinsic)
    if not is_call and r <= 0:  # r <= 0: American put = European
        return max(euro, intrinsic)
    if is_call:
        val = _baw_call(S, K, T, r, b, sigma, euro)
    else:
        val = _baw_put(S, K, T, r, b, sigma, euro)
    return max(val, euro, intrinsic)


def price_option(option_type, S, K, T, r, sigma, q=0.0, american=True):
    """Price one option leg. US equity options are American, so that is the
    default; ``american=False`` gives the European (Merton) price. Returns
    None if inputs are unusable; at/after expiry (T<=0) returns intrinsic."""
    try:
        S, K, T, r = float(S), float(K), float(T), float(r)
        sigma, q = float(sigma), float(q or 0.0)
    except (TypeError, ValueError):
        return None
    if S <= 0 or K <= 0 or sigma <= 0:
        return None
    is_call = option_type.lower().startswith("c")
    if T <= 0:
        return max((S - K) if is_call else (K - S), 0.0)
    if american:
        return american_option(option_type, S, K, T, r, sigma, q)
    return max(_bs_generalized(is_call, S, K, T, r, sigma, r - q), 0.0)


def bs_delta(option_type, S, K, T, r, sigma, q=0.0):
    """Black-Scholes-Merton delta (calls in [0,1], puts in [-1,0]), or None if
    the inputs are unusable. Used by the skew analytics when a chain row is
    missing Alpha Vantage's own delta; at/after expiry it is the step
    function."""
    try:
        S, K, T, r = float(S), float(K), float(T), float(r)
        sigma, q = float(sigma), float(q or 0.0)
    except (TypeError, ValueError):
        return None
    if S <= 0 or K <= 0:
        return None
    is_call = option_type.lower().startswith("c")
    if T <= 0 or sigma <= 0:
        itm = (S > K) if is_call else (S < K)
        return (1.0 if is_call else -1.0) if itm else 0.0
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    disc = math.exp(-q * T)
    return disc * _norm_cdf(d1) if is_call else -disc * _norm_cdf(-d1)


# Vol bracket for the implied-vol solver: 0.1% to 1000% annualized.
_IV_LO, _IV_HI = 0.001, 10.0


def implied_vol_from_price(option_type, price, S, K, T, r, q=0.0, american=True,
                           tol=1e-6, max_iter=100):
    """Invert ``price_option`` for the volatility that reproduces ``price``.

    Bisection on [0.1%, 1000%]: option value is strictly increasing in vol, so
    the bracket is safe and convergence is guaranteed (~40 iterations for 1e-6).
    Newton is not used — vega collapses to zero deep out of the money, exactly
    where a skew curve needs the wings. Returns None when the price is outside
    the model's attainable range (below intrinsic or above the bracket's top),
    which is how crossed or stale quotes get dropped rather than fitted."""
    try:
        price, S, K, T, r = float(price), float(S), float(K), float(T), float(r)
        q = float(q or 0.0)
    except (TypeError, ValueError):
        return None
    if price <= 0 or S <= 0 or K <= 0 or T <= 0:
        return None
    lo_px = price_option(option_type, S, K, T, r, _IV_LO, q=q, american=american)
    hi_px = price_option(option_type, S, K, T, r, _IV_HI, q=q, american=american)
    if lo_px is None or hi_px is None or not (lo_px <= price <= hi_px):
        return None
    lo, hi = _IV_LO, _IV_HI
    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        px = price_option(option_type, S, K, T, r, mid, q=q, american=american)
        if px is None:
            return None
        if abs(px - price) < tol or (hi - lo) < tol:
            return mid
        if px < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)
