#!/usr/bin/env python3
"""
05_revision_analysis.py -- additional analyses requested in the final round of
review (Reviewer 1, comments 1-4). It reuses the data preparation of common.py
and the helpers of 02_analysis.py, so every number is computed on the same
405 executions (two repaired records, six pipeline failures kept).

R1.1  Clustered structure of the observations
      * system-level analyses (5 systems = the only units that are independent
        by construction): exact sign-flip test over the 2^5 sign assignments
      * linear mixed model with a random intercept per system (and per
        system x first-model cell) for the RQ4 matched differences
      * stall recovery: stratified (system x first model) Cochran-Mantel-Haenszel
        test, per-stratum table, stratum-level permutation test
R1.2  Leave-one-system-out (LOSO) analysis of RQ1, RQ2 and RQ4
R1.3  Sensitivity of the stall / recovery analysis to the threshold
R1.4  Direct assessment of robustness to the choice of model(s): range,
      worst case and regret across the available choices, with noise-matched
      comparison (one ordering per first model) and LOSO

Outputs: ../tables/rev_*.csv and ../results/numbers_revision.json
"""
import os, sys, json, warnings
from itertools import combinations, product
import numpy as np
import pandas as pd
from scipy import stats

warnings.filterwarnings("ignore")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import load, BLOCK, MULTI, SINGLE, SEQ_TAG
import importlib
A = importlib.import_module("02_analysis")          # reuse helpers (same RNG seed)
boot_ci, signflip_p, wilcox_p, dz, holm, wide = (A.boot_ci, A.signflip_p, A.wilcox_p,
                                                  A.dz, A.holm, A.wide)
FIRST = A.FIRST
import statsmodels.formula.api as smf
from statsmodels.stats.contingency_tables import StratifiedTable

HERE = os.path.dirname(os.path.abspath(__file__))
TAB = os.path.join(HERE, "..", "tables")
RES = os.path.join(HERE, "..", "results")
R = {}


def save(df, name):
    df.to_csv(os.path.join(TAB, name), index=False)


def exact_signflip(x):
    """Exact two-sided sign-flip p over all 2^n assignments (n small)."""
    x = np.asarray(x, float); n = len(x); obs = abs(x.mean())
    cnt = 0
    for s in product([-1, 1], repeat=n):
        if abs((np.array(s) * x).mean()) >= obs - 1e-12:
            cnt += 1
    return cnt / 2 ** n


def matched_block(e):
    """Matched multi - single differences in C3 per block, per first model + pooled."""
    w = wide(e, "C3"); out = {}
    for f, (mu, si) in FIRST.items():
        out[f] = w[mu].mean(axis=1) - w[si]
    out["pooled"] = pd.concat([out[f] for f in FIRST], axis=1).mean(axis=1)
    return out


# ------------------------------------------------------------------ R1.1
def clustered(e):
    m = e[e.arm == "multi"]
    # RQ1 at the system level
    sysm = m.groupby("project").agg(T0=("T0", "mean"), C1=("C1", "mean"), C3=("C3", "mean"))
    g = sysm.C3 - sysm.T0; inc = sysm.C3 - sysm.C1
    R["sys_rq1"] = dict(gain=g.mean(), gain_min=g.min(), gain_p=exact_signflip(g), gain_pos=int((g > 0).sum()),
                        inc=inc.mean(), inc_min=inc.min(), inc_p=exact_signflip(inc), inc_pos=int((inc > 0).sum()))
    # RQ4 at the system level
    rows = []
    for pr in sorted(e.project.unique()):
        d = matched_block(e[e.project == pr])
        rows.append(dict(project=pr, **{f: d[f].mean() for f in list(FIRST) + ["pooled"]}))
    ts = pd.DataFrame(rows); save(ts, "rev_rq4_system_level.csv")
    R["sys_rq4"] = dict(mean=ts.pooled.mean(), p_exact=exact_signflip(ts.pooled),
                        positive=int((ts.pooled > 0.05).sum()), negative=int((ts.pooled < -0.05).sum()),
                        values=ts.set_index("project").pooled.round(2).to_dict())
    # 15 cells (system x first model), exact sign-flip over 2^15
    cells = ts.melt(id_vars="project", value_vars=list(FIRST), var_name="first", value_name="d")
    R["cell_rq4"] = dict(mean=cells.d.mean(), p_exact=exact_signflip(cells.d.values))
    # Mixed model: block-level matched differences, random intercept per system
    rows = []
    for f, (mu, si) in FIRST.items():
        d = matched_block(e)[f].reset_index().rename(columns={0: "d"})
        d["first"] = f; rows.append(d)
    D = pd.concat(rows).reset_index(drop=True); D["cell"] = D.project + ":" + D["first"]
    out = {}
    for nm, formula, grp, vc in [("sys", "d ~ 1", "project", None),
                                 ("sys_cell", "d ~ 1", "project", {"cell": "0 + C(cell)"})]:
        md = smf.mixedlm(formula, D, groups=D[grp], vc_formula=vc).fit(reml=True)
        ci = md.conf_int().loc["Intercept"].tolist()
        out[nm] = dict(est=float(md.params["Intercept"]), ci=[float(ci[0]), float(ci[1])],
                       p=float(md.pvalues["Intercept"]))
    R["lmm_rq4"] = out
    # Stall recovery accounting for clustering
    st = stall_table(e, 1.0)
    R["stall_strata"] = st.to_dict(orient="records"); save(st, "rev_stall_strata.csv")
    R["stall_cmh"] = cmh(st)
    R["stall_strata_perm"] = stratum_perm(st)


def stall_table(e, tau, rec_tau=None, data=None):
    rec_tau = tau if rec_tau is None else rec_tau
    x = e.assign(stall=e.gain_T0C1 < tau, rec=e.gain_C1C3 >= rec_tau)
    x = x[x.stall]
    t = (x.groupby(["project", "model_1", "arm"]).rec.agg(["sum", "count"]).unstack("arm"))
    t.columns = [f"{a}_{b}" for a, b in t.columns]
    t = t.fillna(0).astype(int).reset_index()
    for c in ["sum_multi", "count_multi", "sum_single", "count_single"]:
        if c not in t: t[c] = 0
    t = t.rename(columns={"sum_multi": "rec_multi", "count_multi": "n_multi",
                          "sum_single": "rec_single", "count_single": "n_single"})
    return t[["project", "model_1", "rec_multi", "n_multi", "rec_single", "n_single"]]


def cmh(st):
    inf = st[(st.n_multi > 0) & (st.n_single > 0)]
    tabs = [np.array([[r.rec_multi, r.n_multi - r.rec_multi],
                      [r.rec_single, r.n_single - r.rec_single]], float) for r in inf.itertuples()]
    if not tabs:
        return dict(n_strata=0)
    S = StratifiedTable(tabs)
    tst = S.test_null_odds(correction=True)
    return dict(n_strata=len(tabs), or_mh=float(S.oddsratio_pooled), p=float(tst.pvalue),
                strata=[f"{r.project}:{r.model_1}" for r in inf.itertuples()])


def stratum_perm(st):
    """Stratum-level analysis: risk difference per informative stratum, exact sign-flip."""
    inf = st[(st.n_multi > 0) & (st.n_single > 0)]
    rd = (inf.rec_multi / inf.n_multi - inf.rec_single / inf.n_single).values
    return dict(rd=[round(float(v), 3) for v in rd], mean_rd=float(rd.mean()) if len(rd) else None,
                p_exact=exact_signflip(rd) if len(rd) else None,
                positive=int((rd > 0).sum()), negative=int((rd < 0).sum()), zero=int((rd == 0).sum()))


def fisher(e, tau):
    x = e.assign(stall=e.gain_T0C1 < tau, rec=e.gain_C1C3 >= tau)
    x = x[x.stall]; r = x.groupby("arm").rec.agg(["sum", "count"])
    if not {"multi", "single"} <= set(r.index):
        return dict(multi=None, single=None, p=None)
    tab = [[r.loc["multi", "sum"], r.loc["multi", "count"] - r.loc["multi", "sum"]],
           [r.loc["single", "sum"], r.loc["single", "count"] - r.loc["single", "sum"]]]
    o, p = stats.fisher_exact(tab)
    return dict(multi=[int(r.loc["multi", "sum"]), int(r.loc["multi", "count"])],
                single=[int(r.loc["single", "sum"]), int(r.loc["single", "count"])],
                odds=float(o), p=float(p))


# ------------------------------------------------------------------ R1.4
def robustness(e):
    """Sensitivity of final coverage to the choice of model(s), per design."""
    def cfg_mean(sub):
        return sub.groupby("sequence").C3.mean()
    out = {}
    g = cfg_mean(e)
    single = g[SINGLE]
    # noise-matched multi: one ordering per first model (2^3 = 8 selections)
    sel = list(product(*[FIRST[f][0] for f in FIRST]))
    ranges = [g[list(s)].max() - g[list(s)].min() for s in sel]
    worst = [g[list(s)].min() for s in sel]
    out["single_range"] = float(single.max() - single.min()); out["single_worst"] = float(single.min())
    out["multi_range_mean"] = float(np.mean(ranges)); out["multi_range_max"] = float(np.max(ranges))
    out["multi_worst_mean"] = float(np.mean(worst)); out["multi_worst_min"] = float(np.min(worst))
    out["multi6_range"] = float(g[MULTI].max() - g[MULTI].min()); out["multi6_worst"] = float(g[MULTI].min())
    # per-system regret: best of the 9 configurations minus the worst choice in each design
    rg = []
    for pr, sub in e.groupby("project"):
        gp = cfg_mean(sub); best = gp.max()
        rg.append(dict(project=pr, best=best, single_worst=gp[SINGLE].min(),
                       multi_worst=gp[MULTI].min(),
                       regret_single=best - gp[SINGLE].min(), regret_multi=best - gp[MULTI].min(),
                       range_single=gp[SINGLE].max() - gp[SINGLE].min(),
                       range_multi6=gp[MULTI].max() - gp[MULTI].min()))
    rg = pd.DataFrame(rg)
    out["per_system"] = rg
    # block bootstrap of the difference in ranges (single - noise-matched multi)
    w = wide(e, "C3")
    blocks = w.index.to_numpy()
    rng = np.random.default_rng(20261223)
    diffs = []
    W = w.to_numpy(); cols = list(w.columns)
    idx_s = [cols.index(c) for c in SINGLE]; idx_sel = [[cols.index(c) for c in s] for s in sel]
    for _ in range(10_000):
        b = rng.integers(0, len(W), len(W)); mu = W[b].mean(axis=0)
        rs = mu[idx_s].max() - mu[idx_s].min()
        rm = np.mean([mu[i].max() - mu[i].min() for i in idx_sel])
        diffs.append(rs - rm)
    out["range_diff"] = float(out["single_range"] - out["multi_range_mean"])
    out["range_diff_ci"] = [float(np.percentile(diffs, 2.5)), float(np.percentile(diffs, 97.5))]
    # cluster (system) bootstrap of the same quantity: resample systems
    prs = sorted(e.project.unique()); cd = []
    per_sys_cfg = {pr: e[e.project == pr].groupby("sequence").C3.mean() for pr in prs}
    for _ in range(10_000):
        pick = rng.choice(prs, len(prs))
        mu = pd.concat([per_sys_cfg[p] for p in pick], axis=1).mean(axis=1)
        rs = mu[SINGLE].max() - mu[SINGLE].min()
        rm = np.mean([mu[list(s)].max() - mu[list(s)].min() for s in sel])
        cd.append(rs - rm)
    out["range_diff_ci_cluster"] = [float(np.percentile(cd, 2.5)), float(np.percentile(cd, 97.5))]
    out["range_diff_cluster_le0"] = float(np.mean(np.array(cd) <= 0))
    return out


# ------------------------------------------------------------------ R1.2
def loso(e):
    rows = []
    for out_pr in [None] + sorted(e.project.unique()):
        sub = e if out_pr is None else e[e.project != out_pr]
        m = sub[sub.arm == "multi"]
        r = dict(excluded=out_pr or "none")
        d = m.C3 - m.T0; r["rq1_gain"] = d.mean(); r["rq1_gain_p"] = wilcox_p(d)
        d = m.C3 - m.C1; lo, hi = boot_ci(d)
        r["rq1_inc"] = d.mean(); r["rq1_inc_lo"] = lo; r["rq1_inc_hi"] = hi; r["rq1_inc_p"] = wilcox_p(d)
        sm = sub[sub.arm == "multi"]
        pos1 = (sm.C1 - sm.T0).mean() / (sm.C3 - sm.T0).mean() * 100; r["rq1_share_pos1"] = pos1
        w = wide(m, "C3", MULTI)
        r["rq2_friedman_p"] = stats.friedmanchisquare(*[w[c] for c in MULTI]).pvalue
        gm = m.groupby("sequence").C3.mean(); r["rq2_spread"] = gm.max() - gm.min()
        mg = []
        for a, b in combinations(MULTI, 2):
            lo, hi = boot_ci(w[a] - w[b], 0.90); mg.append(max(abs(lo), abs(hi)))
        mg = np.array(mg); r["rq2_equiv1"] = int((mg < 1).sum()); r["rq2_equiv2"] = int((mg < 2).sum())
        D = matched_block(sub)
        pv = []
        for f in FIRST:
            r[f"rq4_{f}"] = D[f].mean(); pv.append(signflip_p(D[f]))
        for f, p in zip(FIRST, holm(pv)):
            r[f"rq4_{f}_pholm"] = p
        lo, hi = boot_ci(D["pooled"])
        r["rq4_pooled"] = D["pooled"].mean(); r["rq4_lo"] = lo; r["rq4_hi"] = hi
        r["rq4_p_signflip"] = signflip_p(D["pooled"]); r["rq4_p_wilcoxon"] = wilcox_p(D["pooled"])
        # best single model and its comparison with the six orderings
        ws = wide(sub, "C3"); gs = ws[SINGLE].mean(); best = gs.idxmax()
        r["best_single"] = SEQ_TAG[best]; r["best_single_C3"] = gs.max()
        ps = [signflip_p(ws[sq] - ws[best]) for sq in MULTI]
        r["best_single_min_pholm"] = float(min(holm(ps)))
        r["single_friedman_p"] = stats.friedmanchisquare(*[ws[c] for c in SINGLE]).pvalue
        r["single_spread"] = gs.max() - gs.min()
        sel = list(product(*[FIRST[f][0] for f in FIRST]))
        gall = sub.groupby("sequence").C3.mean()
        r["multi_matched_spread"] = float(np.mean([gall[list(s)].max() - gall[list(s)].min() for s in sel]))
        fz = fisher(sub, 1.0)
        r["stall_multi"] = f"{fz['multi'][0]}/{fz['multi'][1]}" if fz["multi"] else "-"
        r["stall_single"] = f"{fz['single'][0]}/{fz['single'][1]}" if fz["single"] else "-"
        r["stall_fisher_p"] = fz["p"]
        c = cmh(stall_table(sub, 1.0)); r["stall_cmh_p"] = c.get("p"); r["stall_cmh_or"] = c.get("or_mh")
        rows.append(r)
    t = pd.DataFrame(rows); save(t, "rev_loso.csv"); return t


# ------------------------------------------------------------------ R1.3
def thresholds(e):
    rows = []
    ok = e[~e.pipeline_failure]
    for tau in [0.25, 0.5, 1.0, 1.5, 2.0, 3.0]:
        for nm, data in [("all", e), ("no_pf", ok)]:
            fz = fisher(data, tau); c = cmh(stall_table(data, tau)); sp = stratum_perm(stall_table(data, tau))
            spring = data[data.project == "spring-actuator-demo"]
            n_st = int((data.gain_T0C1 < tau).sum()); n_sp = int((spring.gain_T0C1 < tau).sum())
            rows.append(dict(tau=tau, data=nm,
                             multi=f"{fz['multi'][0]}/{fz['multi'][1]}",
                             single=f"{fz['single'][0]}/{fz['single'][1]}",
                             rate_multi=fz["multi"][0] / fz["multi"][1],
                             rate_single=fz["single"][0] / fz["single"][1],
                             fisher_p=fz["p"], cmh_or=c.get("or_mh"), cmh_p=c.get("p"),
                             n_strata=c.get("n_strata"), strata_pos=sp["positive"],
                             strata_neg=sp["negative"], strata_zero=sp["zero"],
                             strata_p_exact=sp["p_exact"],
                             share_spring=n_sp / n_st if n_st else np.nan))
    t = pd.DataFrame(rows); save(t, "rev_stall_thresholds.csv"); return t


def noise_floor(e):
    """Replicate noise of the quantities on which the 1-pp threshold acts."""
    sd_c3 = e.groupby(["sequence", "project"]).C3.std(ddof=1)
    sd_g1 = e.groupby(["sequence", "project"]).gain_T0C1.std(ddof=1)
    # distribution of later-stage increments: how many fall in (0, 1)?
    inc = e.gain_C1C3
    return dict(median_sd_C3=float(sd_c3.median()), median_sd_gain1=float(sd_g1.median()),
                share_inc_between_0_1=float(((inc > 1e-9) & (inc < 1)).mean()),
                share_inc_zero=float((inc <= 1e-9).mean()),
                share_g1_lt1=float((e.gain_T0C1 < 1).mean()),
                g1_values_lt3=sorted(e.gain_T0C1[e.gain_T0C1 < 3].round(2).tolist()))


def main():
    e, s = load()
    clustered(e)
    R["loso"] = loso(e).round(4).to_dict(orient="records")
    R["thresholds"] = thresholds(e).round(4).to_dict(orient="records")
    rb = robustness(e)
    save(rb.pop("per_system").round(3), "rev_robustness_per_system.csv"); R["robustness"] = rb
    R["noise_floor"] = noise_floor(e)
    # robustness without spring-actuator-demo (where the concentration lies)
    R["robustness_no_spring"] = {k: v for k, v in robustness(e[e.project != "spring-actuator-demo"]).items()
                                 if k != "per_system"}

    def clean(o):
        if isinstance(o, dict): return {k: clean(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)): return [clean(v) for v in o]
        if isinstance(o, (np.floating, np.integer)): return o.item()
        if isinstance(o, pd.DataFrame): return clean(o.to_dict(orient="records"))
        return o
    with open(os.path.join(RES, "numbers_revision.json"), "w") as f:
        json.dump(clean(R), f, indent=1, default=str)
    print(json.dumps(clean({k: v for k, v in R.items() if k not in ("loso", "thresholds")}), indent=1, default=str))


if __name__ == "__main__":
    main()
