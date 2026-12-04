"""Evaluate the frozen classifier and archived pressure recommendation policy."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pandas as pd
import pickle
import numpy as np


class State:
    """Serialized estimator attributes. No sklearn or LightGBM runtime is imported."""


class ArrayBlock(State):
    pass


class ModelReader(pickle._Unpickler):
    dispatch = pickle._Unpickler.dispatch.copy()

    def find_class(self, module, name):
        if module == "joblib.numpy_pickle" and name == "NumpyArrayWrapper":
            return ArrayBlock
        if module.startswith(("sklearn.", "lightgbm.", "step", "focal_loss_lgbm", "train_focal_", "__main__")):
            return State
        if (module, name) in {("numpy", "ndarray"), ("numpy", "dtype"), ("numpy", "float64"),
                              ("numpy.core.multiarray", "_reconstruct"), ("numpy._core.multiarray", "_reconstruct"),
                              ("collections", "OrderedDict"), ("collections", "defaultdict"), ("builtins", "list"), ("builtins", "slice")}:
            return super().find_class(module.replace("numpy._core", "numpy.core"), name)
        raise ValueError(f"Unexpected model class {module}.{name}")

    def load_build(self):
        super().load_build()
        block = self.stack[-1]
        if isinstance(block, ArrayBlock):
            if block.dtype.hasobject:
                array = ModelReader(self.stream).load()
            else:
                if getattr(block, "numpy_array_alignment_bytes", None):
                    padding = self.stream.read(1)[0]
                    self.stream.read(padding)
                size = int(np.prod(block.shape)) * block.dtype.itemsize
                array = np.frombuffer(self.stream.read(size), dtype=block.dtype).reshape(block.shape, order=block.order)
            self.stack[-1] = array

    dispatch[pickle.BUILD[0]] = load_build

    def __init__(self, stream):
        super().__init__(stream)
        self.stream = stream



COARSE_STEP = 0.05
FINE_STEP = 0.005
FINE_HALF_WINDOW = 3.0

# 收益项
W_REWARD_P0 = 1.0
W_REWARD_P1 = 0.15

# 风险项
W_RISK_NEG1 = 4.5
W_RISK_P2 = 8.0

# 软惩罚
SOFT_LIMIT_NEG1 = 0.03
SOFT_LIMIT_P2 = 0.05
SOFT_SCALE_NEG1 = 30.0
SOFT_SCALE_P2 = 40.0

# 如果模型文件里没有业务阈值，则用这里的默认值
DEFAULT_T_NEG1 = 0.27
DEFAULT_T_2 = 0.17

# 安全候选内「稳定窗口」：围绕 final_score_smooth 最高点，取平滑分不低于
# (max - STABLE_SCORE_SMOOTH_TOL) 的连续压力段；若过宽再对称裁剪到 MAX_STABLE_WINDOW_KG。
STABLE_SCORE_SMOOTH_TOL = 0.025
MAX_STABLE_WINDOW_KG = 0.40

# 安全推荐区间最小宽度：窄于此视为无稳定可操作窗口，与「无安全区间」同样走人工复核。
MIN_SAFE_RECOMMEND_INTERVAL_WIDTH = 0.05

# 数据质量门控
ENABLE_INPUT_QUALITY_CHECK = True
MAX_MISSING_RATE = 0.50


# 关键字段合理范围，可按你的真实工艺再调整

RANGE_RULES = {
    "电路端铟柱高度(μm)": (0.5, 15.0),
    "芯片端铟柱高度(μm)": (0.5, 15.0),
    "铟柱上底(CD)": (0.1, 30.0),
    "铟柱下底(CD)": (0.1, 60.0),
}

def normalize_col_name(k) -> str:
    return str(k).replace("（", "(").replace("）", ")").strip()

def _to_num(v):
    return pd.to_numeric(pd.Series([v]), errors="coerce").iloc[0]

def _first_non_null(d: dict, keys, default=np.nan):
    for k in keys:
        nk = normalize_col_name(k)
        if nk in d and pd.notna(d[nk]):
            return d[nk]
        if k in d and pd.notna(d[k]):
            return d[k]
    return default

def parse_position(chip_id) -> str:
    """
    简单从芯片号中解析位置。
    如果你原来有更复杂的 parse_position，可替换此函数。
    """
    if chip_id is None or pd.isna(chip_id):
        return "UNK"

    s = str(chip_id)

    m = re.search(r"([A-Za-z]\d+|\d+[A-Za-z])", s)
    if m:
        return m.group(1)

    return "UNK"

def _extract_env_features(data: dict) -> tuple[float, float]:
    src = _first_non_null(data, ["设备温度", "设备环境", "Environment"], default=None)
    if src is None or pd.isna(src):
        return np.nan, np.nan

    s = str(src)

    vac = pd.Series([s]).str.extract(r"真空度[^\d-]*(-?\d+(?:\.\d+)?)")[0]
    temp = pd.Series([s]).str.extract(r"T\D*(-?\d+(?:\.\d+)?)")[0]

    return _to_num(vac.iloc[0]), _to_num(temp.iloc[0])

# ============================================================
# 特征工程
# ============================================================

def _apply_extra_non_pressure_features(x: dict) -> None:
    """
    补充非压力派生特征。
    如果你 step03 里还有更多 add_extra_features，建议继续补到这里。
    """

    # 铟柱总高度
    if "铟柱总高度(μm)" not in x or pd.isna(x.get("铟柱总高度(μm)")):
        c_h = _to_num(_first_non_null(x, ["电路端铟柱高度(μm)", "电路端铟柱高度"]))
        ch_h = _to_num(_first_non_null(x, ["芯片端铟柱高度(μm)", "芯片端铟柱高度"]))
        x["铟柱总高度(μm)"] = c_h + ch_h if pd.notna(c_h) and pd.notna(ch_h) else np.nan

    # 电路端高度 range，兼容 1~5
    if "Calc_Circuit_Range" not in x or pd.isna(x.get("Calc_Circuit_Range")):
        pts = []
        for i in [1, 2, 3, 4, 5]:
            pts.append(_to_num(_first_non_null(x, [f"电路铟柱高度{i}", f"电路铟柱高度_{i}"])))
        pts = [v for v in pts if pd.notna(v)]
        x["Calc_Circuit_Range"] = max(pts) - min(pts) if len(pts) >= 2 else np.nan

    # 芯片端高度 range
    if "Calc_Chip_Range" not in x or pd.isna(x.get("Calc_Chip_Range")):
        pts = []
        for i in [1, 2, 3, 4, 5]:
            pts.append(_to_num(_first_non_null(x, [f"芯片铟柱高度{i}", f"芯片铟柱高度_{i}"])))
        pts = [v for v in pts if pd.notna(v)]
        x["Calc_Chip_Range"] = max(pts) - min(pts) if len(pts) >= 2 else np.nan

    # 激光 range
    if "Laser_Circuit_Range" not in x or pd.isna(x.get("Laser_Circuit_Range")):
        pts = []
        for i in [1, 2, 3, 4]:
            pts.append(_to_num(_first_non_null(x, [f"电路激光数据{i}", f"电路激光数据_{i}"])))
        pts = [v for v in pts if pd.notna(v)]
        x["Laser_Circuit_Range"] = max(pts) - min(pts) if len(pts) >= 2 else np.nan

    if "Laser_Chip_Range" not in x or pd.isna(x.get("Laser_Chip_Range")):
        pts = []
        for i in [1, 2, 3, 4]:
            pts.append(_to_num(_first_non_null(x, [f"芯片激光数据{i}", f"芯片激光数据_{i}"])))
        pts = [v for v in pts if pd.notna(v)]
        x["Laser_Chip_Range"] = max(pts) - min(pts) if len(pts) >= 2 else np.nan

    # CD 锥度
    upper_cd = _to_num(_first_non_null(x, ["铟柱上底(CD)", "铟柱上底"]))
    lower_cd = _to_num(_first_non_null(x, ["铟柱下底(CD)", "铟柱下底"]))

    if "Indium_Taper" not in x:
        if pd.notna(upper_cd) and pd.notna(lower_cd):
            x["Indium_Taper"] = lower_cd - upper_cd
        else:
            x["Indium_Taper"] = np.nan

    if "Indium_Taper_Ratio" not in x:
        if pd.notna(upper_cd) and pd.notna(lower_cd):
            x["Indium_Taper_Ratio"] = lower_cd / (upper_cd + 1e-6)
        else:
            x["Indium_Taper_Ratio"] = np.nan

    # 如果训练时用的是 Indium_Taper_Zscore，但当前没法还原训练均值方差，则先用 Indium_Taper 兜底
    if "Indium_Taper_Zscore" not in x or pd.isna(x.get("Indium_Taper_Zscore")):
        x["Indium_Taper_Zscore"] = x.get("Indium_Taper", np.nan)

    # 环境
    if "Vacuum_Level" not in x or pd.isna(x.get("Vacuum_Level")):
        vac, temp = _extract_env_features(x)
        x["Vacuum_Level"] = vac
        if "Equipment_Temp" not in x or pd.isna(x.get("Equipment_Temp")):
            x["Equipment_Temp"] = temp

    if "Equipment_Temp" not in x or pd.isna(x.get("Equipment_Temp")):
        vac, temp = _extract_env_features(x)
        x["Equipment_Temp"] = temp

    # 日期
    dt = pd.to_datetime(_first_non_null(x, ["倒焊日期", "Process_Date"], default=np.nan), errors="coerce")
    if "year" not in x:
        x["year"] = dt.year if pd.notna(dt) else np.nan
    if "month" not in x:
        x["month"] = dt.month if pd.notna(dt) else np.nan
    if "Time_Seq_Day" not in x:
        x["Time_Seq_Day"] = np.nan

    # 类别默认值
    x.setdefault("芯片端_类型", "未知")
    x.setdefault("电路端_类型", "未知")
    x.setdefault("芯片端_厚度(μm)", 0.0)
    x.setdefault("电路端_厚度(μm)", 0.0)
    x.setdefault("调平方式", "未知")

def _apply_interaction_features(x: dict) -> None:
    """
    压力相关交互特征。
    关键：每次扫描压力变化后都必须重新调用。
    """

    def gn(key):
        return pd.to_numeric(x.get(key, np.nan), errors="coerce")

    c_h = gn("电路端铟柱高度(μm)")
    ch_h = gn("芯片端铟柱高度(μm)")
    press = gn("倒焊压力(kg)")
    total_h = gn("铟柱总高度(μm)")
    taper = gn("Indium_Taper_Zscore")
    vac = gn("Vacuum_Level")

    if pd.notna(c_h) and pd.notna(ch_h):
        diff = float(c_h) - float(ch_h)
        x["Circuit_Chip_Height_Diff"] = diff
        x["Circuit_Chip_Height_AbsDiff"] = abs(diff)
    else:
        x["Circuit_Chip_Height_Diff"] = np.nan
        x["Circuit_Chip_Height_AbsDiff"] = np.nan

    if pd.notna(press) and pd.notna(total_h):
        ph = float(total_h)
        pr = float(press)
        x["Pressure_TotalHeight_Ratio"] = pr / (ph + 1e-6)
        x["Pressure_x_TotalHeight"] = pr * ph
    else:
        x["Pressure_TotalHeight_Ratio"] = np.nan
        x["Pressure_x_TotalHeight"] = np.nan

    if pd.notna(press) and pd.notna(taper):
        x["Pressure_x_Taper"] = float(press) * float(taper)
    else:
        x["Pressure_x_Taper"] = np.nan

    if pd.notna(press) and pd.notna(vac):
        x["Pressure_x_Vacuum"] = float(press) * float(vac)
    else:
        x["Pressure_x_Vacuum"] = np.nan

    ad = x.get("Circuit_Chip_Height_AbsDiff", np.nan)
    if pd.notna(press) and pd.notna(ad):
        x["HeightDiff_x_Pressure"] = float(ad) * float(press)
    else:
        x["HeightDiff_x_Pressure"] = np.nan

def build_features_from_json_dict(raw: dict, feature_cols: list[str]) -> dict:
    """
    将原始工艺条件补齐为模型预测需要的特征。
    """

    x = {}
    for k, v in raw.items():
        x[normalize_col_name(k)] = v

    if "芯片位置" not in x and "芯片号" in x:
        x["芯片位置"] = parse_position(x["芯片号"])
    x["芯片位置"] = x.get("芯片位置", "UNK")

    # 注意：不要默认压力为 0，扫描时会强制覆盖
    x.setdefault("倒焊压力(kg)", np.nan)

    _apply_extra_non_pressure_features(x)
    _apply_interaction_features(x)

    # 只返回模型需要的列
    out = {}
    for c in feature_cols:
        out[c] = x.get(c, np.nan)

    # 如果 feature_cols 里没有压力，但后续代码需要，也额外保留
    if "倒焊压力(kg)" not in out:
        out["倒焊压力(kg)"] = x.get("倒焊压力(kg)", np.nan)

    return out

def business_predict_encoded(
    proba_4: np.ndarray,
    t_2: float,
    t_neg1: float,
    neg1_override_margin: float = 0.0,
) -> np.ndarray:
    """
    业务阈值预测。
    输入列顺序必须是：
    P(-1), P(0), P(1), P(2)

    输出编码：
    0 -> -1
    1 -> 0
    2 -> 1
    3 -> 2
    """

    arr = np.asarray(proba_4, dtype=float)
    out = []

    for row in arr:
        p_neg1, p0, p1, p2 = row

        # 严重压连优先
        if p2 >= t_2 and p2 >= p_neg1 - neg1_override_margin:
            out.append(3)
            continue

        # 未良好压连
        if p_neg1 >= t_neg1 and p_neg1 >= p2 + neg1_override_margin:
            out.append(0)
            continue

        # 剩余按 0/1 谁大
        if p0 >= p1:
            out.append(1)
        else:
            out.append(2)

    return np.asarray(out, dtype=int)

def get_business_thresholds(business_meta: dict | None) -> tuple[float, float]:
    thr = business_meta.get("thresholds") if business_meta else None
    if thr is None:
        return DEFAULT_T_NEG1, DEFAULT_T_2

    t_neg1 = float(thr.get("t_neg1", DEFAULT_T_NEG1))
    t_2 = float(thr.get("t_2", DEFAULT_T_2))
    return t_neg1, t_2

# ============================================================
# 输入质量检查
# ============================================================

def _is_optional_sparse_column_for_quality(col: str) -> bool:
    """
    示例表（压连测试数据）中大量行整段为空的列，不应计入「缺失率」，
    否则正常稀疏行（仅填高度/调平/温度等）会超过 MAX_MISSING_RATE 被误拦。
    """
    c = normalize_col_name(col)
    for prefix in (
        "电路激光数据",
        "芯片激光数据",
        "电路铟柱高度",
        "芯片铟柱高度",
    ):
        if c.startswith(prefix):
            suf = c[len(prefix) :]
            if suf.isdigit():
                return True
    return c in {
        normalize_col_name("设备开关机状态"),
        normalize_col_name("设备报警代码"),
        normalize_col_name("倒焊机状态是否变更"),
        normalize_col_name("压连情况（-1，0，1，2）"),
    }


def check_input_quality(raw: dict) -> tuple[bool, str]:
    if not ENABLE_INPUT_QUALITY_CHECK:
        return True, "OK"

    x = {normalize_col_name(k): v for k, v in raw.items()}
    x_q = {k: v for k, v in x.items() if not _is_optional_sparse_column_for_quality(k)}
    if not x_q:
        return False, "无有效输入列（用于缺失率检查的列全部被跳过）"

    missing_rate = pd.Series(x_q).isna().mean()
    if missing_rate > MAX_MISSING_RATE:
        return False, f"输入缺失率过高: {missing_rate:.2%}"

    for col, (lo, hi) in RANGE_RULES.items():
        if col in x and pd.notna(x[col]):
            val = _to_num(x[col])
            if pd.isna(val):
                return False, f"{col} 无法转为数值: {x[col]}"
            if float(val) < lo or float(val) > hi:
                return False, f"{col} 超出合理范围: {val}, 合理范围 [{lo}, {hi}]"

    return True, "OK"

def _scan_step_guess(d: pd.DataFrame) -> float:
    pr = d["倒焊压力(kg)"].to_numpy(dtype=float)
    if pr.size < 2:
        return FINE_STEP
    du = np.diff(np.unique(pr))
    if du.size == 0:
        return FINE_STEP
    return float(np.min(du))

def extract_intervals(sorted_values, gap_tol=0.0201, ndigits=3):
    if len(sorted_values) == 0:
        return []

    vals = sorted(set(round(float(v), ndigits) for v in sorted_values))
    intervals = []

    start = prev = vals[0]

    for v in vals[1:]:
        if abs(v - prev) <= gap_tol:
            prev = v
        else:
            intervals.append((round(start, ndigits), round(prev, ndigits)))
            start = prev = v

    intervals.append((round(start, ndigits), round(prev, ndigits)))
    return intervals

def recommend_interval(
    df: pd.DataFrame,
    business_meta: dict | None = None,
):
    """
    严格推荐逻辑：

    安全候选必须满足：
    1. P(-1) < t_neg1
    2. P(2) < t_2
    3. 预测类别 in [0, 1]

    如果有安全候选：
        1) 在安全候选中取 ``final_score_smooth`` 最大的压力点 ``best_p``；
        2) 稳定窗口：全体扫描行中同时满足「安全」且
           ``final_score_smooth >= max_smooth - STABLE_SCORE_SMOOTH_TOL`` 的点，
           在压力轴上连成连续段，取 **包含 best_p 的那一段** 为原始窗口；
        3) 若该段宽度超过 ``MAX_STABLE_WINDOW_KG``，则以 ``best_p`` 为中心对称缩窄。
        4) 若最终推荐区间宽度 **严格小于** ``MIN_SAFE_RECOMMEND_INTERVAL_WIDTH``（默认 0.05 kg），
           则视为无可靠安全区间，状态改为 ``no_safe_interval_review_required``（与无安全候选相同展示）。

    如果没有安全候选：
        不给安全推荐区间，只返回 final_score_smooth 最大点，状态为人工复核。
    """

    d = df.copy().sort_values("倒焊压力(kg)").reset_index(drop=True)

    d["final_score_smooth"] = (
        d["final_score"]
        .rolling(window=3, center=True, min_periods=1)
        .mean()
    )

    t_neg1, t_2 = get_business_thresholds(business_meta)

    step_guess = _scan_step_guess(d)
    gap_tol = max(0.006, step_guess * 1.1)

    safe_mask = (
        (d["P(-1)"] < t_neg1) &
        (d["P(2)"] < t_2) &
        (d["预测类别"].isin([0, 1]))
    )

    safe_df = d[safe_mask].copy()

    if len(safe_df) > 0:
        idx = safe_df["final_score_smooth"].idxmax()
        best_row = d.loc[idx].copy()
        best_p = float(best_row["倒焊压力(kg)"])
        best_smooth = float(best_row["final_score_smooth"])

        plateau_mask = (
            safe_mask
            & (d["final_score_smooth"] >= best_smooth - STABLE_SCORE_SMOOTH_TOL)
        )
        plateau_pressures = d.loc[plateau_mask, "倒焊压力(kg)"].tolist()

        if not plateau_pressures:
            chosen = (round(best_p, 3), round(best_p, 3))
        else:
            intervals = extract_intervals(
                sorted(plateau_pressures),
                gap_tol=gap_tol,
                ndigits=3,
            )
            chosen = None
            for a, b in intervals:
                if a - 1e-9 <= best_p <= b + 1e-9:
                    chosen = (float(a), float(b))
                    break
            if chosen is None:
                seg = min(
                    intervals,
                    key=lambda ab: min(abs(best_p - ab[0]), abs(best_p - ab[1])),
                )
                chosen = (float(seg[0]), float(seg[1]))

            a, b = chosen[0], chosen[1]
            if b - a > MAX_STABLE_WINDOW_KG + 1e-12:
                half = MAX_STABLE_WINDOW_KG / 2.0
                a = max(a, best_p - half)
                b = min(b, best_p + half)
                if a > b:
                    a, b = best_p - half, best_p + half
            chosen = (round(float(a), 3), round(float(b), 3))

        width = float(chosen[1]) - float(chosen[0])
        if width < MIN_SAFE_RECOMMEND_INTERVAL_WIDTH - 1e-12:
            status = "no_safe_interval_review_required"
            chosen = (round(float(best_p), 3), round(float(best_p), 3))
            return d, best_row, chosen, status

        status = "safe_interval_found"
        return d, best_row, chosen, status

    # 没有安全候选：选择综合评分最高点，但不作为自动推荐
    idx = d["final_score_smooth"].idxmax()
    best_row = d.loc[idx].copy()
    best_p = float(best_row["倒焊压力(kg)"])

    chosen = (best_p, best_p)
    status = "no_safe_interval_review_required"

    return d, best_row, chosen, status

class Forest:
    """Each tree occupies a contiguous slice. Leaves point to themselves."""

    def __init__(self, estimator):
        model = estimator._Booster._handle
        if not model.startswith("tree\nversion=v4\nnum_class=1\nnum_tree_per_iteration=1\n"):
            raise ValueError("Expected a LightGBM v4 binary ensemble")
        nodes = []
        roots = []
        for tree in model.split("\nTree=")[1:]:
            fields = dict(line.split("=", 1) for line in tree.split("\n\n", 1)[0].splitlines() if "=" in line)
            leaves = [float(value) for value in fields["leaf_value"].split()]
            count = len(leaves) - 1
            base = len(nodes)
            roots.append(base)

            def child(raw):
                index = int(raw)
                return base + (index if index >= 0 else count + ~index)

            splits = [fields[key].split() for key in
                      ("split_feature", "threshold", "decision_type", "left_child", "right_child")]
            if any(len(values) != count for values in splits):
                raise ValueError("Incomplete decision tree")
            for feature, threshold, decision, left, right in zip(*splits):
                if int(decision) not in (0, 2):
                    raise ValueError("Unsupported non-numeric or missing-value split")
                nodes.append((int(feature), float(threshold), bool(int(decision) & 2), child(left), child(right), 0))
            for value in leaves:
                pos = len(nodes)
                nodes.append((0, 0.0, False, pos, pos, value))
        self.feature, self.threshold, self.default_left, self.left, self.right, self.value = map(np.asarray, zip(*nodes))
        self.roots = np.asarray(roots)
        if len(roots) != estimator.n_estimators:
            raise ValueError("Tree count differs from classifier contract")
        self.bias = estimator.init_score_
        self.bins = {col: np.unique(self.threshold[self.feature == col]) for col in np.unique(self.feature)}

    def predict(self, matrix):
        # Equal bins take exactly the same branches. Evaluate one representative per grid region.
        bins = np.column_stack([np.searchsorted(edges, matrix[:, col]) for col, edges in self.bins.items()])
        _, first, inverse = np.unique(bins, axis=0, return_index=True, return_inverse=True)
        features = matrix[first]
        indices = np.broadcast_to(self.roots, (len(first), len(self.roots)))
        batch = np.arange(len(first))[:, None]
        while True:
            values = features[batch, self.feature[indices]]
            left = np.where(np.isnan(values), self.default_left[indices], values <= self.threshold[indices])
            following = np.where(left, self.left[indices], self.right[indices])
            if np.array_equal(indices, following):
                break
            indices = following
        margin = self.value[indices].cumsum(axis=1)[:, -1] + self.bias
        return (1.0 / (1.0 + np.exp(-np.clip(margin, -500, 500))))[inverse]


class PressureModel:
    def __init__(self, path):
        with open(path, "rb") as stream:
            bundle = ModelReader(stream).load()
        pre, clf = (stage for _, stage in bundle["model"].steps)
        (_, numeric, self.numeric_cols), (_, categorical, self.cat_cols) = pre.transformers_
        self.columns = bundle["feature_cols"]
        self.medians = dict(numeric.steps)["imp"].statistics_
        cat_steps = dict(categorical.steps)
        self.modes = cat_steps["imp"].statistics_
        self.categories = cat_steps["oh"].categories_
        if self.columns != self.numeric_cols + self.cat_cols or not np.array_equal(clf.classes_, np.arange(4)):
            raise ValueError("Unexpected classifier input columns or class ordering")
        self.forests = [Forest(estimator) for estimator in clf.estimators_]
        self.thresholds = bundle["thresholds"]

    def scan(self, base, start, stop, step):
        pressure = np.round(np.arange(start, stop + 1e-12, step), 3)
        height = pd.to_numeric(base["铟柱总高度(μm)"], errors="coerce")
        derived = {"倒焊压力(kg)": pressure, "Pressure_TotalHeight_Ratio": pressure / (height + 1e-6),
                   "Pressure_x_TotalHeight": pressure * height, "Pressure_x_Taper": pressure * pd.to_numeric(base["Indium_Taper_Zscore"], errors="coerce"),
                   "Pressure_x_Vacuum": pressure * pd.to_numeric(base["Vacuum_Level"], errors="coerce"),
                   "HeightDiff_x_Pressure": pressure * pd.to_numeric(base["Circuit_Chip_Height_AbsDiff"], errors="coerce")}
        cols = []
        for name, median in zip(self.numeric_cols, self.medians):
            value = derived.get(name, base[name])
            value = np.broadcast_to(pd.to_numeric(value, errors="coerce"), pressure.shape)
            cols.append(np.where(np.isnan(value), median, value))
        for name, mode, categories in zip(self.cat_cols, self.modes, self.categories):
            value = mode if pd.isna(base[name]) else base[name]
            cols.extend(np.full(pressure.shape, value == category) for category in categories)
        matrix = np.column_stack(cols)
        raw = np.column_stack([forest.predict(matrix) for forest in self.forests])
        probs = raw / raw.sum(axis=1, keepdims=True)
        neg, good, mild, severe = probs.T
        score = (W_REWARD_P0 * good + W_REWARD_P1 * mild) - (W_RISK_NEG1 * neg + W_RISK_P2 * severe)
        penalty = SOFT_SCALE_NEG1 * np.maximum(neg - SOFT_LIMIT_NEG1, 0) + SOFT_SCALE_P2 * np.maximum(severe - SOFT_LIMIT_P2, 0)
        labels = business_predict_encoded(probs, **self.thresholds) - 1
        return pd.DataFrame({"倒焊压力(kg)": pressure, "P(-1)": neg, "P(0)": good, "P(1)": mild,
                             "P(2)": severe, "预测类别": labels, "final_score": score - penalty})


def main(context):
    model = PressureModel(context["blobs"]["classifier"])
    records = []
    for index, row in enumerate(context["inputs"]["chips"]):
        valid, reason = check_input_quality(row)
        result = dict(case_id=row.get("芯片号"), source_row_index=index, interval_start=None, interval_end=None)
        if valid:
            base = build_features_from_json_dict(row, model.columns)
            coarse = model.scan(base, 15, 24, COARSE_STEP)
            center = coarse.loc[coarse.final_score.rolling(3, center=True, min_periods=1).mean().idxmax(), "倒焊压力(kg)"]
            fine = model.scan(base, max(15, center - FINE_HALF_WINDOW), min(24, center + FINE_HALF_WINDOW), FINE_STEP)
            _, best, (low, high), status = recommend_interval(fine, {"thresholds": model.thresholds})
            result.update(status=status, coarse_center=float(center), coarse_points=len(coarse), fine_points=len(fine),
                          reference_best_pressure=float(best["倒焊压力(kg)"]),
                          **{col: float(best[col]) for col in ("P(-1)", "P(0)", "P(1)", "P(2)")})
            if status == "safe_interval_found":
                result.update(interval_start=low, interval_end=high)
            else:
                result.update(quarantined=True, quarantine_reason=status)
        else:
            result.update(status="input_invalid", quarantined=True, quarantine_reason=reason)
        records.append(result)
    output = Path(context["output_dir"])
    pd.DataFrame(records).to_csv(output / "pressure_recommendations.csv", index=False, encoding="utf-8-sig")
    summary = dict(thresholds=model.thresholds, tree_counts=[len(f.roots) for f in model.forests], records=records)
    (output / "scan_summary.json").write_text(json.dumps(summary, ensure_ascii=False, allow_nan=False), encoding="utf8")
    return dict(records=records, _lilies_source_table="chips", scan_summary="scan_summary.json",
                pressure_recommendations="pressure_recommendations.csv")
