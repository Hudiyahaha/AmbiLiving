"""Recent routine-deviation methods, re-implemented as baselines on our injected days (E25).

Our routine model (``har.anomaly.RoutineModel``) is compared with three published
routine-deviation approaches, run on exactly the same day copies, activity streams and
alert budgets as E14/E20:

``cejudo``  Cejudo et al., Med Biol Eng Comput 63:1821-1835 (2025). Each day becomes a
            vector of the share of the day spent in every activity. A recurrent network
            with attention predicts tomorrow's vector from the last 14 days. A day is
            anomalous if its prediction error (MAE) is high AND at least one activity lies
            outside its Tukey range (Q1 - 1.5 IQR, Q3 + 1.5 IQR).
``aman``    Aman et al., Sensors 26(14):4463 (2026). No activity recognition: each sensor
            is assigned to an area of the home, a GRU predicts each area's daily event count
            from the last 7 days, and a day is flagged when the forecast error is unusually
            large (the paper uses the 95th percentile; here the threshold follows the same
            alert budget as every other method).
``shahid``  Shahid et al., JMIR Aging 5(2):e28260 (2022). Per activity and time block, the
            usual duration is mean +- k standard deviations of this person's history;
            a duration outside the band, or a usual activity that is absent, is flagged.

Where a paper leaves a detail open we state our choice in the code (zones, window,
optimiser). These are faithful re-implementations of the described methods, not the
authors' code, which none of the papers release.

Protocol (same days for every method):
* The forecasting methods (cejudo, aman) are trained on the training days (first 60 %),
  scored on the observation days to set the threshold, and tested on the monitoring days.
  They thus see more history than our routine model, which learns from the observation
  days only. This favours the baselines.
* shahid, like our model, is learned from the observation days.
* cejudo and aman judge a whole day, so they can only alert after the day ends. We report
  two detection rules: *real-time* (the E14 matching rule: an alert of the right kind
  within 30 min before to 60 min after the injected deviation) and *day-level* (any alert
  on the injected day). The day-level rule is computed for every method, including ours.

Usage (from ml/; reuses the E20 streams):

    python -m har.routine_baselines --dataset all
"""

from __future__ import annotations

import argparse
import json
import pickle
import time

import numpy as np
import pandas as pd
import torch
from torch import nn

from .anomaly import Alert, DayData, budget_threshold, match
from .anomaly_inject import TYPES
from .data import DATASETS, load_home
from .run import RESULTS_DIR
from .run_anomaly import BUDGETS, OPERATING, add_clean_stream, evaluate as evaluate_routine
from .windows import day_split

DAY = pd.Timedelta(days=1)
BLOCKS = [(0, 6), (6, 12), (12, 18), (18, 24)]  # shahid: time blocks of the day (hours)


# --------------------------------------------------------------------------- helpers

def _day_vector(eps: pd.DataFrame, day: pd.Timestamp, classes: list[str]) -> np.ndarray:
    """Share of the day (0-1) spent in each activity (cejudo's 'daily dedication')."""
    v = np.zeros(len(classes))
    idx = {c: i for i, c in enumerate(classes)}
    lo, hi = day, day + DAY
    for a, s, e in eps[["activity", "start", "end"]].itertuples(index=False):
        if a in idx:
            s, e = max(pd.Timestamp(s), lo), min(pd.Timestamp(e), hi)
            if e > s:
                v[idx[a]] += (e - s).total_seconds() / 86400
    return v


def _seq_xy(vectors: np.ndarray, w: int):
    X = np.stack([vectors[i - w:i] for i in range(w, len(vectors))])
    return X, vectors[w:]


class _Forecaster(nn.Module):
    """GRU/LSTM encoder (+ optional attention over days) -> next-day vector."""

    def __init__(self, n_in: int, hidden: int = 32, cell: str = "lstm", attention: bool = True):
        super().__init__()
        rnn = nn.LSTM if cell == "lstm" else nn.GRU
        self.rnn = rnn(n_in, hidden, batch_first=True)
        self.att = nn.Linear(hidden, 1) if attention else None
        self.out = nn.Linear(hidden, n_in)

    def forward(self, x):
        h, _ = self.rnn(x)
        if self.att is not None:
            a = torch.softmax(self.att(h).squeeze(-1), dim=1)
            z = (a.unsqueeze(-1) * h).sum(1)
        else:
            z = h[:, -1]
        return self.out(z)


def _fit_forecaster(X, Y, cell, attention, seed, epochs=300):
    torch.manual_seed(seed)
    net = _Forecaster(X.shape[-1], cell=cell, attention=attention)
    opt = torch.optim.Adam(net.parameters(), lr=1e-2)  # the paper's lr 0.1 diverged here
    Xt, Yt = torch.tensor(X, dtype=torch.float32), torch.tensor(Y, dtype=torch.float32)
    for _ in range(epochs):
        opt.zero_grad()
        loss = ((net(Xt) - Yt) ** 2).mean()
        loss.backward()
        opt.step()
    net.eval()
    return net


def _predict(net, X):
    with torch.no_grad():
        return net(torch.tensor(X, dtype=torch.float32)).numpy()


# --------------------------------------------------------------------------- day-level methods

class DayForecastMethod:
    """Shared logic for cejudo and aman: history of real days -> score per test day."""

    window: int
    cell: str
    attention: bool

    def __init__(self, seed: int = 0):
        self.seed = seed

    # subclasses: vector for a real day, and for a test day
    def real_vector(self, day): ...
    def test_vector(self, d: DayData, vid: int): ...
    def score(self, pred, actual): ...

    def fit(self, train_days, obs_days):
        V = np.stack([self.real_vector(d) for d in train_days])
        self.scale = V.std(0) + 1e-6
        X, Y = _seq_xy(V / self.scale, self.window)
        self.net = _fit_forecaster(X, Y, self.cell, self.attention, self.seed)
        self.train_V = V
        # error statistics on the training days, then the calibration pool on the
        # observation days (out of sample)
        self.after_fit(train_days, obs_days)
        self.pool = [self.score(self._forecast(self._history(d)), self.real_vector(d))
                     for d in obs_days]
        return self

    def after_fit(self, train_days, obs_days):
        pass

    def _history(self, day):
        return [day - k * DAY for k in range(self.window, 0, -1)]

    def _forecast(self, days):
        H = np.stack([self.real_vector(d) for d in days]) / self.scale
        return _predict(self.net, H[None])[0] * self.scale

    def alerts(self, d: DayData, vid: int, theta: float) -> list[Alert]:
        s = self.score(self._forecast(self._history(d.day)), self.test_vector(d, vid))
        if s <= theta:
            return []
        return [Alert(d.key, "day_deviation", "", d.day + DAY, float(s), {})]


class Cejudo(DayForecastMethod):
    name, window, cell, attention = "cejudo", 14, "lstm", True

    def __init__(self, home, stream_eps, classes, seed=0):
        super().__init__(seed)
        self.home, self.classes = home, classes
        self.real = stream_eps  # day -> episodes of the real day (annotations)

    def real_vector(self, day):
        return _day_vector(self.real.get(day, pd.DataFrame(columns=["activity", "start", "end"])),
                           day, self.classes)

    def test_vector(self, d, vid):
        return _day_vector(d.eps, d.day, self.classes)

    def after_fit(self, train_days, obs_days):
        q1, q3 = np.percentile(self.train_V, [25, 75], axis=0)
        iqr = q3 - q1
        self.lo, self.hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        e = []
        for d in train_days[self.window:]:
            p = self._forecast(self._history(d))
            e.append(np.abs(p - self.real_vector(d)).mean())
        self.mu, self.sd = float(np.mean(e)), float(np.std(e) + 1e-9)

    def score(self, pred, actual):
        z = (np.abs(pred - actual).mean() - self.mu) / self.sd
        out_of_range = ((actual < self.lo) | (actual > self.hi)).any()
        return float(z) if out_of_range else -np.inf


class Aman(DayForecastMethod):
    name, window, cell, attention = "aman", 7, "gru", False

    def __init__(self, home, train_cut, variants, seed=0):
        super().__init__(seed)
        self.home = home
        # Zones: each sensor belongs to the area of the activity it fires in most often on
        # the training days (the paper groups sensors by room; CASAS gives no room labels).
        t, s = home.times, home.sensors
        seg = home.segments[home.segments["start"] < train_cut]
        votes: dict[str, dict[str, int]] = {}
        for a, lo, hi in seg[["activity", "lo", "hi"]].itertuples(index=False):
            for x in s[lo:hi]:
                votes.setdefault(x, {}).setdefault(a, 0)
                votes[x][a] += 1
        self.zone = {x: (max(v, key=v.get) if v else "other") for x, v in votes.items()}
        self.zones = sorted(set(self.zone.values()) | {"other"})
        self.zidx = {z: i for i, z in enumerate(self.zones)}
        self.vsensors = {v.vid: v.sensors for v in variants}

    def _counts(self, sensors):
        v = np.zeros(len(self.zones))
        for x in sensors:
            v[self.zidx[self.zone.get(x, "other")]] += 1
        return np.log1p(v)

    def real_vector(self, day):
        t = self.home.times
        lo = np.searchsorted(t, np.datetime64(day))
        hi = np.searchsorted(t, np.datetime64(day + DAY))
        return self._counts(self.home.sensors[lo:hi])

    def test_vector(self, d, vid):
        return self._counts(self.vsensors[vid])

    def after_fit(self, train_days, obs_days):
        r = []
        for d in train_days[self.window:]:
            r.append(self._forecast(self._history(d)) - self.real_vector(d))
        self.rsd = np.std(r, axis=0) + 1e-6

    def score(self, pred, actual):
        return float(np.max(np.abs(actual - pred) / self.rsd))


# --------------------------------------------------------------------------- shahid

class Shahid:
    """Per activity and time block: duration outside mean +- k*sd, or absence."""

    name = "shahid"

    def __init__(self, classes):
        self.classes = classes

    @staticmethod
    def _durations(d: DayData) -> dict[tuple[str, int], float]:
        out: dict[tuple[str, int], float] = {}
        for a, s, e in d.eps[["activity", "start", "end"]].itertuples(index=False):
            s, e = pd.Timestamp(s), pd.Timestamp(e)
            for b, (h0, h1) in enumerate(BLOCKS):
                lo, hi = d.day + pd.Timedelta(hours=h0), d.day + pd.Timedelta(hours=h1)
                ov = (min(e, hi) - max(s, lo)).total_seconds() / 60
                if ov > 0:
                    out[(a, b)] = out.get((a, b), 0.0) + ov
        return out

    def fit(self, days: list[DayData]):
        D = [self._durations(d) for d in days]
        keys = {k for x in D for k in x}
        self.stats = {}
        for k in keys:
            v = np.array([x.get(k, 0.0) for x in D])
            self.stats[k] = (v.mean(), max(v.std(), 1.0), (v > 0).mean())
        return self

    def candidates(self, d: DayData):
        dur = self._durations(d)
        out = []
        for (a, b), (mu, sd, p) in self.stats.items():
            if p < 0.5 and (a, b) not in dur:
                continue  # rarely present in this block: absence is not a deviation
            x = dur.get((a, b), 0.0)
            out.append((a, b, (x - mu) / sd))
        return out

    def calib_pool(self, days: list[DayData]) -> list[float]:
        pool = []
        for i, d in enumerate(days):
            m = Shahid(self.classes).fit(days[:i] + days[i + 1:])
            pool += [abs(z) for _, _, z in m.candidates(d)]
        return pool

    def alerts(self, d: DayData, theta: float) -> list[Alert]:
        out = []
        for a, b, z in self.candidates(d):
            if abs(z) > theta:
                kind = "missed" if z < 0 else "duration"
                out.append(Alert(d.key, kind, a, d.day + pd.Timedelta(hours=BLOCKS[b][1]),
                                 float(abs(z)), {}))
        return out


# --------------------------------------------------------------------------- day scores (AUC)

def routine_day_scores(ref: list[DayData], test: dict, variants) -> dict[int, float]:
    """One score per day for our routine model: the strictest alert budget (alerts per
    normal day for that check) at which the day would still raise an alert. Comparable
    with the single day score of the other methods, so AUC can be computed for all."""
    from .anomaly import RoutineModel, calibrate_routine
    model = RoutineModel().fit(ref)
    pool = {k: np.sort(v) for k, v in calibrate_routine(ref).items()}
    n = len(ref)
    out = {}
    for v in variants:
        if v.kind == "drift":
            continue
        best = 0.0
        for k, items in RoutineModel.calib_items(model.candidates(test[v.vid])).items():
            p = pool.get(k)
            if p is None or not len(p):
                continue
            scale = float(p[-1] - p[len(p) // 2]) + 1e-9
            for s in items:
                exceed = len(p) - np.searchsorted(p, s, side="left")  # pool items >= s
                x = -np.log((exceed + 1) / (n + 1))
                if exceed == 0:  # beyond every calibration score: rank by how far beyond
                    x += np.log1p((s - p[-1]) / scale)
                best = max(best, x)
        out[v.vid] = best
    return out


def auc_table(scores: dict[int, float], variants) -> dict[str, float]:
    from sklearn.metrics import roc_auc_score
    kinds = {v.vid: v.kind for v in variants}
    neg = [s for vid, s in scores.items() if kinds[vid] == "clean"]
    out = {}
    for t in TYPES:
        pos = [s for vid, s in scores.items() if kinds[vid] == t]
        if pos and neg:
            y = [1] * len(pos) + [0] * len(neg)
            x = np.nan_to_num(np.array(pos + neg, dtype=float), neginf=-1e9)
            out[t] = float(roc_auc_score(y, x))
    out["mean"] = float(np.mean([out[t] for t in TYPES if t in out]))
    return out


# --------------------------------------------------------------------------- evaluation

def _rows(method, test, variants, pool, n_ref, alerts_fn):
    rows = []
    daily = [v for v in variants if v.kind != "drift"]
    for b in BUDGETS:
        th = budget_threshold(pool, n_ref, b)
        for v in daily:
            al = alerts_fn(test[v.vid], v.vid, th)
            row = {"method": method, "budget": b, "vid": v.vid, "kind": v.kind,
                   "n_alerts": len(al), "detected_day": len(al) > 0}
            if v.kind != "clean":
                row["detected"] = match(al, v.kind, v.target, v.a_start, v.a_end) is not None
            rows.append(row)
    return rows


def summarise(r: pd.DataFrame) -> dict:
    clean = r[r["kind"] == "clean"]
    out = {"false_alerts_per_day": float(clean["n_alerts"].mean()),
           "clean_days_flagged": float(clean["detected_day"].mean()), "types": {}}
    rt, dl = [], []
    for t in TYPES:
        x = r[r["kind"] == t]
        if len(x):
            out["types"][t] = {"realtime": float(x["detected"].mean()),
                               "day_level": float(x["detected_day"].mean()), "n": len(x)}
            rt.append(out["types"][t]["realtime"])
            dl.append(out["types"][t]["day_level"])
    out["realtime"], out["day_level"] = float(np.mean(rt)), float(np.mean(dl))
    return out


def run(dataset: str, streams: list[str], seed: int):
    src = RESULTS_DIR / dataset / "anomaly-e20" / "streams.pkl"
    with open(src, "rb") as f:
        S = pickle.load(f)
    if "winc" in streams and dataset == "aruba":
        add_clean_stream(S, "auto", verbose=False)
    home = load_home(dataset)
    _, _, train_cut, test_cut = day_split(home, 0.6, 0.2)
    variants, classes = S["variants"], S["classes"]
    all_days = sorted(pd.to_datetime(home.times).normalize().unique())
    train_days = [pd.Timestamp(d) for d in all_days if d < train_cut]
    obs_days = [pd.Timestamp(d) for d in all_days if train_cut <= d < test_cut]
    gt_eps = {pd.Timestamp(day): g[["activity", "start", "end"]]
              for day, g in home.segments.groupby(home.segments["start"].dt.normalize())}

    rows, aucs = [], {}
    daily = [v for v in variants if v.kind != "drift"]
    for stream in streams:
        if stream not in S["streams"]:
            continue
        ref, test = S["streams"][stream]
        n_ref = len(ref)
        t0 = time.time()
        aucs[f"{stream}/routine"] = auc_table(routine_day_scores(ref, test, variants), variants)
        sh0 = Shahid(classes).fit(ref)
        aucs[f"{stream}/shahid"] = auc_table(
            {v.vid: max([abs(z) for *_, z in sh0.candidates(test[v.vid])] or [0.0])
             for v in daily}, variants)
        if stream == "gt":
            for m in (Cejudo(home, gt_eps, classes, seed), Aman(home, train_cut, variants, seed)):
                m.fit(train_days, obs_days)
                aucs[f"{stream}/{m.name}"] = auc_table(
                    {v.vid: m.score(m._forecast(m._history(v.day)), m.test_vector(test[v.vid], v.vid))
                     for v in daily}, variants)
        r = pd.DataFrame(evaluate_routine(ref, test, variants, classes, "routine", seed)[0])
        r = r[r["kind"].isin(TYPES + ["clean"])].copy()
        r["detected_day"] = r["n_alerts"] > 0
        r["method"], r["stream"] = "routine", stream
        rows.append(r)
        sh = Shahid(classes).fit(ref)
        r = pd.DataFrame(_rows("shahid", test, variants, sh.calib_pool(ref), n_ref,
                               lambda d, vid, th: sh.alerts(d, th)))
        r["stream"] = stream
        rows.append(r)
        if stream == "gt":  # forecasting methods need the real days before monitoring
            for m in (Cejudo(home, gt_eps, classes, seed), Aman(home, train_cut, variants, seed)):
                m.fit(train_days, obs_days)
                r = pd.DataFrame(_rows(m.name, test, variants, m.pool, len(obs_days),
                                       lambda d, vid, th, m=m: m.alerts(d, vid, th)))
                r["stream"] = stream
                rows.append(r)
        print(f"  [{dataset}] {stream} done ({time.time() - t0:.0f}s)")
    rows = pd.concat(rows, ignore_index=True)
    out_dir = RESULTS_DIR / dataset / "anomaly-baselines"
    out_dir.mkdir(parents=True, exist_ok=True)
    sweep, summary = [], {}
    for (stream, method, b), r in rows.groupby(["stream", "method", "budget"]):
        s = summarise(r)
        sweep.append({"stream": stream, "method": method, "budget": b,
                      "false_alerts_per_day": s["false_alerts_per_day"],
                      "clean_days_flagged": s["clean_days_flagged"],
                      "realtime": s["realtime"], "day_level": s["day_level"]}
                     | {f"day_{t}": s["types"][t]["day_level"] for t in s["types"]}
                     | {f"rt_{t}": s["types"][t]["realtime"] for t in s["types"]})
        if b == OPERATING:
            summary[f"{stream}/{method}"] = s
    pd.DataFrame(sweep).to_csv(out_dir / "sweep.csv", index=False)
    (out_dir / "summary.json").write_text(json.dumps({"operating_point": summary, "auc": aucs},
                                                     indent=2))
    for k, a in aucs.items():
        print(f"  AUC {k:<16} mean {a['mean']:.2f}  "
              + "  ".join(f"{t[:6]} {a[t]:.2f}" for t in TYPES if t in a))
    for k, s in summary.items():
        print(f"  {k:<16} real-time {s['realtime']:.2f}  day-level {s['day_level']:.2f}  "
              f"clean days flagged {s['clean_days_flagged']:.2f}  "
              f"false alerts/day {s['false_alerts_per_day']:.2f}")
    print(f"  -> {out_dir}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dataset", default="all", choices=[*DATASETS, "all"])
    p.add_argument("--streams", nargs="+", default=["gt", "win", "winc"])
    p.add_argument("--seed", type=int, default=0)
    a = p.parse_args(argv)
    for ds in (list(DATASETS) if a.dataset == "all" else [a.dataset]):
        run(ds, a.streams, a.seed)


if __name__ == "__main__":
    main()
