"""Calendar-aligned contrasts. Each pair is exact, no filling. Newey-West on the full calendar."""

import math
from datetime import date, timedelta

import numpy as np


def shift(x, d):
    if not d:
        return x
    a = np.full(len(x), np.nan)
    if d > 0:
        a[:-d] = x[d:]
    else:
        a[-d:] = x[:d]
    return a


def group(a, low, high):
    return np.where(a < low, 0.0, np.where(a >= high, 1.0, np.nan))


def ranks(a):
    _, i, c = np.unique(a, return_inverse=True, return_counts=True)
    return (np.cumsum(c) - c / 2)[i]


class Data:
    def __init__(self, days):
        start = date.fromisoformat(min(days))
        end = date.fromisoformat(max(days))
        self.dates = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        self.n = len(self.dates)
        self.dow = np.array([d.weekday() for d in self.dates])
        self.month = np.array([d.year * 12 + d.month for d in self.dates])
        self.t = np.arange(self.n)
        self.x = {
            k: np.array([days.get(str(d), {}).get(k, np.nan) for d in self.dates], float)
            for k in set().union(*days.values())
        }
        metrics = (
            "steps hrv sleep bed up vig wake rest kcal sport tennis bike load "
            "ghrv gsleep google_sport"
        )
        for key in metrics.split():
            self.x.setdefault(key, np.full(self.n, np.nan))

    def val(self, k):
        if isinstance(k, str):
            return self.x[k]
        if isinstance(k, tuple):
            return shift(self.x[k[0]], k[1])
        return k

    def calc(self, x, y, d=0, z=(), where=True, fe=True):
        a = self.val(x)
        b = shift(self.val(y), d)
        zz = [self.val(k) for k in z]
        ok = np.isfinite(a) & np.isfinite(b) & where
        for u in zz:
            ok &= np.isfinite(u)
        i = self.t[ok]
        a = a[ok]
        b = b[ok]
        n = len(i)
        if n < 12 or np.ptp(a) < 1e-9 or np.ptp(b) < 1.0e-9:
            return None
        other = [np.ones(n)]
        if fe:
            for field in (self.month[ok], self.dow[ok]):
                other.extend((field == g).astype(float) for g in np.unique(field)[1:])
        other.extend(u[ok] for u in zz)
        Z = np.column_stack(other)
        xy = np.column_stack([a, b])
        beta, _, rank, _ = np.linalg.lstsq(Z, xy, rcond=1.0e-10)
        u, v = (xy - Z @ beta).T
        if n <= rank + 4 or u @ u < 1.0e-7 or v @ v < 1.0e-7:
            return None
        slope = (u @ v) / (u @ u)
        score = np.zeros(self.n)
        score[i] = u * (v - u * slope) / (u @ u)
        var = score @ score + 2 * sum((1 - j / 8) * (score[j:] @ score[:-j]) for j in range(1, 8))
        se = math.sqrt(max(0.0, var) * n / (n - rank - 1))
        res = dict(
            n=n,
            b=float(slope),
            lo=float(slope - 1.96 * se),
            hi=float(slope + 1.96 * se),
            rho=float(np.corrcoef(ranks(a), ranks(b))[0, 1]),
            partial=float(np.corrcoef(u, v)[0, 1]),
        )
        if set(a) == {0.0, 1.0}:
            for g in [0, 1]:
                sub = b[a == g]
                res[str(g)] = (len(sub), float(np.mean(sub)), float(np.median(sub)))
        return res
