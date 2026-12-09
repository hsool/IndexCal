"""Independent transcription of report v6 section 6, used only for comparison."""
import numpy as np
import pandas as pd
from scipy.optimize import curve_fit


def autocatalytic_4pl(t, Bottom, AR, RSF, K):
    z = np.clip(-K * (AR + RSF) * t, -500, 500)
    return Bottom + (AR + RSF) / (1.0 + (AR / RSF) * np.exp(z))


def preprocess(df):
    df = df.copy()
    df['dt'] = pd.to_datetime(df['DATE'] + ' ' + df['TIME'])
    df['t_sec'] = (df['dt'] - df['dt'].iloc[0]).dt.total_seconds()
    df = df[df['TEST'] > 0].reset_index(drop=True)

    def clean_cut(col):
        s = df[col].values.astype(float)
        t = df['t_sec'].values.astype(float)
        mask = np.concatenate(([True], s[1:] != s[:-1]))
        s_d, t_d = s[mask], t[mask]
        max_i = np.argmax(s_d)
        peak_ok = (max_i < len(s_d) - 2) or (
            len(s_d) > 5 and (s_d[-1] - s_d[-3]) / max(s_d.max(), 1) < 0.005
        )
        return t_d[:max_i + 1] - t_d[0], s_d[:max_i + 1], peak_ok

    return (*clean_cut('TEST'), *clean_cut('RET'))


def fit(t, y):
    y_norm = y / y.max()
    bounds = ([0.0, 0.1, 1e-5, 0.001], [0.5, 1.5, 0.5, 0.2])
    popt, _ = curve_fit(autocatalytic_4pl, t, y_norm,
                        p0=[0.04, 0.96, 0.006, 0.03], bounds=bounds, maxfev=30000)
    y_pred = autocatalytic_4pl(t, *popt)
    r2 = 1.0 - np.sum((y_norm - y_pred) ** 2) / np.sum((y_norm - np.mean(y_norm)) ** 2)
    nrsf = popt[2] / (popt[1] + popt[2])
    return dict(zip(('Bottom', 'AR', 'RSF', 'K', 'NormRSF', 'R2'), map(float, [*popt, nrsf, r2])))


def analyze(df, alpha):
    tt, yt, pt, tr, yr, pr = preprocess(df)
    yt_mm = (yt - yt[0]) / (yt.max() - yt[0])
    yr_mm = (yr - yr[0]) / (yr.max() - yr[0])
    t50_t = float(np.interp(0.5, yt_mm, tt))
    t50_r = float(np.interp(0.5, yr_mm, tr))
    raw_dt50 = t50_r - t50_t
    net_dt50 = t50_r - alpha * t50_t
    grid = np.linspace(0, min(tt[-1], tr[-1]), 500)
    # np.trapz was removed in NumPy 2.4; trapezoid implements the same rule.
    raw_dauc = float(np.trapezoid(np.interp(grid, tt, yt_mm), grid) - np.trapezoid(np.interp(grid, tr, yr_mm), grid))
    grid_c = np.linspace(0, min(tt[-1] * alpha, tr[-1]), 500)
    net_dauc = float(np.trapezoid(np.interp(grid_c, tt * alpha, yt_mm), grid_c) - np.trapezoid(np.interp(grid_c, tr, yr_mm), grid_c))
    p_ref, p_test = fit(tr, yr), fit(tt, yt)
    kr, kt = p_ref['K'], p_test['K']
    nr, nt = p_ref['NormRSF'], p_test['NormRSF']
    return dict(index_original=((nt - nr) * 1000.0 + 5.0) / 5.0,
                index_t50=(nr * 1000.0 * (np.exp(kr * net_dt50) - 1.0) + 5.0) / 5.0,
                index_auc=(nr * 1000.0 * (np.exp(kr * net_dauc) - 1.0) + 5.0) / 5.0,
                t50_test=t50_t, t50_ref=t50_r, raw_delta_t50=raw_dt50,
                net_delta_t50=net_dt50, raw_delta_auc=raw_dauc, net_delta_auc=net_dauc,
                fit_test=p_test, fit_ref=p_ref, peak_test=bool(pt), peak_ref=bool(pr),
                k_diff_percent=(kt / kr - 1.0) * 100.0, min_r2=min(p_test['R2'], p_ref['R2']))
